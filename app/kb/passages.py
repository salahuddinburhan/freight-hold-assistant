"""Split procedure and case PDFs into section/page passages (unmasked; masking happens in index.py).

Text comes from the Phase 2 reader (`load_pages`): native text layer, or local OCR for scanned
pages. A passage is one numbered top-level section on one physical page; a section that runs
over a page break becomes two passages with the same section number and their own page.
Running headers/footers are dropped. Case header blocks (job, customer, handler) are never
indexed: the customer and handler values are returned separately so they can be added to the
restricted name list and masked wherever they reappear in the body.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from app.ingest.documents import Page, load_pages

_SECTION = re.compile(r"^(\d{1,2})\.\s+(\S.*)$")
_FOOTER = re.compile(r"^(Selat Bestari Logistics \||Fictional document for a training exercise|Page \d+ of \d+)")
_DOC_HEADER = re.compile(r"^Document \S+, version \d+\.")


@dataclass
class RawPassage:
    passage_id: str
    doc_id: str
    page: int
    section: str
    section_title: str
    text: str  # unmasked


def _clean_lines(page: Page) -> list[str]:
    out = []
    for ln in page.text.splitlines():
        ln = ln.strip()
        if not ln or _FOOTER.match(ln):
            continue
        # footer fragments can be merged into the last body line by the line grouper
        ln = re.sub(r"\s*Fictional document for a training exercise.*$", "", ln)
        ln = re.sub(r"\s*Page \d+ of \d+$", "", ln)
        if ln:
            out.append(ln)
    return out


def split_sections(doc_id: str, pages: list[Page], skip_until_section: bool = True) -> list[RawPassage]:
    """Passages per (page, top-level section). Text before the first section on page 1 is a header."""
    out: list[RawPassage] = []
    sec, title = None, ""
    for pg in pages:
        buf: list[str] = []

        def flush():
            if sec is not None and buf:
                out.append(RawPassage(f"{doc_id}_p{pg.number}_s{sec}", doc_id, pg.number, sec, title, "\n".join(buf)))

        for ln in _clean_lines(pg):
            m = _SECTION.match(ln)
            if m and not re.match(r"^\d+\.\d", ln):
                flush()
                buf = [ln]
                sec, title = m[1], m[2].strip()
            elif sec is None and skip_until_section:
                continue  # document title, header lines, case header block
            else:
                buf.append(ln)
        flush()
    return out


# --- closed cases ---------------------------------------------------------------

_LABELS = ("Job", "Direction", "Carrier", "Customer", "Closed", "Handler")


def case_header(page: Page) -> dict[str, str]:
    """Header values by column (x position of the label row). Restricted use only."""
    words = page.words
    label_row = None
    for w in words:
        if w[4] == "Handler":
            label_row = w
    if not label_row:
        return {}
    y = (label_row[1] + label_row[3]) / 2
    cols = sorted((w[0], w[4]) for w in words if w[4] in _LABELS and abs((w[1] + w[3]) / 2 - y) < 4)
    stop = min((w[1] for w in words if w[4] == "1." and w[1] > y), default=10_000)
    vals: dict[str, list] = {c[1]: [] for c in cols}
    for w in sorted(words, key=lambda w: (round(w[1]), w[0])):
        if y + 4 < (w[1] + w[3]) / 2 < stop:
            col = max((c for c in cols if c[0] <= w[0] + 2), default=cols[0])
            vals[col[1]].append(w[4])
    return {k: " ".join(v) for k, v in vals.items()}


_CAUSE_MAP = [  # 'Cause found' wording -> related procedure code
    (r"tariff code|classification", "SOP-IMP-01"), (r"declared value|proof of payment", "SOP-IMP-02"),
    (r"physical examination", "SOP-IMP-03"), (r"import permit|agency approval", "SOP-IMP-04"),
    (r"duty and tax", "SOP-IMP-05"), (r"delivery order", "SOP-IMP-06"), (r"documents did not agree|amendment", "SOP-IMP-07"),
    (r"vessel arrived later|congested|gate slot", "SOP-IMP-08"), (r"warehouse could not|no trailer|driver", "SOP-IMP-09"),
    (r"after the vessel cut-off|verified gross mass", "SOP-EXP-01"), (r"export declaration|export licence|certificate", "SOP-EXP-02"),
    (r"rolled|no empty", "SOP-EXP-03"),
]
_QUESTIONABLE = [
    (r"waive the D&D by phone without approval", "waiver agreed without supervisor approval (POL-01 4.1/4.3)"),
    (r"another customer's invoice", "another customer's document was sent (POL-02 3.4)"),
    (r"would definitely be released", "release date promised before confirmation (POL-02 3.1)"),
]
_INCOMPLETE = [
    (r"Outcome not recorded", "outcome not recorded"),
    (r"\bTBC\b|handler left before updating", "action not recorded (note left as TBC)"),
]


def case_profile(passages: list[RawPassage]) -> dict:
    text = "\n".join(p.text for p in passages)
    cause = next((p.text for p in passages if p.section == "3"), "")
    code = next((c for rx, c in _CAUSE_MAP if re.search(rx, cause, re.I)), None)
    notes, quality = [], "complete"
    for rx, why in _INCOMPLETE:
        if re.search(rx, text, re.I):
            notes.append(why)
            quality = "incomplete"
    for rx, why in _QUESTIONABLE:
        if re.search(rx, text, re.I):
            notes.append(why)
            quality = "questionable"
    missing = {"1", "2", "3", "4", "5", "6"} - {p.section for p in passages}
    if missing:
        notes.append("missing sections " + ",".join(sorted(missing)))
        quality = quality if quality == "questionable" else "incomplete"
    return {"cause_code": code, "quality": quality, "quality_notes": "; ".join(notes)}


def read_document(path: Path, doc_id: str, kind: str, rcon=None) -> tuple[list[RawPassage], dict]:
    pages = load_pages(path, rcon)
    passages = split_sections(doc_id, pages)
    extra: dict = {"pages": len(pages), "ocr_pages": sum(1 for p in pages if p.extraction == "ocr")}
    if kind == "case" and pages:
        extra["header"] = case_header(pages[0])
        extra.update(case_profile(passages))
    return passages, extra
