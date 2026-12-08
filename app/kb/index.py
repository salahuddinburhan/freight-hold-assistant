"""Build and refresh the masked procedure / closed-case index, and audit it for personal data.

Flow (`build_index`):
1. Catalog from the register and case index (app/kb/catalog.py), with review flags.
2. Each listed PDF is read with the Phase 2 reader (native text or local OCR) and split into
   page/section passages (app/kb/passages.py).
3. Closed-case header values (customer, handler) go to the restricted name list
   (pii.db known_person) and are never indexed.
4. Every passage title and body passes PrivacyGateway.for_index(); a passage that still looks
   personal after masking is withheld and flagged, never indexed.
5. Masked passages go to kb_passage and the FTS table; the same masked strings are the only
   input of the embedder (app/kb/retrieve.py).
6. The catalog version (content + eligible versions) is stored; when it changes, cached
   retrieval results for older versions are deleted. Passages of superseded versions are kept,
   so references already recorded on historical tickets still resolve (as superseded).
7. `privacy_audit()` re-scans the stored index for detectable personal data and for any of the
   case header names, and records the result.
"""
from __future__ import annotations

import json
import re
from datetime import datetime

from app.db import connect_app, connect_restricted
from app.kb.catalog import build_catalog
from app.kb.passages import read_document
from app.privacy import PrivacyGateway, PrivacyViolation

_ORG = re.compile(r"(?i)\b(sdn|bhd|berhad|enterprise|trading|industries|corporation|corp|co|ltd|plc|llp|"
                  r"holdings|resources|logistics|manufacturing|marketing|services|supplies|engineering|global|"
                  r"international|electronics|foods?|plastics?|precision)\b\.?")


_INCORPORATED = re.compile(r"(?i)\b(sdn|bhd|berhad|ltd|limited|plc|llp|plt|corp|corporation|inc|pte|gmbh)\b\.?")


def _person_part(customer: str) -> str | None:
    """'Lim ... Enterprise' -> 'Lim ...' (a sole proprietor's name); plain company names -> None.

    Phase 7 fix: an incorporated company ('... Sdn Bhd', 'Berhad', 'Ltd') is a legal entity, not a
    person, so its name is never put on the personal name list (it was before, which over-masked
    company names and made leak scans report them as people)."""
    if _INCORPORATED.search(customer):
        return None
    words = customer.split()
    kept = []
    for w in words:
        if _ORG.fullmatch(w):
            break
        kept.append(w)
    return " ".join(kept) if len(kept) >= 2 and len(kept) < len(words) else None


def build_index(settings, con=None, rcon=None, gw: PrivacyGateway | None = None) -> dict:
    con = con or connect_app(settings)
    rcon = rcon or connect_restricted(settings)
    cat = build_catalog(settings.company_dir, settings.scenario_date)
    old_version = (con.execute("SELECT value FROM kb_meta WHERE key='catalog_version'").fetchone() or [None])[0]

    docs = {d.doc_id: d for d in cat.docs}
    read: dict[str, tuple] = {}
    for d in cat.docs:
        if d.sha256 is None:
            continue
        read[d.doc_id] = read_document(settings.company_dir / d.file, d.doc_id, d.kind, rcon)

    # case header people -> restricted name list (before anything is masked)
    rcon.execute("DELETE FROM known_person WHERE source LIKE 'closed_case:%'")
    header_names = set()
    for doc_id, (_p, extra) in read.items():
        h = extra.get("header") or {}
        for n, src in ((h.get("Handler"), "closed_case:handler"), (_person_part(h.get("Customer") or ""), "closed_case:customer")):
            n = re.sub(r"\s+", " ", n or "").strip()
            if len(n) >= 3:
                header_names.add(n)
                rcon.execute("INSERT OR IGNORE INTO known_person(name_key,name,source) VALUES (?,?,?)", (n.upper(), n, src))
    rcon.commit()
    gw = gw or PrivacyGateway.from_settings(settings, rcon)
    gw.add_names(header_names)

    con.execute("DELETE FROM kb_flag")
    for kind, doc_id, detail in cat.flags:
        con.execute("INSERT OR IGNORE INTO kb_flag(kind,doc_id,detail) VALUES (?,?,?)", (kind, doc_id, detail))
    con.execute("DELETE FROM kb_document")
    con.execute("DELETE FROM kb_passage")
    con.execute("DELETE FROM kb_passage_fts")
    n_pass = withheld = ocr_pages = 0
    for d in cat.docs:
        passages, extra = read.get(d.doc_id, ([], {}))
        ocr_pages += extra.get("ocr_pages", 0)
        con.execute(
            "INSERT INTO kb_document VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (d.doc_id, d.kind, d.doc_code, d.version, d.title, d.effective_date, d.status, d.file, d.sha256,
             d.pages, int(d.eligible), d.direction, d.job_no, d.carrier, extra.get("cause_code"),
             extra.get("quality"), extra.get("quality_notes"), d.src_file, d.src_line))
        if d.kind == "case" and extra.get("quality") != "complete":
            con.execute("INSERT OR IGNORE INTO kb_flag(kind,doc_id,detail) VALUES (?,?,?)",
                        (f"case_{extra.get('quality')}", d.doc_id, extra.get("quality_notes") or ""))
        for p in passages:
            try:
                body = gw.for_index(p.text)
                title = gw.for_index(p.section_title) if p.section_title else ""
            except PrivacyViolation as e:
                withheld += 1
                con.execute("INSERT OR IGNORE INTO kb_flag(kind,doc_id,detail) VALUES (?,?,?)",
                            ("passage_withheld", d.doc_id, f"{p.passage_id}: {e}"))
                continue
            con.execute("INSERT INTO kb_passage VALUES (?,?,?,?,?,?)",
                        (p.passage_id, d.doc_id, p.page, p.section, title, body))
            con.execute("INSERT INTO kb_passage_fts(passage_id,title,body) VALUES (?,?,?)",
                        (p.passage_id, f"{d.title or ''} {title}", body))
            n_pass += 1
        if passages == [] and d.sha256:
            con.execute("INSERT OR IGNORE INTO kb_flag(kind,doc_id,detail) VALUES (?,?,?)",
                        ("no_text", d.doc_id, "no numbered sections could be read"))

    version = cat.version
    stale = con.execute("DELETE FROM kb_result_cache WHERE catalog_version<>?", (version,)).rowcount
    for k, v in (("catalog_version", version), ("scenario_date", settings.scenario_date.isoformat()),
                 ("built_at", datetime.now().isoformat(timespec="seconds"))):
        con.execute("INSERT OR REPLACE INTO kb_meta VALUES (?,?)", (k, v))
    con.commit()
    audit = privacy_audit(con, gw, header_names)
    return {
        "catalog_version": version, "previous_version": old_version, "stale_cache_rows_deleted": stale,
        "documents": len(cat.docs), "procedures": sum(d.kind == "procedure" for d in cat.docs),
        "eligible_procedures": sorted(d.doc_id for d in cat.docs if d.eligible),
        "cases": sum(d.kind == "case" for d in cat.docs), "passages": n_pass, "withheld_passages": withheld,
        "ocr_pages": ocr_pages, "flags": len(cat.flags), "privacy_audit": audit,
    }


def privacy_audit(con, gw: PrivacyGateway, header_names=()) -> dict:
    """Scan everything searchable or traced for personal data the gateway can detect,
    and for any closed-case customer/handler name (case-insensitive)."""
    keys = [re.sub(r"\s+", " ", n).strip().upper() for n in header_names if n]
    texts = [("passage", r[0], f"{r[1]}\n{r[2]}") for r in con.execute(
        "SELECT passage_id, section_title, text_masked FROM kb_passage")]
    texts += [("fts", r[0], f"{r[1]}\n{r[2]}") for r in con.execute("SELECT passage_id, title, body FROM kb_passage_fts")]
    texts += [("document", r[0], r[1] or "") for r in con.execute("SELECT doc_id, title FROM kb_document")]
    texts += [("trace", str(r[0]), r[1]) for r in con.execute("SELECT trace_id, query_masked FROM kb_trace")]
    texts += [("cache", r[0], r[1]) for r in con.execute("SELECT query_key, result_json FROM kb_result_cache")]
    hits = []
    for where, ref, t in texts:
        kinds = gw.find_pii(t)
        up = re.sub(r"\s+", " ", t).upper()
        if any(re.search(r"(?<![A-Z0-9])" + re.escape(k) + r"(?![A-Z0-9])", up) for k in keys):
            kinds.append("case_header_name")
        if kinds:
            hits.append({"where": where, "ref": ref, "kinds": sorted(set(kinds))})
    res = {"checked": len(texts), "names_checked": len(keys), "findings": len(hits), "examples": hits[:5]}
    con.execute("INSERT OR REPLACE INTO kb_meta VALUES ('privacy_audit', ?)", (json.dumps(res),))
    con.commit()
    return res
