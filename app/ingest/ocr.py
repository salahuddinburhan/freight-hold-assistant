"""Local OCR for scanned PDF pages (Tesseract, run on this machine only).

Page images are rendered to a private temporary folder, read by the local
`tesseract` binary and deleted straight away. No image ever leaves this process.

Rotation: Tesseract's orientation detector is unreliable on these noisy scans,
so the page is read upright first and, if the result looks poor, at 180/90/270
degrees as well. The orientation with the best score (word confidence plus
recognised document vocabulary) wins and is recorded with the page.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field

import pymupdf

DPI = 300
LOW_CONFIDENCE = 60.0  # mean word confidence below this -> manual verification

# words that appear on the documents we expect; used to judge an orientation
_VOCAB = {
    "BILL", "LADING", "INVOICE", "PACKING", "LIST", "CONSIGNEE", "SHIPPER", "CONTAINER", "CONTAINERS",
    "DESCRIPTION", "TOTAL", "GROSS", "WEIGHT", "PACKAGES", "VESSEL", "PORT", "DATE", "CUSTOMS",
    "DECLARATION", "FORM", "IMPORTER", "EXPORTER", "QUANTITY", "STATUS", "PERMIT", "DELIVERY", "ORDER",
    "SELLER", "BUYER", "CARTONS", "KGS", "KG", "SEAL", "NOTIFY", "PARTY", "APPLICANT", "GOODS", "NO",
    "HS", "CODE", "VALUE", "SDN", "BHD", "CONTACT", "AMOUNT", "QTY", "NET",
}


class OcrUnavailable(RuntimeError):
    pass


# a word: x0, y0, x1, y1 (PDF points in the upright page), text, confidence, line key
Word = tuple


@dataclass
class OcrResult:
    words: list[Word] = field(default_factory=list)
    confidence: float = 0.0  # mean word confidence 0-100
    rotation: int = 0  # degrees the page image was turned to read it


def tesseract_path() -> str:
    path = shutil.which("tesseract")
    if not path:
        raise OcrUnavailable("tesseract is not installed (macOS: brew install tesseract)")
    return path


def _run(png: str, scale: float) -> tuple[list[Word], float, int]:
    out = subprocess.run(
        [tesseract_path(), png, "-", "--psm", "6", "tsv"], capture_output=True, text=True, check=True
    ).stdout
    words: list[Word] = []
    for row in out.splitlines()[1:]:
        c = row.split("\t")
        if len(c) < 12 or not c[11].strip() or float(c[10]) < 0:
            continue
        x, y, w, h = (int(v) / scale for v in c[6:10])
        words.append((x, y, x + w, y + h, c[11], float(c[10]), f"{c[2]}.{c[3]}.{c[4]}"))
    mean = sum(w[5] for w in words) / len(words) if words else 0.0
    hits = sum(1 for w in words for t in re.findall(r"[A-Za-z]+", w[4]) if t.upper() in _VOCAB)
    return words, mean, hits


def ocr_page(page: pymupdf.Page) -> OcrResult:
    tmp = tempfile.mkdtemp(prefix="ocr_")
    os.chmod(tmp, 0o700)
    scale = DPI / 72
    try:
        best: tuple[float, OcrResult] | None = None
        for angle in (0, 180, 90, 270):
            png = os.path.join(tmp, f"r{angle}.png")
            page.get_pixmap(matrix=pymupdf.Matrix(scale, scale).prerotate(angle), colorspace=pymupdf.csGRAY).save(png)
            words, conf, hits = _run(png, scale)
            os.remove(png)
            score = conf + 4 * min(hits, 10)
            if best is None or score > best[0]:
                best = (score, OcrResult(words, round(conf, 1), angle))
            if angle == 0 and conf >= 75 and hits >= 4:
                break  # clearly upright: skip the other orientations
        return best[1]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
