"""Build the text a later phase may send to an AI model about one shipment.

Everything goes through the privacy gateway's `for_model()`, which masks and then
refuses if personal data is still detectable. Only masked evidence text is used;
images and the restricted store are never read here.
"""
from __future__ import annotations

import sqlite3

from app.privacy import PrivacyGateway
from app.search import evidence_for_job


def shipment_context(con: sqlite3.Connection, gw: PrivacyGateway, job_no: str, question: str,
                     max_chars: int = 12000) -> str:
    ev = evidence_for_job(con, job_no)
    parts = [f"Question: {question}", f"Shipment: {job_no}", "Evidence (each item cites its source):"]
    for e in ev["evidence"]:
        if e["status"] != "linked":
            continue
        parts.append(f"[{e['source_type']} {e['src_file']} {e['src_loc']}] {e['title'] or ''}\n{e['text_masked']}")
    for c in ev["comparisons"]:
        if c["result"] in ("mismatch", "uncertain"):
            parts.append(f"[comparison {c['result']}] {c['detail']}")
    return gw.for_model("\n\n".join(parts)[:max_chars])
