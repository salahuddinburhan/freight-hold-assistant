"""Compare consignee, gross weight and quantities across the documents linked to one shipment.

Like is compared with like:
- consignee: B/L consignee, invoice buyer, packing-list consignee, K1 importer
- gross_weight_kg: B/L and packing list (units normalised to kg; equal within printing precision;
  a difference within 1 percent is not a mismatch, SOP-IMP-07 v3 section 2.2)
- packages: B/L and packing list (count and package unit, e.g. 46 CTNS = 46 CARTONS)
- goods_qty: invoice quantity column total and the K1/K2 declared quantity

Results: match (identical), cosmetic (equal once formatting/units are normalised),
within_tolerance (weight differs by at most 1 percent),
mismatch (substantive; both pages are cited and a review item is raised),
uncertain (a value could not be read reliably, e.g. low OCR confidence; raised for review),
not_comparable (different package units).
"""
from __future__ import annotations

import sqlite3
from decimal import Decimal
from difflib import SequenceMatcher
from itertools import combinations

WEIGHT_TOLERANCE = Decimal("0.01")  # SOP-IMP-07 v3 2.2

FIELD_LABEL = {"consignee": "consignee", "gross_weight_kg": "gross weight", "packages": "packages",
               "goods_qty": "goods quantity"}
COMPARED_TYPES = ("BL", "INV", "PL", "K1", "K2")


def _ref(r) -> str:
    return f"{r['doc_type']} {r['src_file']} p.{r['page']}"


def compare_values(field: str, a, b) -> tuple[str, str]:
    """a, b: rows with raw_value, norm_value, unit, certain. Returns (result, short reason)."""
    if a["norm_value"] is None or b["norm_value"] is None:
        return "uncertain", "value could not be read"
    same_raw = (a["raw_value"] or "").strip() == (b["raw_value"] or "").strip()
    if field == "consignee":
        if a["norm_value"] == b["norm_value"]:
            return ("match", "") if same_raw else ("cosmetic", "same name, different formatting")
        ratio = SequenceMatcher(None, a["norm_value"], b["norm_value"]).ratio()
        if not (a["certain"] and b["certain"]):
            return "uncertain", "a name could not be read reliably"
        if "ocr" in (a["extraction"], b["extraction"]) and (
                ratio >= 0.9 or a["norm_value"] in b["norm_value"] or b["norm_value"] in a["norm_value"]):
            return "uncertain", f"names differ slightly (similarity {ratio:.2f}); may be a scan reading error"
        return "mismatch", "different names"
    if field == "gross_weight_kg":
        va, vb = Decimal(a["norm_value"]), Decimal(b["norm_value"])
        tol = Decimal(a["unit"] or "0") + Decimal(b["unit"] or "0")
        if abs(va - vb) <= tol:
            return ("match", "") if same_raw else ("cosmetic", "same weight, different formatting/unit")
        if not (a["certain"] and b["certain"]):
            return "uncertain", f"weights differ by {abs(va - vb):g} kg but a value is uncertain"
        pct = abs(va - vb) / max(va, vb) * 100
        if abs(va - vb) <= max(va, vb) * WEIGHT_TOLERANCE:
            return "within_tolerance", f"differs by {abs(va - vb):g} kg ({pct:.2f}%), within 1% (SOP-IMP-07 2.2)"
        return "mismatch", f"differs by {abs(va - vb):g} kg ({pct:.1f}%)"
    if field == "packages":
        if a["unit"] != b["unit"]:
            return "not_comparable", f"different package units ({a['unit']} vs {b['unit']})"
        if int(a["norm_value"]) == int(b["norm_value"]):
            return ("match", "") if same_raw else ("cosmetic", "same count, different formatting")
        if not (a["certain"] and b["certain"]):
            return "uncertain", "counts differ but a value is uncertain"
        return "mismatch", f"differs by {abs(int(a['norm_value']) - int(b['norm_value']))}"
    if field == "goods_qty":
        if int(a["norm_value"]) == int(b["norm_value"]):
            return ("match", "") if same_raw else ("cosmetic", "same quantity, different formatting")
        if not (a["certain"] and b["certain"]):
            return "uncertain", "quantities differ but a value is uncertain"
        return "mismatch", f"differs by {abs(int(a['norm_value']) - int(b['norm_value'])):,}"
    raise ValueError(field)


def compare_job(con: sqlite3.Connection, job_no: str, gw=None, rcon=None) -> list[dict]:
    rows = con.execute(
        f"""SELECT f.*, e.doc_type, e.src_file, e.extraction FROM doc_field f
            JOIN evidence e ON e.evidence_id=f.evidence_id
            JOIN evidence_link l ON l.evidence_id=e.evidence_id AND l.status='linked'
            WHERE l.job_no=? AND e.doc_type IN ({','.join('?' * len(COMPARED_TYPES))})
            ORDER BY f.field, e.doc_type, e.src_file""",
        (job_no, *COMPARED_TYPES),
    ).fetchall()
    by_field: dict[str, list] = {}
    for r in rows:
        r = dict(r)
        if rcon is not None and r["field"] == "consignee":  # compare real names, not their masked form
            raw = rcon.execute("SELECT raw_value, norm_value FROM field_raw WHERE evidence_id=? AND field=?",
                               (r["evidence_id"], r["field"])).fetchone()
            if raw:
                r["shown_value"] = r["raw_value"]
                r["raw_value"], r["norm_value"] = raw[0], raw[1]
        by_field.setdefault(r["field"], []).append(r)
    out = []
    for field, rs in by_field.items():
        for a, b in combinations(rs, 2):
            if a["evidence_id"] == b["evidence_id"]:
                continue
            result, why = compare_values(field, a, b)
            va, vb = a.get("shown_value", a["raw_value"]), b.get("shown_value", b["raw_value"])
            detail = f"{FIELD_LABEL[field]}: {_ref(a)} '{va}' vs {_ref(b)} '{vb}'"
            if why:
                detail += f" ({why})"
            out.append({"job_no": job_no, "field": field, "ev_a": a["evidence_id"], "ev_b": b["evidence_id"],
                        "value_a": va, "value_b": vb, "result": result, "detail": detail,
                        "a": a, "b": b})
    return out


def compare_all(con: sqlite3.Connection, gw=None, rcon=None) -> dict:
    con.execute("DELETE FROM doc_comparison")
    counts: dict[str, int] = {}
    jobs = [r[0] for r in con.execute("SELECT DISTINCT job_no FROM evidence_link WHERE status='linked' ORDER BY 1")]
    for j in jobs:
        for c in compare_job(con, j, gw, rcon):
            detail = gw.mask_text(c["detail"]) if gw else c["detail"]
            con.execute("INSERT OR REPLACE INTO doc_comparison VALUES (?,?,?,?,?,?,?,?)",
                        (j, c["field"], c["ev_a"], c["ev_b"], c["value_a"], c["value_b"], c["result"], detail))
            counts[f"compare_{c['result']}"] = counts.get(f"compare_{c['result']}", 0) + 1
            if c["result"] in ("mismatch", "uncertain"):
                kind = "doc_mismatch" if c["result"] == "mismatch" else "doc_uncertain"
                con.execute(
                    "INSERT OR IGNORE INTO review_item(kind,severity,src_file,src_line,ref,detail) VALUES (?,?,?,?,?,?)",
                    (kind, "warning" if kind == "doc_mismatch" else "info", c["a"]["src_file"], c["a"]["page"], j,
                     detail),
                )
    return counts
