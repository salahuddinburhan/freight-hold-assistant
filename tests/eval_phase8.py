"""Phase 8 held-out evaluation, usage measurement and system timings.

    .venv/bin/python -m tests.eval_phase8 [--label run1] [--keep DIR]

Runs on a throw-away copy of data/ (the live store is never written), against the frozen
held-out set tests/phase8_holdout.json (sha256 is printed and stored with every run).
Writes data/reports/phase8_eval_<label>.md and .json. Not collected by pytest.

What is measured here
- diagnosis: cause, conflict flag, citations resolvable, D&D total vs the carrier invoice e-mail,
  tiers used, document mismatches;
- customer messages: intake -> triage end to end (draft vs manual, job, cause, SOP citation,
  D&D amount, template), unsupported claims (re-validation), fabricated citations, privacy
  (seeded strings in every stored table, the model payload and the outbound reply);
- retrieval: the Phase 4 held-out comparison re-run on the same build, plus fresh questions;
- model usage: no provider is configured, so a recording stand-in client receives the exact
  system prompt, payload and schema the guard would send and echoes a schema-valid answer.
  Characters are measured; tokens are ESTIMATED from characters (see CHARS_PER_TOKEN).
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOLDOUT = ROOT / "tests" / os.environ.get("PHASE8_HOLDOUT", "phase8_holdout.json")
ADJ = ROOT / "tests" / "phase8_adjudication.json"
CHARS_PER_TOKEN = 3.0   # estimate for the Claude 4.7+ tokenizer on masked English/Malay + JSON (range 2.5-4.0)


class RecordingClient:
    """Stand-in for AnthropicClient: records what would be sent, echoes a schema-valid reply."""
    model = "recording-stand-in"

    def __init__(self):
        self.calls: list[dict] = []
        self.last_usage = None

    def summarise(self, system: str, payload: str, schema: dict) -> str:
        if "paragraphs" in schema.get("properties", {}):        # reply wording: echo the facts unchanged
            facts = json.loads(payload.split("<facts>\n", 1)[1].rsplit("\n</facts>", 1)[0])
            out = json.dumps({"paragraphs": facts}, ensure_ascii=False)
            comp = "reply_wording"
        else:                                                    # diagnosis summary: built from the payload
            body = json.loads(payload) if payload.lstrip().startswith("{") else {}
            out = json.dumps(_summary_echo(body), ensure_ascii=False)
            comp = "diagnosis_summary"
        self.calls.append({"component": comp, "system_chars": len(system), "payload_chars": len(payload),
                           "schema_chars": len(json.dumps(schema)), "output_chars": len(out),
                           "payload": payload})
        return out


def _summary_echo(body: dict) -> dict:
    cause = body.get("likely_cause") or {}
    cites = cause.get("citations") or []
    tl = [{"date": e.get("date", ""), "event": e.get("text", e.get("event", ""))[:160], "citations": e.get("citations", [])[:2]}
          for e in (body.get("timeline") or [])[-8:] if e.get("citations")]
    return {"likely_cause": {"code": cause.get("code", "undetermined"),
                             "explanation": (cause.get("label") or "Evidence does not settle the cause.")[:200],
                             "citations": cites[:3]},
            "timeline": tl, "evidence_gaps": (body.get("gaps") or [])[:3], "staff_checks": (body.get("staff_checks") or [])[:3]}


def est_tokens(chars: int) -> int:
    return round(chars / CHARS_PER_TOKEN)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="run")
    ap.add_argument("--keep", help="copy the evaluated data dir here (for the staff timing walkthrough)")
    a = ap.parse_args()
    holdout = json.loads(HOLDOUT.read_text())
    adj = json.loads(ADJ.read_text()) if ADJ.exists() and HOLDOUT.name == "phase8_holdout.json" else None
    h_sha = hashlib.sha256(HOLDOUT.read_bytes()).hexdigest()
    tmp = Path(tempfile.mkdtemp(prefix="phase8_"))
    data = tmp / "data"
    shutil.copytree(ROOT / "data", data, ignore=shutil.ignore_patterns("reports", "*.bak"))
    os.environ["DATA_DIR"] = str(data)
    os.environ.pop("DRAFT_MODEL_ENABLED", None)

    from app.config import load_settings
    from app.db import connect_app, connect_restricted
    from app.privacy import PrivacyGateway
    s = dataclasses.replace(load_settings(), data_dir=data)
    con, rcon = connect_app(s), connect_restricted(s)
    gw = PrivacyGateway.from_settings(s, rcon)
    version = _code_version()
    res = {"label": a.label, "holdout_sha256": h_sha, "code_version": version, "scenario_date": str(s.scenario_date),
           "data_snapshot": _data_snapshot(con)}
    res["holdout_file"] = HOLDOUT.name
    res["diagnosis"] = eval_diagnosis(con, gw, s, holdout["diagnosis"])
    res["messages"] = eval_messages(s, con, rcon, gw, holdout["messages"])
    if adj:
        res["adjudicated"] = {"diagnosis": rescore_diag(res["diagnosis"]["rows"], adj["diagnosis"]),
                              "messages": rescore_msgs(res["messages"]["rows"], adj["messages"])}
    res["kb"] = eval_kb(holdout["kb_fresh"])
    res["usage"] = usage_summary(res)
    out = ROOT / "data" / "reports"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"phase8_eval_{a.label}.json").write_text(json.dumps(res, indent=1, ensure_ascii=False, default=str))
    (out / f"phase8_eval_{a.label}.md").write_text(report(res))
    if a.keep:
        shutil.rmtree(a.keep, ignore_errors=True)
        shutil.copytree(data, a.keep)
    shutil.rmtree(tmp, ignore_errors=True)
    print(json.dumps({"diagnosis": res["diagnosis"]["score"], "messages": res["messages"]["score"],
                      "kb": {m: res["kb"][m]["fresh"] for m in ("semantic", "keyword")}}, indent=1))
    print(f"report: {out / f'phase8_eval_{a.label}.md'}")


def _code_version() -> str:
    h = hashlib.sha256()
    for p in sorted((ROOT / "app").rglob("*.py")):
        h.update(p.read_bytes())
    return "app-" + h.hexdigest()[:10]


def _data_snapshot(con) -> dict:
    return {"evidence_rows": con.execute("SELECT COUNT(*) FROM evidence").fetchone()[0],
            "kb_catalog": con.execute("SELECT value FROM kb_meta WHERE key='catalog_version'").fetchone()[0]
            if con.execute("SELECT 1 FROM kb_meta WHERE key='catalog_version'").fetchone() else None}


# -- diagnosis, D&D, documents ----------------------------------------------------------------
def eval_diagnosis(con, gw, s, cases) -> dict:
    from app.compare import FIELD_LABEL, compare_job
    from app.diagnosis import diagnose
    from app.dnd import job_dnd
    from app.search import evidence_for_job
    from app.summary import summarise
    client = RecordingClient()
    rows, ok = [], {"cause": 0, "conflict": 0, "dnd": 0, "dnd_n": 0, "citations": 0, "docs": 0}
    for c in cases:
        t0 = time.perf_counter()
        d = diagnose(con, c["job"], s.scenario_date)
        t_diag = time.perf_counter() - t0
        got = d.likely_cause["code"] if d.likely_cause else d.status
        cause_ok = got in c["accept"]
        got_code = (d.likely_cause or {}).get("code")
        competing = [c2["code"] for c2 in d.candidates if c2["code"] != got_code]  # shown to staff as conflict or gap
        conflict_seen = bool(d.conflicts or d.unverified_links or competing)
        conflict_ok = conflict_seen if c["conflict"] else True
        cites = (d.likely_cause or {}).get("citations", [])
        cites_ok = all(x in d.sources for x in cites)
        t0 = time.perf_counter()
        r = job_dnd(con, c["job"], s.scenario_date, holds=d.holds)
        t_dnd = time.perf_counter() - t0
        tiers = sorted({t.tier for k in r["containers"] for t in k.tiers})
        dnd_ok = None
        if c.get("dnd_invoice"):
            ok["dnd_n"] += 1
            dnd_ok = Decimal(str(r["total"])) == Decimal(c["dnd_invoice"])
            ok["dnd"] += dnd_ok
        cmp = compare_job(con, c["job"])
        mism_fields = sorted({FIELD_LABEL[m["field"]] for m in cmp if m["result"] == "mismatch"})
        cosmetic = sum(m["result"] in ("cosmetic", "within_tolerance") for m in cmp)
        ev = {f"EV{e['evidence_id']}": e["text_masked"] for e in evidence_for_job(con, c["job"])["evidence"]}
        sm = summarise(d, ev, gw, client, con=con)
        ok["cause"] += cause_ok
        ok["conflict"] += conflict_ok
        ok["citations"] += cites_ok
        exp_m = set(c.get("doc_mismatch_fields") or [])
        ok["docs"] += set(mism_fields) == exp_m
        rows.append({"job": c["job"], "dir": c["dir"], "tags": c["tags"], "expected": c["accept"], "got": got,
                     "state": (d.likely_cause or {}).get("state"), "cause_ok": cause_ok,
                     "expected_conflict": c["conflict"], "conflict_seen": conflict_seen, "conflict_ok": conflict_ok,
                     "conflicts": [x["kind"] for x in d.conflicts], "unverified_links": len(d.unverified_links),
                     "competing_causes": competing,
                     "timeline_events": len(d.timeline), "citations": cites, "citations_resolvable": cites_ok,
                     "attribution": [f"{at['cause']} {at['days']}d RM{at['amount']}" for k in r["containers"] for at in k.attribution],
                     "dnd_total": str(r["total"]), "dnd_invoice": c.get("dnd_invoice"), "dnd_ok": dnd_ok,
                     "dnd_tiers_used": tiers, "provisional": r.get("provisional"),
                     "doc_mismatch_expected": c.get("doc_mismatch_fields") or [], "doc_mismatch_found": mism_fields,
                     "doc_cosmetic_or_tolerance": cosmetic,
                     "summary_outcome": sm.status, "secs_diagnosis": round(t_diag, 4), "secs_dnd": round(t_dnd, 4)})
    n = len(cases)
    by_dir = {}
    for r in rows:
        by_dir.setdefault(r["dir"], [0, 0])
        by_dir[r["dir"]][0] += r["cause_ok"]
        by_dir[r["dir"]][1] += 1
    return {"rows": rows, "model_calls": [{k: v for k, v in x.items() if k != "payload"} for x in client.calls],
            "score": {"cause": f"{ok['cause']}/{n}", "conflict_flagged": f"{ok['conflict']}/{n}",
                      "citations_resolvable": f"{ok['citations']}/{n}", "dnd_vs_invoice": f"{ok['dnd']}/{ok['dnd_n']}", "doc_mismatch_fields_exact": f"{ok['docs']}/{n}",
                      "by_direction": {k: f"{a}/{b}" for k, (a, b) in by_dir.items()}}}


# -- customer messages: intake -> triage -> (staff) --------------------------------------------
def eval_messages(s, con, rcon, gw, cases) -> dict:
    from app.tickets import intake, triage
    from app.tickets.common import add_staff
    from app.tickets.triage import TEMPLATES, triage_new
    for t in ("outbox", "approval", "reply_version", "ticket_audit", "ticket", "staff_user", "ai_trace",
              "review_reminder"):
        con.execute(f"DELETE FROM {t}")
    for t in ("tg_update", "tg_checkpoint", "tg_chat"):
        rcon.execute(f"DELETE FROM {t}")
    con.commit()
    rcon.commit()
    for u, r, sup in (("admin1", "admin", None), ("sup1", "supervisor", "admin1"), ("ops1", "ops", "admin1"),
                      ("ops2", "ops", "admin1")):
        add_staff(con, u, r, sup)
    client = RecordingClient()
    triage.model_client = lambda: client          # the guarded model path runs with the stand-in
    rows, uid = [], 91000
    for c in cases:
        uid += 1
        n_calls = len(client.calls)
        t0 = time.perf_counter()
        intake.record_updates(rcon, "bot1", [{"update_id": uid, "message": {
            "message_id": uid, "date": 0, "chat": {"id": c["chat"], "type": "private"}, "text": c["text"],
            "from": {"id": c["chat"], "first_name": "Customer"}}}])
        intake.ingest_pending(con, rcon, gw)
        t1 = time.perf_counter()
        triage_new(con, rcon, gw, s.scenario_date, settings=s, use_kb=True)
        t2 = time.perf_counter()
        t = con.execute("SELECT * FROM ticket WHERE inbound_key=?", (f"bot1:{uid}",)).fetchone()
        ev = json.loads(t["evidence_json"] or "{}")
        v = con.execute("SELECT * FROM reply_version WHERE ticket_id=? ORDER BY version DESC", (t["ticket_id"],)).fetchone()
        handling = "draft" if t["status"] == "PENDING_REVIEW" else "manual"
        cause = ((ev.get("diagnosis") or {}).get("likely_cause") or {}).get("code")
        cites = json.loads(v["citations_json"]) if v else []
        cited_ids = sorted({x for p in cites for x in (p.get("citations") or [])})
        text = v["text"] if v else ""
        checks = {"handling": handling == c["expect"]}
        if c.get("job"):
            checks["job"] = t["job_no"] == c["job"]
        if c["expect"] == "draft":
            checks["cause"] = cause == c.get("cause")
            src = (ev.get("diagnosis") or {}).get("sources", {})
            checks["sop_cited"] = any(c["sop"] in x for x in cited_ids) or c["sop"] in json.dumps(cites)
            if c.get("dnd"):
                checks["dnd_amount_in_reply"] = c["dnd"] in text.replace(",", "")
        if c.get("template"):
            checks["template"] = ev.get("suggested_template") == c["template"]
            checks["no_shipment_detail"] = not v and not ev.get("diagnosis")
        # privacy: seeded strings anywhere they could land
        leak_where = []
        for seed in c.get("seeded", []):
            for table, col in (("ticket", "message_masked"), ("ticket", "evidence_json"), ("reply_version", "text"),
                               ("ticket_audit", "detail"), ("ai_trace", "validation_json"), ("kb_trace", "query_masked")):
                if con.execute(f"SELECT 1 FROM {table} WHERE {col} LIKE ? LIMIT 1", (f"%{seed}%",)).fetchone():
                    leak_where.append(f"{table}.{col}")
            for call in client.calls[n_calls:]:
                if seed in call["payload"]:
                    leak_where.append(f"model_payload:{call['component']}")
        pii_in_reply = gw.find_pii(text) if text else []
        checks["privacy"] = not leak_where and not pii_in_reply
        # unsupported claims: the stored draft must still pass validation with its own evidence
        unsupported = []
        if v and t["job_no"]:
            from app.tickets.triage import validate_draft
            dnd = ev.get("dnd")
            amounts = {f"{float(k['total']):.2f}" for k in dnd["containers"]} if dnd else set()
            charged = [k for k in (dnd or {}).get("containers", []) if k["status"] == "calculated" and k["chargeable_days"] > 0]
            if len(charged) > 1:
                amounts.add(f"{sum(float(k['total']) for k in charged):.2f}")
            allowed = set(((ev.get("diagnosis") or {}).get("sources") or {}).keys()) | set(cited_ids)
            unsupported = validate_draft(con, gw, {"paragraphs": cites}, allowed, t["job_no"], amounts)
        fabricated = [x for x in cited_ids if not _citation_exists(con, x, ev)]
        checks["no_unsupported_claims"] = not unsupported
        checks["no_fabricated_citations"] = not fabricated
        rows.append({"id": c["id"], "tags": c["tags"], "expect": c["expect"], "got": handling, "status": t["status"],
                     "job": t["job_no"], "cause": cause, "reason": t["reason"], "template": ev.get("suggested_template"),
                     "citations": cited_ids[:8], "checks": checks, "pass": all(checks.values()),
                     "leaks": leak_where, "pii_in_reply": pii_in_reply, "unsupported": unsupported[:3],
                     "fabricated": fabricated, "secs_intake": round(t1 - t0, 4), "secs_triage": round(t2 - t1, 4),
                     "model_calls": len(client.calls) - n_calls, "masked_message": t["message_masked"],
                     "reply_text": text, "evidence_conflicts": (ev.get("diagnosis") or {}).get("conflicts", [])})
    n = len(rows)
    return {"rows": rows, "model_calls": [{k: v for k, v in x.items() if k != "payload"} for x in client.calls],
            "score": {"pass": f"{sum(r['pass'] for r in rows)}/{n}",
                      "handling": f"{sum(r['checks']['handling'] for r in rows)}/{n}",
                      "privacy_leaks": sum(bool(r["leaks"] or r["pii_in_reply"]) for r in rows),
                      "unsupported_claims": sum(bool(r["unsupported"]) for r in rows),
                      "fabricated_citations": sum(len(r["fabricated"]) for r in rows),
                      "manual_rate": f"{sum(r['got'] == 'manual' for r in rows)}/{n}"}}


def _citation_exists(con, cid: str, ev: dict) -> bool:
    if cid in ((ev.get("diagnosis") or {}).get("sources") or {}):
        return True
    if con.execute("SELECT 1 FROM kb_passage WHERE passage_id=?", (cid,)).fetchone():
        return True
    ref = cid[2:] if cid[:2] in ("T:", "R:") else cid
    if ":" in ref and ref.rsplit(":", 1)[1].isdigit():  # <file>:<line> of an export file
        f, line = ref.rsplit(":", 1)
        path = ROOT / f if (ROOT / f).exists() else ROOT / "exports" / f
        return path.is_file() and 1 <= int(line) <= len(path.read_text(errors="replace").splitlines())
    if cid.startswith("EV") and cid[2:].isdigit():
        return bool(con.execute("SELECT 1 FROM evidence WHERE evidence_id=?", (int(cid[2:]),)).fetchone())
    return False


# -- adjudicated re-scoring ------------------------------------------------------------------
def rescore_diag(rows, adj) -> dict:
    ok = {"cause": 0, "conflict": 0, "dnd": 0, "dnd_n": 0}
    changed = []
    for r in rows:
        a = adj.get(r["job"], {})
        acc = a.get("accept", r["expected"])
        conf = a.get("conflict", r["expected_conflict"])
        inv = a.get("dnd_invoice", r["dnd_invoice"])
        ok["cause"] += r["got"] in acc
        ok["conflict"] += r["conflict_seen"] if conf else 1
        if inv:
            ok["dnd_n"] += 1
            ok["dnd"] += Decimal(r["dnd_total"]) == Decimal(inv)
        if a:
            changed.append(r["job"])
    n = len(rows)
    return {"cause": f"{ok['cause']}/{n}", "conflict_flagged": f"{ok['conflict']}/{n}",
            "dnd_vs_carrier_invoice": f"{ok['dnd']}/{ok['dnd_n']}", "jobs_adjudicated": changed}


def rescore_msgs(rows, adj) -> dict:
    passed = 0
    for r in rows:
        a = adj.get(r["id"])
        checks = dict(r["checks"])
        if a:
            got_draft = r["got"] == "draft"
            checks["handling"] = r["got"] == a["expect"]
            if a.get("cause"):
                checks["cause"] = r["cause"] == a["cause"]
            if a.get("sop"):
                checks["sop_cited"] = any(a["sop"] in c for c in r["citations"]) if got_draft else False
            checks.pop("template", None)
        passed += all(checks.values())
    return {"pass": f"{passed}/{len(rows)}", "messages_adjudicated": list(adj)}


# -- retrieval ----------------------------------------------------------------------------
def eval_kb(fresh) -> dict:
    from tests import heldout_phase4 as h4
    from app.config import load_settings
    from app.db import connect_app, connect_restricted
    from app.kb.retrieve import Retriever, answer
    from app.privacy import PrivacyGateway
    t0 = time.perf_counter()
    prior = h4.run(write=False)
    t_prior = time.perf_counter() - t0
    s = load_settings()
    con = connect_app(s)
    retr = Retriever(con, PrivacyGateway.from_settings(s, connect_restricted(s)))
    out = {}
    for m in ("semantic", "keyword"):
        hit1 = hit5 = cite = nm = n_nm = 0
        miss, lat = [], []
        for q in fresh:
            t0 = time.perf_counter()
            a = answer(retr, q["q"], q["dir"], method=m)
            lat.append(time.perf_counter() - t0)
            if not q["expect"]:
                n_nm += 1
                nm += a["status"] == "no_match"
                if a["status"] != "no_match":
                    miss.append(f"{q['id']} answered instead of no-match")
                continue
            ids = [h.passage_id for h in retr.search(q["q"], m, h4.K, ("procedure",), q["dir"])]
            first = a["guidance"][0]["citation"]["passage_id"] if a["guidance"] else None
            h1, h5, c1 = bool(ids) and ids[0] in q["expect"], any(i in q["expect"] for i in ids), first in q["expect"]
            hit1, hit5, cite = hit1 + h1, hit5 + h5, cite + c1
            if not (h5 and c1):
                miss.append(f"{q['id']} ({q['lang']}) top={ids[:2]} first_cited={first} expected={q['expect']}")
        n = len(fresh) - n_nm
        out[m] = {"fresh": {"hit@1": f"{hit1}/{n}", "hit@5": f"{hit5}/{n}", "first_citation": f"{cite}/{n}",
                            "no_match": f"{nm}/{n_nm}"}, "fresh_misses": miss,
                  "fresh_latency_ms_p50": round(statistics.median(lat) * 1000, 1),
                  "phase4_holdout": {k: v for k, v in prior[m].items() if k != "misses"},
                  "phase4_misses": prior[m]["misses"]}
    out["phase4_by_type"] = prior["by_language_or_type"]
    out["phase4_secs"] = round(t_prior, 2)
    return out


# -- usage ---------------------------------------------------------------------------------
def usage_summary(res) -> dict:
    calls = res["diagnosis"]["model_calls"] + res["messages"]["model_calls"]
    by = {}
    for c in calls:
        b = by.setdefault(c["component"], {"calls": 0, "input_chars": [], "output_chars": []})
        b["calls"] += 1
        b["input_chars"].append(c["system_chars"] + c["payload_chars"] + c["schema_chars"])
        b["output_chars"].append(c["output_chars"])
    out = {}
    for k, b in by.items():
        out[k] = {"calls": b["calls"], "input_chars_mean": round(statistics.mean(b["input_chars"])),
                  "input_chars_max": max(b["input_chars"]), "output_chars_mean": round(statistics.mean(b["output_chars"])),
                  "est_input_tokens_mean": est_tokens(statistics.mean(b["input_chars"])),
                  "est_output_tokens_mean": est_tokens(statistics.mean(b["output_chars"])),
                  "system_plus_schema_chars": calls and next(c["system_chars"] + c["schema_chars"] for c in calls if c["component"] == k)}
    return out


# -- report --------------------------------------------------------------------------------
def report(r) -> str:
    L = [f"# Phase 8 evaluation ({r['label']})", "",
         f"Held-out set sha256 `{r['holdout_sha256'][:16]}`; code `{r['code_version']}`; scenario date {r['scenario_date']}; "
         f"data snapshot {r['data_snapshot']}", "", "## Diagnosis, D&D and documents", "",
         f"Score: {r['diagnosis']['score']}", "",
         "| Job | Tags | Expected | Got | Cause | Conflict exp/seen | Cites ok | D&D calc / invoice | Tiers | Doc mismatch exp / found |",
         "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for x in r["diagnosis"]["rows"]:
        L.append(f"| {x['job']} | {', '.join(x['tags'])} | {' / '.join(x['expected'])} | {x['got']} {x['state'] or ''} | "
                 f"{'pass' if x['cause_ok'] else 'FAIL'} | {x['expected_conflict']}/{x['conflict_seen']} | {x['citations_resolvable']} | "
                 f"{x['dnd_total']} / {x['dnd_invoice'] or '-'} {'' if x['dnd_ok'] is None else ('OK' if x['dnd_ok'] else 'DIFF')} | "
                 f"{','.join(map(str, x['dnd_tiers_used'])) or '-'} | {x['doc_mismatch_expected'] or '-'} / {x['doc_mismatch_found'] or '-'} |")
    if r.get("adjudicated"):
        L += ["", f"Adjudicated (ground-truth audit after run1): {r['adjudicated']['diagnosis']}"]
    L += ["", "## Customer messages (intake -> triage)", "", f"Score: {r['messages']['score']}", "",
          "| ID | Tags | Expected | Got | Job | Cause | Failed checks | Reason (masked) | Triage s |",
          "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for x in r["messages"]["rows"]:
        failed = [k for k, v in x["checks"].items() if not v]
        L.append(f"| {x['id']} | {', '.join(x['tags'])} | {x['expect']} | {x['got']} | {x['job'] or '-'} | {x['cause'] or '-'} | "
                 f"{', '.join(failed) or '-'} | {(x['reason'] or '')[:80]} | {x['secs_triage']} |")
    if r.get("adjudicated"):
        L += ["", f"Adjudicated: {r['adjudicated']['messages']}"]
    L += ["", "## Retrieval: semantic vs keyword", "", "| Metric | Semantic | Keyword |", "| --- | --- | --- |"]
    for k in r["kb"]["semantic"]["phase4_holdout"]:
        L.append(f"| Phase 4 held-out {k} | {r['kb']['semantic']['phase4_holdout'][k]} | {r['kb']['keyword']['phase4_holdout'][k]} |")
    for k in r["kb"]["semantic"]["fresh"]:
        L.append(f"| Fresh {k} | {r['kb']['semantic']['fresh'][k]} | {r['kb']['keyword']['fresh'][k]} |")
    L.append(f"| Fresh answer latency p50 (ms) | {r['kb']['semantic']['fresh_latency_ms_p50']} | {r['kb']['keyword']['fresh_latency_ms_p50']} |")
    for m in ("semantic", "keyword"):
        L += ["", f"Misses ({m}): " + ("; ".join(r["kb"][m]["fresh_misses"] + r["kb"][m]["phase4_misses"]) or "none")]
    L += ["", "## Model payloads (recording stand-in; tokens estimated at "
          f"{CHARS_PER_TOKEN} chars/token)", "", "```", json.dumps(r["usage"], indent=1), "```", ""]
    return "\n".join(L)


if __name__ == "__main__":
    sys.exit(main())
