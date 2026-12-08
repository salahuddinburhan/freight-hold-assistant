"""Shipment lookup by job, B/L, container, customs form or permit number."""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from app.ingest.normalise import classify_identifier


@dataclass
class LookupResult:
    query: str
    kind: str | None
    jobs: list[str] = field(default_factory=list)
    chosen: str | None = None
    note: str | None = None


def _move_window(moves: list[sqlite3.Row]) -> tuple[str | None, str | None]:
    """First and last known movement dates for a container on one job."""
    dates = [d for m in moves for d in (m["discharge"], m["gate_out"], m["gate_in"], m["empty_return"]) if d]
    return (min(dates), max(dates)) if dates else (None, None)


def choose_job_for_container(con: sqlite3.Connection, cntr: str, today: date) -> tuple[list[str], str | None, str | None]:
    rows = con.execute(
        "SELECT m.*, j.eta_etd FROM container_move m JOIN job j ON j.job_no=m.job_no WHERE m.cntr_no=?", (cntr,)
    ).fetchall()
    if not rows:  # movement exists for an unknown job?
        orphan = [r["job_no"] for r in con.execute("SELECT job_no FROM container_move WHERE cntr_no=?", (cntr,))]
        return orphan, None, "container only on jobs missing from the job list" if orphan else None
    jobs = sorted({r["job_no"] for r in rows})
    if len(jobs) == 1:
        return jobs, jobs[0], None
    t = today.isoformat()
    spans = []
    for j in jobs:
        ms = [r for r in rows if r["job_no"] == j]
        start, end = _move_window(ms)
        start = start or ms[0]["eta_etd"]
        cycle_closed = all(m["empty_return"] or m["gate_in"] for m in ms) if j.startswith("IM") else all(
            m["gate_in"] for m in ms)
        active = start is not None and start <= t and (not cycle_closed or (end or "") >= t)
        spans.append((j, start or "", active))
    active = [j for j, _, a in spans if a]
    if len(active) == 1:
        return jobs, active[0], f"container on {len(jobs)} jobs; chose the one active on {t}"
    if len(active) > 1:
        return jobs, None, f"container active on several jobs on {t}: needs staff review"
    latest = max(spans, key=lambda s: s[1])[0]
    return jobs, latest, f"container on {len(jobs)} jobs; none active on {t}, chose the most recent"


def lookup(con: sqlite3.Connection, term: str, today: date) -> LookupResult:
    c = classify_identifier(term)
    if not c:
        return LookupResult(term, None, note="not a recognised job, B/L, container, customs form or permit number")
    kind, val = c
    if kind == "job":
        jobs = [r[0] for r in con.execute("SELECT job_no FROM job WHERE job_no=?", (val,))]
    elif kind == "bl":
        jobs = [r[0] for r in con.execute("SELECT job_no FROM job WHERE bl_no=?", (val,))]
    elif kind == "customs_form":
        jobs = [r[0] for r in con.execute("SELECT job_no FROM customs_decl WHERE form_no=?", (val,))]
    elif kind == "permit":
        jobs = [r[0] for r in con.execute("SELECT job_no FROM permit WHERE permit_no=?", (val,))]
    else:
        jobs, chosen, note = choose_job_for_container(con, val, today)
        return LookupResult(term, kind, jobs, chosen, note or (None if jobs else "no matching record"))
    if not jobs:
        return LookupResult(term, kind, note="no matching record")
    if len(jobs) > 1:
        return LookupResult(term, kind, jobs, None, "matches several jobs: needs staff review")
    return LookupResult(term, kind, jobs, jobs[0])


def mask_name(name: str | None) -> str:
    if not name:
        return ""
    return " ".join(w[0] + "*" * (len(w) - 1) if len(w) > 1 else w for w in name.split())


def shipment(con: sqlite3.Connection, job_no: str, reveal: bool = False) -> dict | None:
    j = con.execute("SELECT * FROM job WHERE job_no=?", (job_no,)).fetchone()
    if not j:
        return None
    party = con.execute("SELECT * FROM party WHERE party_id=?", (j["party_id"],)).fetchone() if j["party_id"] else None
    personal = bool(party["name_personal"]) if party else True  # unknown -> treat as personal
    cust = j["customer_name"] if (reveal or not personal) else mask_name(j["customer_name"])

    def rows(sql):
        return [dict(r) for r in con.execute(sql, (job_no,))]

    return {
        "job": {**dict(j), "customer_name": cust},
        "containers": rows("SELECT * FROM container_move WHERE job_no=? ORDER BY src_line"),
        "charges": rows("SELECT * FROM charge WHERE job_no=? ORDER BY line_no"),
        "customs": rows("SELECT * FROM customs_decl WHERE job_no=?"),
        "permits": rows("SELECT * FROM permit WHERE job_no=?"),
        "review": rows("SELECT kind, severity, detail, src_file, src_line FROM review_item WHERE ref=?"),
    }


def evidence_for_job(con: sqlite3.Connection, job_no: str) -> dict:
    """Masked evidence linked to a job, with source references, and its document comparisons."""
    ev = [dict(r) for r in con.execute(
        """SELECT e.evidence_id, e.source_type, e.src_file, e.src_loc, e.doc_type, e.doc_no, e.doc_date, e.title,
                  e.text_masked, e.tags, e.extraction, e.confidence, e.needs_review, l.method, l.status, l.detail
           FROM evidence_link l JOIN evidence e ON e.evidence_id=l.evidence_id
           WHERE l.job_no=? ORDER BY e.source_type DESC, e.doc_date, e.src_file""", (job_no,))]
    cmp_ = [dict(r) for r in con.execute(
        """SELECT * FROM doc_comparison WHERE job_no=?
           ORDER BY CASE result WHEN 'mismatch' THEN 0 WHEN 'uncertain' THEN 1 WHEN 'cosmetic' THEN 2 ELSE 3 END,
                    field""", (job_no,))]
    return {"evidence": ev, "comparisons": cmp_}


RESTRICTED_SOURCES = {"exports/SE16_PTYMST.txt", "company_files/telegram_contacts.csv"}


def trace(root: Path, src_file: str, src_line: int) -> str:
    """Return the original export line a record was imported from.

    Lines from restricted sources are returned masked.
    """
    path = (root / src_file).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("unknown source file")
    lines = path.read_bytes().decode("cp1252", errors="replace").splitlines()
    if not 1 <= src_line <= len(lines):
        raise ValueError("line out of range")
    line = lines[src_line - 1]
    if src_file in RESTRICTED_SOURCES:
        line = re.sub(r"\d", "9", re.sub(r"[A-Za-z]", "x", line))
    return line


def trace_evidence(con: sqlite3.Connection, rcon: sqlite3.Connection | None, evidence_id: int) -> dict:
    """Source reference of one piece of evidence: file, sheet/row or page range, pages and how they were read.

    With a restricted connection (staff with access) the unmasked extracted text is included.
    """
    e = con.execute("SELECT * FROM evidence WHERE evidence_id=?", (evidence_id,)).fetchone()
    if not e:
        raise ValueError("unknown evidence id")
    out = {k: e[k] for k in ("src_file", "src_loc", "source_type", "doc_type", "doc_no", "extraction", "confidence")}
    out["pages"] = [dict(r) for r in con.execute(
        "SELECT page, extraction, rotation, confidence FROM evidence_page WHERE evidence_id=? ORDER BY page",
        (evidence_id,))]
    out["text"] = e["text_masked"]
    if rcon is not None:
        r = rcon.execute("SELECT text FROM raw_text WHERE src_file=? AND src_loc=?", (e["src_file"], e["src_loc"])).fetchone()
        out["text"] = r[0] if r else None
    return out
