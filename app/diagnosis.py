"""Shipment diagnosis (Phase 3): timeline, likely cause, conflicts and evidence gaps.

Everything here is deterministic and works on the application database only (Phase 1
records + Phase 2 masked evidence). The optional model summary (app/summary.py) may only
re-word what this module found, and its citations are checked against `sources`.

Citation IDs
- EV<n>                 one piece of evidence (tracker row, e-mail, document) - evidence_id n
- R:<file>:<line>       one structured export record (job list, container list, CUSREF, PRMMST)
- CMP:<field>:<a>-<b>   one document comparison result (Phase 2)

Cause rules
- Patterns over masked evidence text, in English and Malay, map to cause codes.
- Weight by source: company/carrier/customs e-mail or a structured record = 3 (strong),
  tracker remark = 2, anything else = 1. Customer chasers ("where is my container",
  "boleh update") are status requests, never cause evidence.
- Evidence that names a container or vessel of a *different* job is treated as
  conflicting (probably filed under the wrong job) and is not used for any cause.
- A cause is *supported* with a score >= 3 from evidence linked to this job.
- The likely cause is the highest-scoring supported cause that is still active; if all are
  resolved, the highest resolved one (the delay is over but explains it). If the top two
  active causes tie, or nothing is supported, the conclusion is withheld for staff.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date

from app.ingest.normalise import normalise_container
from app.search import evidence_for_job, lookup

CAUSES: dict[str, tuple[str, str, str]] = {
    # code: (label, direction IMPORT/EXPORT/BOTH, pattern)
    "customs_hs_query": ("Customs query on HS classification", "BOTH",
                         r"hs classification|tariff classification|classification .{0,60}doubtful|kod tarif|"
                         r"customs (has )?queried the hs|hs query|query \(hs\)"),
    "customs_valuation_query": ("Customs query on declared value", "IMPORT",
                                r"valuation|declared value|under-?valu|nilai (barang|kastam)"),
    "customs_exam": ("Customs physical examination", "BOTH",
                     r"physical exam|selected for exam|customs inspection|pemeriksaan fizikal"),
    "permit_pending": ("Import permit / agency approval pending", "IMPORT",
                       r"(permit|approval|lesen|sirim|miti|maqis)\b.{0,60}(not (been |yet )?approved|pending|\bpnd\b|"
                       r"additional doc|more doc|belum lulus)|permit pnd|permit not approved"),
    "duty_payment": ("Duty / tax payment pending", "IMPORT",
                     r"duty .{0,40}(payable|payment)|release only after payment|payment .{0,30}(not received|credited)|"
                     r"cukai .{0,20}belum"),
    "document_mismatch": ("Document mismatch / amendment", "BOTH",
                          r"do not match|does not match|discrepanc|mismatch|amend(ed|ment)? (b/l|bl|invoice)|"
                          r"amend the (b/l|bl|invoice)|tak sama"),
    "do_not_released": ("Delivery order not released", "IMPORT",
                        r"d/o (not|belum|has not been) (released|issued)|freight (unpaid|not paid)|"
                        r"delivery order (not|belum) "),
    "port_congestion": ("Port congestion", "BOTH", r"congest|yard full|port full|kesesakan"),
    "vessel_delay": ("Vessel delay", "BOTH", r"vessel (is )?delay|eta (revised|postponed)|berthing delay|kapal lewat"),
    "consignee_not_ready": ("Consignee / haulier not ready", "IMPORT",
                            r"haulier (shortage|not available)|no haulier|no (trailer|lorry)|trailer not available|"
                            r"tiada (treler|trailer|lori)|warehouse (full|not ready)|"
                            r"consignee not ready|lori tak ada|gudang penuh"),
    "missed_cutoff": ("Missed vessel cut-off", "EXPORT",
                      r"missed (the )?(vessel )?cut-?off|after the cut-?off|late docs?|next (vessel|vsl)"),
    "vgm_missing": ("VGM not provided", "EXPORT", r"\bvgm\b"),
    "k2_query": ("K2 export declaration query", "EXPORT", r"k2\b.{0,40}(query|queried|ditanya)"),
    "export_permit": ("Export permit pending", "EXPORT",
                      r"(export permit|export licen[cs]e|lesen eksport|health certificate).{0,60}(pending|not|belum)"),
    "rolled_cargo": ("Cargo rolled by carrier", "EXPORT", r"\brolled\b|roll-?over|shut ?out"),
    "empty_shortage": ("Empty container shortage", "EXPORT", r"empty .{0,20}shortage|no empty|kontena kosong tiada"),
}

_STATUS_REQUEST = re.compile(r"(?i)where is my container|update please|status\s*\?|boleh update|any update|"
                             r"please advise eta|cannot keep waiting")
_RELEASE = re.compile(r"(?i)customs release obtained|release obtained|d/o issued|released - d/o|\bk[12] approved|"
                      r"permit approved|cargo released")
_DO_ISSUED = re.compile(r"(?i)d/o (issued|ready|released)|delivery order (issued|released)")
_CNTR = re.compile(r"\b[A-Z]{4}[\s-]?\d{6}[\s-]?\d\b", re.I)
_VESSEL = re.compile(r"\bVessel ([A-Z]+(?: [A-Z]+){0,3})\s+V?\.?\s?\d+[NSEW]\b")
INTERNAL_DOMAINS = ("selatbestari.example",)
CARRIER_WORDS = ("meridian", "orchid", "pelican", "tanjung")  # carrier names in REF tariff
OPERATOR_WORDS = ("depot", "terminal", "westports", "northport")  # Phase 8: container depot / terminal operators
POST_RELEASE = {"consignee_not_ready"}  # Phase 8: delays that start only after customs / D/O release
SELF_REPORTED = {"consignee_not_ready"}  # a party's own statement about its side counts as direct evidence
CUSTOMS_DONE = {"REL", "APR"}


@dataclass
class Signal:
    cause: str
    weight: int
    date: str | None
    citation: str
    why: str


@dataclass
class Diagnosis:
    query: str
    job_no: str | None
    status: str                       # diagnosed / withheld / not_found / ambiguous
    direction: str | None = None
    job_status: str | None = None
    likely_cause: dict | None = None  # {code, label, state, score, citations, since, resolved_on}
    candidates: list[dict] = field(default_factory=list)
    timeline: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    staff_checks: list[str] = field(default_factory=list)
    mismatches: list[dict] = field(default_factory=list)
    unverified_links: list[dict] = field(default_factory=list)
    sources: dict = field(default_factory=dict)
    holds: list[dict] = field(default_factory=list)   # input for D&D attribution
    note: str | None = None
    jobs: list[str] = field(default_factory=list)


def _src_id(file: str, line: int) -> str:
    return f"R:{file.rsplit('/', 1)[-1]}:{line}"


def _sender_domain(text: str) -> str | None:
    m = re.search(r"(?m)^From:.*\(([\w.-]+)\)", text or "")
    return m[1].lower() if m else None


def _body(text: str) -> str:
    """Masked text without e-mail headers and signature blocks; lower-cased for matching."""
    t = re.sub(r"(?m)^(From|To|Date|Cc|Subject):.*$", "", text or "")
    t = re.split(r"(?im)^\s*(best regards|regards|terima kasih)", t)[0]
    return t


def _containers_in(text: str) -> set[str]:
    out = set()
    for m in _CNTR.finditer(text or ""):
        n = normalise_container(m[0])
        if n:
            out.add(n)
    return out


def _source_weight(e: dict) -> tuple[int, str]:
    if e["source_type"] == "tracker_row":
        return 2, "tracker remark"
    if e["source_type"] == "email":
        dom = _sender_domain(e["text_masked"]) or ""
        if _STATUS_REQUEST.search(f"{e['title']}\n{_body(e['text_masked'])}"):
            return 0, "customer status request"
        if (dom.endswith(INTERNAL_DOMAINS) or "customs" in dom or any(w in dom for w in CARRIER_WORDS)
                or any(w in dom for w in OPERATOR_WORDS)):
            return 3, "company / carrier e-mail"
        return 1, "party e-mail"
    return 1, f"{e['doc_type'] or 'document'}"


def _event_text(e: dict) -> str:
    body = " ".join(_body(e["text_masked"]).split())
    body = re.sub(r"Customer/shipper: .*?(?= B/L:| Containers:| Date| Status|$)", "", body)
    if e["source_type"] == "tracker_row":
        m = re.search(r"Status: .*", " ".join(e["text_masked"].split("\n")[4:]))
        body = m[0] if m else body
    return f"{e['title'] or ''}: {body[:220]}".strip()


def diagnose(con: sqlite3.Connection, term: str, today: date) -> Diagnosis:
    res = lookup(con, term, today)
    if not res.chosen:
        st = "ambiguous" if len(res.jobs) > 1 else "not_found"
        d = Diagnosis(term, None, st, note=res.note, jobs=res.jobs)
        d.gaps.append(res.note or "no matching shipment")
        if st == "ambiguous":
            d.staff_checks.append(f"identifier matches {', '.join(res.jobs)}: staff must pick the job; "
                                  "no diagnosis is given for an ambiguous identifier")
        return d
    return diagnose_job(con, res.chosen, today, query=term, lookup_note=res.note)


def diagnose_job(con: sqlite3.Connection, job_no: str, today: date, query: str | None = None,
                 lookup_note: str | None = None) -> Diagnosis:
    job = con.execute("SELECT * FROM job WHERE job_no=?", (job_no,)).fetchone()
    d = Diagnosis(query or job_no, job_no, "diagnosed", direction=job["direction"], job_status=job["status"],
                  note=lookup_note)
    imp = job["direction"] == "IMPORT"
    moves = con.execute("SELECT * FROM container_move WHERE job_no=?", (job_no,)).fetchall()
    customs = con.execute("SELECT * FROM customs_decl WHERE job_no=?", (job_no,)).fetchall()
    permits = con.execute("SELECT * FROM permit WHERE job_no=?", (job_no,)).fetchall()
    own_cntrs = {m["cntr_no"] for m in moves}
    signals: list[Signal] = []
    releases: list[tuple[str, str]] = []  # (date, citation)
    do_releases: list[tuple[str, str]] = []  # Phase 8: evidence that the D/O itself was issued

    def add_src(cid, **info):
        d.sources[cid] = info

    def event(dt, kind, text, cid):
        d.timeline.append({"date": dt, "kind": kind, "event": text, "citation": cid})

    # -- structured records ---------------------------------------------------------------
    jid = _src_id(job["src_file"], job["src_line"])
    add_src(jid, file=job["src_file"], loc=f"line {job['src_line']}", kind="job list")
    event(job["eta_etd"], "eta" if imp else "etd",
          f"{'ETA' if imp else 'ETD'} {job['vessel']} (carrier {job['carrier_code']}); legacy status {job['status']}", jid)
    if job["status"] == "HLD":
        d.gaps.append("legacy status HLD only says the job is held, not why")
    for m in moves:
        mid = _src_id(m["src_file"], m["src_line"])
        add_src(mid, file=m["src_file"], loc=f"line {m['src_line']}", kind="container movement")
        for col, label in (("discharge", "discharged"), ("gate_out", "gate-out" if imp else "empty picked up"),
                           ("gate_in", "full gate-in at port"), ("empty_return", "empty returned")):
            if m[col]:
                event(m[col], col, f"{m['cntr_no']} {m['size']}{m['type'] or ''} {label}", mid)
    for c in customs:
        cid = _src_id(c["src_file"], c["src_line"])
        add_src(cid, file=c["src_file"], loc=f"line {c['src_line']}", kind="customs declaration")
        if c["submit_date"]:
            event(c["submit_date"], "customs", f"{c['form_type']} {c['form_no']} submitted (HS {c['hs_code']})", cid)
        if c["approval_date"]:
            event(c["approval_date"], "customs", f"{c['form_type']} {c['form_no']} status {c['status']}", cid)
            if c["status"] in CUSTOMS_DONE:
                releases.append((c["approval_date"], cid))
        if c["status"] == "QRY":
            signals.append(Signal("customs_query_unspecified", 3, c["submit_date"], cid, "customs status QRY"))
        if not c["submit_date"]:
            d.gaps.append(f"{c['form_type']} {c['form_no']} not yet submitted")
    for p in permits:
        pid = _src_id(p["src_file"], p["src_line"])
        add_src(pid, file=p["src_file"], loc=f"line {p['src_line']}", kind="permit")
        if p["applied_date"]:
            event(p["applied_date"], "permit", f"{p['permit_type']} {p['permit_no']} applied", pid)
        if p["approval_date"]:
            event(p["approval_date"], "permit", f"{p['permit_type']} {p['permit_no']} approved", pid)
        if p["status"] == "PND":
            signals.append(Signal("permit_pending" if imp else "export_permit", 3, p["applied_date"], pid,
                                  f"permit status PND ({p['permit_type']})"))
            if not p["applied_date"]:
                d.gaps.append(f"permit {p['permit_no']} pending and not yet applied for")

    # -- evidence -----------------------------------------------------------------------
    ev = evidence_for_job(con, job_no)
    other_cntr = {r[0]: r[1] for r in con.execute(
        "SELECT cntr_no, group_concat(job_no) FROM container_move WHERE job_no<>? GROUP BY cntr_no", (job_no,))}
    for e in ev["evidence"]:
        cid = f"EV{e['evidence_id']}"
        add_src(cid, file=e["src_file"], loc=e["src_loc"], kind=e["source_type"], doc_type=e["doc_type"],
                link=e["method"], link_status=e["status"])
        if e["status"] != "linked":
            d.unverified_links.append({"citation": cid, "detail": e["detail"] or "link needs staff review"})
            continue
        text = f"{e['title'] or ''}\n{_body(e['text_masked'])}"
        event(e["doc_date"], e["source_type"], _event_text(e), cid)
        if e["needs_review"]:
            d.conflicts.append({"kind": "low_quality_text", "citations": [cid],
                                "detail": f"{cid} text was read with low confidence: verify against the scan"})
        # does the evidence actually talk about this shipment?
        named = _containers_in(text)
        foreign = sorted(c for c in named - own_cntrs if c in other_cntr)
        vessels = {v.strip() for v in _VESSEL.findall(text)}
        wrong_vessel = sorted(v for v in vessels if job["vessel"] and not job["vessel"].upper().startswith(v.upper())
                              and not v.upper().startswith(job["vessel"].upper()))
        if foreign or wrong_vessel:
            bits = [f"names container {c} of {other_cntr[c]}" for c in foreign]
            bits += [f"names vessel {v}, job vessel is {job['vessel']}" for v in wrong_vessel]
            d.conflicts.append({"kind": "wrong_shipment", "citations": [cid],
                                "detail": f"{cid} is filed under {job_no} but " + "; ".join(bits)
                                          + ": not used for the diagnosis"})
            d.staff_checks.append(f"confirm which shipment {cid} belongs to")
            d.timeline[-1]["excluded"] = "names another shipment"
            continue
        weight, why = _source_weight(e)
        if _RELEASE.search(text) and e["doc_date"]:
            releases.append((e["doc_date"], cid))
            if _DO_ISSUED.search(text):
                do_releases.append((e["doc_date"], cid))
        if weight == 0:
            continue
        low = text.lower()
        for code, (label, direction, rx) in CAUSES.items():
            if direction not in ("BOTH", job["direction"]):
                continue
            if re.search(rx, low):
                w = 3 if (why == "party e-mail" and code in SELF_REPORTED) else weight
                signals.append(Signal(code, w, e["doc_date"], cid, why))

    for c in ev["comparisons"]:
        cid = f"CMP:{c['field']}:{c['ev_a']}-{c['ev_b']}"
        if c["result"] in ("mismatch", "uncertain"):
            add_src(cid, kind="document comparison", detail=c["detail"], evidence=[f"EV{c['ev_a']}", f"EV{c['ev_b']}"])
            d.mismatches.append({"citation": cid, "result": c["result"], "field": c["field"], "detail": c["detail"]})
        if c["result"] == "mismatch":
            signals.append(Signal("document_mismatch", 3, None, cid, f"{c['field']} mismatch between documents"))
        elif c["result"] == "uncertain":
            d.gaps.append(f"comparison of {c['field']} is uncertain ({cid}): check the documents")

    # -- release claims vs structured status ------------------------------------------------
    customs_done = any(c["status"] in CUSTOMS_DONE for c in customs)
    ev_releases = [r for r in releases if r[1].startswith("EV")]
    if ev_releases and customs and not customs_done:
        d.conflicts.append({"kind": "status_conflict", "citations": [r[1] for r in ev_releases],
                            "detail": "evidence says released, but the customs export shows status "
                                      + "/".join(sorted({c['status'] for c in customs}))})
        releases = [r for r in releases if not r[1].startswith("EV")]
    if job["status"] == "HLD" and customs_done:
        d.conflicts.append({"kind": "status_conflict", "citations": [jid],
                            "detail": "legacy status HLD, but customs shows the declaration released/approved"})

    # -- score causes ------------------------------------------------------------------------
    d.timeline.sort(key=lambda t: (t["date"] or "9999", t["kind"]))
    if any(s.cause == "customs_query_unspecified" for s in signals):
        specific = {s.cause for s in signals} & {"customs_hs_query", "customs_valuation_query", "customs_exam"}
        if specific:  # QRY status corroborates the specific query found in evidence
            q = next(s for s in signals if s.cause == "customs_query_unspecified")
            for c in specific:
                signals.append(Signal(c, 3, q.date, q.citation, "customs status QRY"))
            signals = [s for s in signals if s.cause != "customs_query_unspecified"]
        else:
            d.gaps.append("customs status QRY but no evidence of what customs asked")
    by_cause: dict[str, list[Signal]] = {}
    for s in signals:
        by_cause.setdefault(s.cause, []).append(s)
    release_dates = sorted(releases)
    for code, ss in by_cause.items():
        score = sum(s.weight for s in {s.citation: s for s in ss}.values())
        dates = sorted(s.date for s in ss if s.date)
        since = dates[0] if dates else None
        resolved_on, resolved_by = None, []
        resolver = _resolution(code, customs, permits, sorted(do_releases) if code == "do_not_released"
                               else release_dates, since, moves)
        if resolver:
            resolved_on, resolved_by = resolver
        label = CAUSES[code][0] if code in CAUSES else "Customs query (type not stated)"
        d.candidates.append({
            "code": code, "label": label, "score": score, "supported": score >= 3,
            "state": "resolved" if resolved_on else "active", "since": since, "resolved_on": resolved_on,
            "citations": sorted({s.citation for s in ss} | set(resolved_by)),
            "signals": [f"{s.citation} ({s.why})" for s in ss],
        })
    d.candidates.sort(key=lambda c: (-c["score"], c["code"]))

    supported = [c for c in d.candidates if c["supported"]]
    for c in d.candidates:
        if not c["supported"]:
            d.gaps.append(f"weak signal only: {c['label']} ({', '.join(c['citations'])}) - not corroborated, not concluded")
    active = [c for c in supported if c["state"] == "active"]
    pool = active or supported
    if not pool:
        d.status = "withheld"
        d.gaps.append("no shipment-specific evidence supports a cause: not concluded")
        d.staff_checks.append("find out the reason (customs portal, permit status, carrier) and record it")
    elif (not active and len(pool) > 1 and pool[0]["score"] == pool[1]["score"]
          and len([c for c in pool if c["score"] == pool[0]["score"] and c["code"] not in POST_RELEASE]) == 1):
        # Phase 8: every cause is over and the tie is between one cause that blocked release and delays after
        # release (haulier / consignee). The release-blocking cause is the primary one; the other stays visible.
        top = [c for c in pool if c["score"] == pool[0]["score"]]
        main = next(c for c in top if c["code"] not in POST_RELEASE)
        d.likely_cause = {k: main[k] for k in ("code", "label", "state", "score", "since", "resolved_on", "citations")}
        for c in top:
            if c is not main:
                d.staff_checks.append(f"also {c['label'].lower()} after release ({', '.join(c['citations'])}): "
                                      "check the D&D attribution")
    elif len(pool) > 1 and pool[0]["score"] == pool[1]["score"]:
        d.status = "withheld"
        d.conflicts.append({"kind": "competing_causes", "citations": pool[0]["citations"] + pool[1]["citations"],
                            "detail": f"{pool[0]['label']} and {pool[1]['label']} are equally supported"})
        d.staff_checks.append("decide which cause is primary")
    else:
        d.likely_cause = {k: pool[0][k] for k in ("code", "label", "state", "score", "since", "resolved_on", "citations")}
        others = [c["label"] for c in pool[1:]]
        if others:
            d.staff_checks.append("also supported: " + ", ".join(others) + " - confirm whether they added delay")
    if any(c["kind"] in ("wrong_shipment", "status_conflict") for c in d.conflicts):
        d.staff_checks.append("resolve the conflicting evidence before replying to the customer")

    # hold intervals for D&D attribution: supported causes with a start date
    for c in supported:
        if c["since"]:
            d.holds.append({"cause": c["code"], "start": c["since"], "end": c["resolved_on"],
                            "citations": c["citations"]})
    if d.holds:
        d.staff_checks.append("D&D attribution uses evidence dates as hold start/end: confirm before billing")
    return d


def _resolution(code, customs, permits, release_dates, since, moves=()) -> tuple[str, list[str]] | None:
    """Date a cause stopped holding the shipment, from structured records or release evidence."""
    if code == "vgm_missing":  # the terminal accepts gate-in only with a VGM
        gi = [m for m in moves if m["gate_in"] and (since is None or m["gate_in"] >= since)]
        if gi and len(gi) == len(moves):
            m = max(gi, key=lambda m: m["gate_in"])
            return m["gate_in"], [_src_id(m["src_file"], m["src_line"])]
        return None
    if code in ("permit_pending", "export_permit"):
        done = [p for p in permits if p["status"] == "APR" and p["approval_date"]]
        if done and not any(p["status"] == "PND" for p in permits):
            p = max(done, key=lambda p: p["approval_date"])
            return p["approval_date"], [_src_id(p["src_file"], p["src_line"])]
        return None
    if code == "do_not_released":  # Phase 8: ends when the D/O is issued (D/O evidence only, not customs release)
        later = [r for r in release_dates if since is None or r[0] >= since]
        if later:
            dt = later[0][0]
            return dt, [r[1] for r in later if r[0] == dt]
        return None
    if code == "consignee_not_ready":  # Phase 8: ends when every container has left the port
        imp = [m for m in moves if m["discharge"]]
        if imp and all(m["gate_out"] and (since is None or m["gate_out"] >= since) for m in imp):
            m = max(imp, key=lambda m: m["gate_out"])
            return m["gate_out"], [_src_id(m["src_file"], m["src_line"])]
        return None
    if code in ("customs_hs_query", "customs_valuation_query", "customs_exam", "duty_payment",
                "customs_query_unspecified", "document_mismatch"):
        later = [r for r in release_dates if since is None or r[0] >= since]
        if later and (not customs or all(c["status"] in CUSTOMS_DONE for c in customs)):
            dt = later[0][0]
            return dt, [r[1] for r in later if r[0] == dt]
    return None
