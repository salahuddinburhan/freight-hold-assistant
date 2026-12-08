"""PDF evidence: native text, local OCR for scans, document types and bundles, key fields.

A PDF page is read natively when it carries a text layer; otherwise it is OCR'd
locally (app/ingest/ocr.py). Both paths produce word boxes, so the same
label-based field extraction works on native and scanned pages.

A file may be a bundle (e.g. B/L + invoice + packing list scanned together). Pages
are classified one by one and consecutive pages of the same document are grouped,
keeping the original page numbers.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pymupdf

from app.ingest.normalise import container_check_ok, normalise_container, normalise_job
from app.ingest.ocr import LOW_CONFIDENCE, ocr_page

NATIVE_MIN_CHARS = 40
OCR_FIELD_CONF = 80.0  # mean confidence of a value's words for the value to be trusted
OCR_WORD_MIN = 45.0


# --- pages --------------------------------------------------------------------

@dataclass
class Page:
    number: int  # 1-based page in the original PDF
    words: list  # (x0, y0, x1, y1, text, conf, line_key)
    extraction: str  # native / ocr
    confidence: float | None = None
    rotation: int = 0

    @property
    def lines(self) -> list[list]:
        """Words grouped into visual lines, top to bottom, left to right."""
        out: list[list] = []
        for w in sorted(self.words, key=lambda w: ((w[1] + w[3]) / 2, w[0])):
            yc = (w[1] + w[3]) / 2
            if out and abs(yc - out[-1][0]) <= max(3.0, (w[3] - w[1]) * 0.45):
                out[-1][1].append(w)
            else:
                out.append([yc, [w]])
        return [sorted(ws, key=lambda w: w[0]) for _, ws in out]

    @property
    def text(self) -> str:
        return "\n".join(" ".join(w[4] for w in ln) for ln in self.lines)


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_pages(path: Path, rcon=None) -> list[Page]:
    """Read every page; OCR results are cached in the restricted store by file hash."""
    sha = file_sha(path)
    pages = []
    with pymupdf.open(path) as doc:
        for i, p in enumerate(doc, 1):
            words = [(*w[:5], 100.0, f"{w[5]}.{w[6]}") for w in p.get_text("words")]
            if sum(len(w[4]) for w in words) >= NATIVE_MIN_CHARS:
                pages.append(Page(i, words, "native", None, 0))
                continue
            row = rcon.execute("SELECT words_json, confidence, rotation FROM ocr_page WHERE sha256=? AND page=?",
                               (sha, i)).fetchone() if rcon else None
            if row:
                pages.append(Page(i, [tuple(w) for w in json.loads(row[0])], "ocr", row[1], row[2]))
                continue
            r = ocr_page(p)
            if rcon:
                rcon.execute("INSERT OR REPLACE INTO ocr_page VALUES (?,?,?,?,?)",
                             (sha, i, json.dumps(r.words), r.confidence, r.rotation))
                rcon.commit()
            pages.append(Page(i, r.words, "ocr", r.confidence, r.rotation))
    return pages


# --- document types -------------------------------------------------------------

# (type, pattern, weight); patterns tolerate common OCR slips (K1 -> Ki, Klang -> Kiang)
_CUES = [
    ("BL", r"BILL\s+OF\s+LADING", 5), ("BL", r"NON-?\s?NEGOTIABLE", 3), ("BL", r"NOTIFY\s+PARTY", 2),
    ("BL", r"FREIGHT\s+TERMS", 2), ("BL", r"SHIPPER'?S\s+LOAD", 2), ("BL", r"\bB/?L\s*NO", 1),
    ("INV", r"COMMERCIAL\s+INVOICE", 5), ("INV", r"INVOICE\s+NO", 2), ("INV", r"INCOTERM", 2),
    ("INV", r"\bSELLER\b", 1), ("INV", r"\bBUYER\b", 1), ("INV", r"UNIT\s+USD", 2),
    ("PL", r"PACKING\s+LIST", 5), ("PL", r"INVOICE\s+REF", 3), ("PL", r"NET\s+KG", 2), ("PL", r"GROSS\s+KG", 2),
    ("K1", r"FORM\s+K[1Il]\b", 5), ("K1", r"\bIMPORTER\b", 3), ("K1", r"\bK[1Il]/\d{2}/", 3),
    ("K2", r"FORM\s+K2\b", 5), ("K2", r"\bEXPORTER\b", 3), ("K2", r"\bK2/\d{2}/", 3),
    ("DECL", r"CUSTOMS\s+DECLARATION", 3), ("DECL", r"DECLARANT", 2),
    ("DO", r"DELIVERY\s+ORDER", 5), ("DO", r"\bD/O\s+NO", 3), ("DO", r"DELIVER\s+TO", 2),
    ("PERMIT", r"PERMIT\s*/\s*APPLICATION", 5), ("PERMIT", r"PERMIT\s+APPLICATION", 5), ("PERMIT", r"\bAPPLICANT\b", 2),
    ("PERMIT", r"\bPRM\d{4,}", 2), ("PERMIT", r"\bLICEN[CS]E\s*\(", 2),
]


def classify(text: str) -> tuple[str, int]:
    """Best document type for one page and its cue score (0 = no cue)."""
    up = text.upper()
    score: dict[str, int] = {}
    for t, rx, w in _CUES:
        if re.search(rx, up):
            score[t] = score.get(t, 0) + w
    decl = score.pop("DECL", 0)
    if decl:  # a customs form: K1 or K2 by importer/exporter cues
        k = "K2" if score.get("K2", 0) > score.get("K1", 0) else "K1"
        score[k] = score.get(k, 0) + decl
    if not score:
        return "UNKNOWN", 0
    best = max(score, key=score.get)
    return best, score[best]


# --- identifiers -----------------------------------------------------------------

_BL_RX = re.compile(r"\b([A-Z]{4})\s?(\d{8})\b")
_INV_RX = re.compile(r"\b([A-Z]{2}-\d{2}-\d{4})\b")
# invoice numbers as OCR reads them: S1-26-..., $|-26-..., 5I-26-...
_INV_OCR_RX = re.compile(r"(?<![\w$])([SE$5])([I1l|!])-(\d{2})-(\d{4})(?!\d)")
_FORM_RX = re.compile(r"\b(K[12])/(\d{2})/([A-Z]{3})/(\d{5,})")
_PRM_RX = re.compile(r"\bPRM\d{4,}\b")
_CNTR_RX = re.compile(r"\b[A-Za-z]{4}[\s-]?\d{6}[\s-]?\d\b")
_JOB_RX = re.compile(r"\b(?:IM|EX)[\s-]?\d{6}\b", re.I)


def identifiers(text: str, carriers: set[str] | None = None) -> dict[str, set[str]]:
    up = text.upper()
    cntrs = set()
    for m in _CNTR_RX.finditer(up):
        c = normalise_container(m[0])
        if c and container_check_ok(c):
            cntrs.add(c)
    bls = {a + b for a, b in _BL_RX.findall(up) if not carriers or a in carriers}
    bls -= {c[:4] + c[4:] for c in cntrs}
    return {
        "job": {normalise_job(m) for m in _JOB_RX.findall(up)} - {None},
        "bl": {b for b in bls if not re.fullmatch(r"[A-Z]{4}\d{7}", b)},
        "container": cntrs,
        "invoice": set(_INV_RX.findall(up)) | {("E" if a == "E" else "S") + f"I-{y}-{n}"
                                                for a, _, y, n in _INV_OCR_RX.findall(text)},
        "form": {"/".join(m) for m in _FORM_RX.findall(up)},
        "permit": set(_PRM_RX.findall(up)),
    }


_TO_DIGIT = str.maketrans({"O": "0", "Q": "0", "D": "0", "I": "1", "L": "1", "|": "1", "!": "1", "S": "5",
                           "$": "5", "B": "8", "Z": "2", "G": "6", "T": "7"})
_TO_LETTER = str.maketrans({"0": "O", "1": "I", "5": "S", "8": "B", "2": "Z", "6": "G", "7": "T", "|": "I"})


def _one_off(a: str, b: str) -> bool:
    return len(a) == len(b) and sum(x != y for x, y in zip(a, b)) <= 1


def repair_ids(text: str, known: dict[str, set[str]]) -> dict[str, set[str]]:
    """Identifiers misread by OCR (PLON26.. for PLCN26.., KMRUS828609, 81-26-4257), repaired by
    swapping look-alike characters and accepted only when the result is a known number."""
    up = (text or "").upper()
    out: dict[str, set[str]] = {"bl": set(), "container": set(), "invoice": set()}
    for m in re.finditer(r"(?<![A-Z0-9])([A-Z0-9|$]{4})[\s-]?([0-9A-Z|$]{8})(?![A-Z0-9])", up):
        pre, num = m[1].translate(_TO_LETTER), m[2].translate(_TO_DIGIT)
        if not num.isdigit() or m[1] + m[2] in known.get("bl", ()):
            continue
        cands = {b for b in known.get("bl", ()) if b[4:] == num and _one_off(b[:4], pre)}
        if len(cands) == 1:
            out["bl"] |= cands
    for m in re.finditer(r"(?<![A-Z0-9])([A-Z0-9|$]{4})[\s-]?([0-9A-Z|$]{6})[\s-]?([0-9A-Z|$])(?![A-Z0-9])", up):
        c = m[1].translate(_TO_LETTER) + (m[2] + m[3]).translate(_TO_DIGIT)
        if re.fullmatch(r"[A-Z]{4}\d{7}", c) and container_check_ok(c) and (c in known.get("container", ()) or not known.get("container")):
            out["container"].add(c)
    for m in re.finditer(r"(?<![A-Z0-9])([A-Z0-9$|!]{2})-(\d{2})-(\d{4})(?!\d)", up):
        if m[1].translate(_TO_LETTER) in ("SI", "EI"):
            continue  # reads as a valid prefix already: never turn one valid number into another
        cands = {i for i in known.get("invoice", ()) if i[3:] == f"{m[2]}-{m[3]}" and
                 _one_off(i[:2], m[1].translate(_TO_LETTER))}
        if len(cands) == 1:
            out["invoice"] |= cands
    return out


# --- label-based field reading ------------------------------------------------------

def _norm_tok(t: str) -> str:
    return re.sub(r"[^A-Z0-9/]", "", t.upper())


def find_label(page: Page, label: str) -> list[tuple]:
    """Boxes (x0, y0, x1, y1, line_index, end_word_index) where the label words appear in a line."""
    toks = [_norm_tok(t) for t in label.split()]
    hits = []
    for li, ln in enumerate(page.lines):
        norm = [_norm_tok(w[4]) for w in ln]
        for i in range(len(ln) - len(toks) + 1):
            if all(norm[i + k] == toks[k] or (len(toks[k]) > 4 and _close(norm[i + k], toks[k]))
                   for k in range(len(toks))):
                ws = ln[i:i + len(toks)]
                hits.append((min(w[0] for w in ws), min(w[1] for w in ws), max(w[2] for w in ws),
                             max(w[3] for w in ws), li, i + len(toks)))
    return hits


def _close(a: str, b: str) -> bool:
    """One OCR slip allowed (substitution, drop or insertion)."""
    if abs(len(a) - len(b)) > 1:
        return False
    from difflib import SequenceMatcher
    return SequenceMatcher(None, a, b).ratio() >= 0.85


_LABEL_WORDS = {"B/L", "NO", "NO.", "VESSEL", "VOYAGE", "DATE", "OF", "ISSUE", "SHIPPER", "CONSIGNEE", "NOTIFY",
                "PARTY", "PORT", "LOADING", "DISCHARGE", "CONTAINER", "SEAL", "FREIGHT", "TERMS", "PACKAGES",
                "GROSS", "WEIGHT", "INVOICE", "REF.", "INCOTERM", "SELLER", "BUYER", "IMPORTER", "EXPORTER",
                "DECLARANT", "STATION", "SUBMITTED", "QUANTITY", "HS", "CODE", "DESCRIPTION", "VALUE", "/",
                "CONTAINERS", "CONTAINER(S)", "DELIVER", "TO", "D/O", "APPLICANT"}


def _is_label_line(ws) -> bool:
    return all(_norm_tok(w[4]) in {_norm_tok(x) for x in _LABEL_WORDS} or not _norm_tok(w[4]) for w in ws)


def value_below(page: Page, label: str, max_lines: int = 1) -> tuple[str, list] | None:
    """Text printed under a label, within the label's column."""
    lines = page.lines
    for x0, y0, x1, y1, li, end in find_label(page, label):
        yc, h = (y0 + y1) / 2, max(y1 - y0, 6)
        # the column ends where the next label on the same row starts (OCR may split the row)
        right = min((w[0] for ln in lines[max(0, li - 1):li + 2] for w in ln
                     if w[0] > x1 + 12 and abs((w[1] + w[3]) / 2 - yc) < 0.8 * h), default=1e9)
        out, used = [], []
        for ln in lines[li + 1:li + 1 + 4]:
            ws = [w for w in ln if w[0] >= x0 - 25 and w[0] < right - 2]
            if not ws or _is_label_line(ws):
                continue
            out.append(" ".join(w[4] for w in ws))
            used += ws
            if len(out) >= max_lines:
                break
        if out:
            return " ".join(out).strip(), used
    return None


def line_with(page: Page, rx: str) -> tuple[re.Match, list] | None:
    """First line matching rx, with its words."""
    for ln in page.lines:
        m = re.search(rx, " ".join(w[4] for w in ln), re.I)
        if m:
            return m, ln
    return None


_LEGAL = {"SDN", "BHD", "GMBH", "LTD", "INC", "LLC", "PTE", "PTY", "PVT", "CO", "AB", "PT", "BV", "SA", "AG", "KK"}


def plausible_party(raw: str) -> bool:
    """A company name read from a page: at least two words, one of them a real name word."""
    words = re.findall(r"[A-Za-z]{2,}", raw or "")
    return len(words) >= 2 and any(len(w) >= 3 and w.upper() not in _LEGAL for w in words) and \
        not re.search(r"\d", raw or "")


# --- values ---------------------------------------------------------------------------

def parse_number(raw: str) -> Decimal | None:
    """'1,767.8' / '1.767,8' / '23 175.1' -> Decimal."""
    s = re.sub(r"\s", "", raw or "")
    s = s.replace("O", "0").replace("o", "0")
    if not re.fullmatch(r"\d[\d.,]*", s):
        return None
    if s.count(".") > 1 and "," not in s and re.fullmatch(r"\d{1,3}(\.\d{3})+\.\d", s):
        s = s.replace(".", ",", s.count(".") - 1)  # OCR read '1,739.3' as '1.739.3'
    if "," in s and "." in s:
        s = s.replace(",", "") if s.rfind(".") > s.rfind(",") else s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+", s) else s.replace(",", ".")
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


_WEIGHT_UNITS = {"KG": Decimal(1), "KGS": Decimal(1), "KILOS": Decimal(1), "MT": Decimal(1000),
                 "TON": Decimal(1000), "TONS": Decimal(1000), "TONNES": Decimal(1000), "T": Decimal(1000),
                 "LB": Decimal("0.45359237"), "LBS": Decimal("0.45359237")}
_PKG_UNITS = {"CARTON": "CARTON", "CARTONS": "CARTON", "CTN": "CARTON", "CTNS": "CARTON", "CT": "CARTON",
              "PALLET": "PALLET", "PALLETS": "PALLET", "PLT": "PALLET", "PLTS": "PALLET",
              "PKG": "PACKAGE", "PKGS": "PACKAGE", "PACKAGE": "PACKAGE", "PACKAGES": "PACKAGE",
              "BAG": "BAG", "BAGS": "BAG", "DRUM": "DRUM", "DRUMS": "DRUM", "CASE": "CASE", "CASES": "CASE",
              "BUNDLE": "BUNDLE", "BUNDLES": "BUNDLE", "ROLL": "ROLL", "ROLLS": "ROLL", "COIL": "COIL", "COILS": "COIL"}


def parse_weight(raw: str) -> tuple[Decimal, Decimal, str] | None:
    """Weight in kg, the rounding tolerance implied by how it was printed, and the printed unit."""
    m = re.search(r"([\d][\d.,\s]*\d|\d)\s*(KGS?|KILOS|MT|TONNES|TONS?|T|LBS?)\b", raw or "", re.I)
    if not m:
        return None
    n = parse_number(m[1])
    if n is None:
        return None
    factor = _WEIGHT_UNITS[m[2].upper()]
    exp = n.as_tuple().exponent
    half_unit = Decimal(5) * Decimal(10) ** (exp - 1) if exp < 0 else Decimal("0.5")
    return n * factor, half_unit * factor, m[2].upper()


def parse_packages(raw: str) -> tuple[int, str] | None:
    m = re.search(r"(\d[\d,]*)\s*([A-Za-z]+)", raw or "")
    if not m or m[2].upper() not in _PKG_UNITS:
        return None
    n = parse_number(m[1])
    return (int(n), _PKG_UNITS[m[2].upper()]) if n is not None else None


# --- documents -----------------------------------------------------------------------------

@dataclass
class Field:
    name: str
    raw: str
    norm: str | None
    unit: str | None
    page: int
    certain: bool = True


@dataclass
class Document:
    src_file: str
    doc_type: str
    pages: list[Page]
    ids: dict[str, set[str]] = field(default_factory=dict)
    fields: dict[str, Field] = field(default_factory=dict)
    doc_no: str | None = None
    doc_date: str | None = None
    needs_review: bool = False
    review_reasons: list[str] = field(default_factory=list)

    @property
    def page_range(self) -> str:
        a, b = self.pages[0].number, self.pages[-1].number
        return f"pages={a}" if a == b else f"pages={a}-{b}"

    @property
    def extraction(self) -> str:
        kinds = {p.extraction for p in self.pages}
        return kinds.pop() if len(kinds) == 1 else "mixed"

    @property
    def confidence(self) -> float | None:
        c = [p.confidence for p in self.pages if p.confidence is not None]
        return min(c) if c else None

    @property
    def text(self) -> str:
        return "\n\n".join(p.text for p in self.pages)


def _doc_number(doc_type: str, ids: dict[str, set[str]], first: Page) -> str | None:
    pick = {"BL": "bl", "DO": "bl", "INV": "invoice", "PL": "invoice", "K1": "form", "K2": "form",
            "PERMIT": "permit"}.get(doc_type)
    if doc_type in ("INV", "PL"):
        v = value_below(first, "INVOICE NO.") or value_below(first, "INVOICE REF.")
        if v and (inv := identifiers(v[0])["invoice"]) and len(inv) == 1:
            return inv.pop()
    if doc_type == "BL":
        v = value_below(first, "B/L NO.")
        if v and _BL_RX.search(v[0].upper()):
            return "".join(_BL_RX.search(v[0].upper()).groups())
    vals = sorted(ids.get(pick, ())) if pick else []
    return vals[0] if len(vals) == 1 else None


def split_bundle(src_file: str, pages: list[Page], carriers: set[str] | None = None) -> list[Document]:
    docs: list[Document] = []
    for p in pages:
        dtype, score = classify(p.text)
        unreadable = p.confidence is not None and p.confidence < 45
        ids = identifiers(p.text, carriers)
        if docs and (dtype == "UNKNOWN" and not unreadable or dtype == docs[-1].doc_type):
            prev = docs[-1]
            new_no = _doc_number(dtype, ids, p) if dtype != "UNKNOWN" else None
            if not (new_no and prev.doc_no and new_no != prev.doc_no):
                prev.pages.append(p)  # continuation page of the same document
                for k, v in ids.items():
                    prev.ids.setdefault(k, set()).update(v)
                continue
        d = Document(src_file, dtype if not unreadable else "UNKNOWN", [p], ids)
        d.doc_no = _doc_number(d.doc_type, ids, p)
        if unreadable:
            d.needs_review = True
            d.review_reasons.append(f"page {p.number} is unreadable (OCR confidence {p.confidence:.0f})")
        elif d.doc_type == "UNKNOWN":
            d.needs_review = True
            d.review_reasons.append(f"page {p.number}: document type not recognised")
        docs.append(d)
    for d in docs:
        sparse = [p.number for p in d.pages if p.extraction == "ocr" and len(p.words) < 15]
        if sparse and not d.needs_review:
            d.needs_review = True
            d.review_reasons.append(f"almost no readable text on page(s) {', '.join(map(str, sparse))}: verify the original")
        low = [p.number for p in d.pages if p.confidence is not None and p.confidence < LOW_CONFIDENCE]
        if low and not d.needs_review:
            d.needs_review = True
            d.review_reasons.append(f"low OCR confidence on page(s) {', '.join(map(str, low))}: verify values")
        extract_fields(d)
    return docs


_DATE_RX = re.compile(r"\b(\d{2})/(\d{2})/(\d{4})\b")


def extract_fields(d: Document):
    """Consignee, gross weight, packages and goods quantity, each with its page."""
    t = d.doc_type
    ocr = d.extraction != "native"

    def put(name, raw, norm, unit, page, certain=True, words=None):
        if raw is None:
            return
        if ocr:  # an OCR value is only trusted if its own words were read confidently
            confs = [w[5] for w in (words or [])]
            if not confs or sum(confs) / len(confs) < OCR_FIELD_CONF or min(confs) < OCR_WORD_MIN:
                certain = False
            if page.confidence is not None and page.confidence < LOW_CONFIDENCE:
                certain = False
        d.fields[name] = Field(name, raw, norm, unit, page.number, certain)

    for p in d.pages:
        if not d.doc_date:
            for lab in ("DATE OF ISSUE", "DATE", "SUBMITTED"):
                v = value_below(p, lab)
                if v and (m := _DATE_RX.search(v[0])):
                    try:  # OCR can garble digits into an impossible date
                        d.doc_date = date(int(m[3]), int(m[2]), int(m[1])).isoformat()
                        break
                    except ValueError:
                        continue
        party_label = {"BL": "CONSIGNEE", "PL": "CONSIGNEE", "INV": "BUYER", "K1": "IMPORTER",
                       "DO": "DELIVER TO"}.get(t)
        if party_label and "consignee" not in d.fields and (v := value_below(p, party_label)):
            put("consignee", v[0], normalise_party(v[0]), None, p, plausible_party(v[0]), v[1])
        if t == "BL":
            if "gross_weight_kg" not in d.fields and (v := value_below(p, "GROSS WEIGHT")):
                w = parse_weight(v[0])
                put("gross_weight_kg", v[0], str(w[0]) if w else None, str(w[1]) if w else None, p, bool(w), v[1])
            if "packages" not in d.fields and (v := value_below(p, "PACKAGES")):
                k = parse_packages(v[0])
                put("packages", v[0], str(k[0]) if k else None, k[1] if k else None, p, bool(k), v[1])
        if t == "PL" and (hit := line_with(p, r"TOTAL\s*:?\s*(.*)")):
            m, lw = hit
            tot = m[1]
            if (g := re.search(r"Gross\s*([\d.,\s]+?)\s*(kgs?|mt|lbs?)\b", tot, re.I)):
                w = parse_weight(g[1] + " " + g[2])
                put("gross_weight_kg", g[0], str(w[0]) if w else None, str(w[1]) if w else None, p, bool(w), lw)
            k = parse_packages(tot)
            if k:
                put("packages", re.search(r"\d[\d,]*\s*[A-Za-z]+", tot)[0], str(k[0]), k[1], p, True, lw)
        if t in ("K1", "K2") and "goods_qty" not in d.fields and (v := value_below(p, "QUANTITY")):
            n = parse_number(v[0].split()[-1]) if v[0].split() else None
            put("goods_qty", v[0], str(int(n)) if n is not None and n == int(n) else None, "UNIT", p,
                n is not None, v[1])
    if t == "INV":
        _invoice_qty(d, put)
    for f in d.fields.values():
        if f.norm is None:
            f.certain = False


_ITEM_RX = re.compile(r"^(?P<desc>.*?[A-Za-z].*?)\s+(?P<qty>\d[\d,]*)\s+(?P<unit>\d+[.,]\d+)\s+(?P<amt>\d[\d,]*[.,]\d{2})$")


def _invoice_qty(d: Document, put):
    """Sum the Qty column. The total is trusted only if every line satisfies qty x unit price = amount
    and the line amounts add up to the printed TOTAL (so no line was missed)."""
    total, lines, ok, page, amounts, words = 0, 0, True, None, Decimal(0), []
    printed_total = None
    for p in d.pages:
        for ln in p.lines:
            s = " ".join(w[4] for w in ln)
            if (t := re.search(r"(?i)TOTAL.*?([\d][\d,]*[.,]\d{2})\s*$", s)):
                printed_total = parse_number(t[1])
                continue
            m = _ITEM_RX.match(s)
            if not m:
                continue
            q, u, a = parse_number(m["qty"]), parse_number(m["unit"]), parse_number(m["amt"])
            if None in (q, u, a):
                ok = False
                continue
            lines += 1
            total += int(q)
            amounts += a
            words += ln
            page = page or p
            if abs(q * u - a) > max(Decimal("0.02"), a * Decimal("0.001")):
                ok = False
    if printed_total is None or abs(printed_total - amounts) > Decimal("0.05"):
        ok = False  # a line was missed or misread
    if lines:
        put("goods_qty", f"{lines} line(s), total {total:,}", str(total), "UNIT", page, ok, words)


# --- consignee normalisation ------------------------------------------------------------------

_PARTY_SUBS = [
    (r"\bSDN\.?\s*BHD\.?", "SDN BHD"), (r"\bS/B\b", "SDN BHD"), (r"\bSB\b$", "SDN BHD"),
    (r"\bBERHAD\b", "BHD"), (r"\bBHD\.", "BHD"), (r"\bCOMPANY\b", "CO"), (r"\bCO\.", "CO"),
    (r"\bLIMITED\b", "LTD"), (r"\bLTD\.", "LTD"), (r"\bCORPORATION\b", "CORP"), (r"&", " AND "),
    (r"\bPTE\.?\s*LTD\b", "PTE LTD"), (r"\(\s*M\s*\)", ""), (r"\bMALAYSIA\b$", ""),
]


def normalise_party(raw: str) -> str:
    """Comparable form of a company name: case, punctuation and legal-suffix spelling ignored."""
    s = (raw or "").upper()
    s = re.sub(r"\s+", " ", s)
    for rx, rep in _PARTY_SUBS:
        s = re.sub(rx, rep, s)
    s = re.sub(r"[^A-Z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()
