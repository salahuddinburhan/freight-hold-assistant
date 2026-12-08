"""Synthetic Phase 2 sources, built at test time: PDFs (native and scanned), tracker, e-mails.

All names, numbers and contacts are made up. SEED holds deliberately planted personal data
that must never reach model inputs, indexes, logs or reports.
"""
from __future__ import annotations

import io

import openpyxl
import pymupdf

SEED = {
    "name": "Siti Seeded binti Testdata",
    "nric": "001340-99-0002",
    "phone": "+60 12-345 6789",
    "email": "siti.seeded@example.test",
    "pic": "Kelwyn Seedname",
    "contact": "Goh Seeded Ying",
    "driver": "Ismail bin Seedtest",
    "note_name": "Rajseed",
}
# fragments that must not appear anywhere outside the restricted store
SEED_FRAGMENTS = ["Testdata", "001340-99-0002", "345 6789", "siti.seeded", "Seedname", "Goh Seeded", "Seedtest",
                  "Rajseed", "555 1234"]


def _grid(page, title, cells, size=9):
    """cells: list of (x, y, label, value-lines). Labels in small caps above their values."""
    page.insert_text((40, 50), title, fontsize=18)
    for x, y, label, values in cells:
        page.insert_text((x, y), label, fontsize=7)
        for i, v in enumerate(values):
            page.insert_text((x, y + 12 + 11 * i), v, fontsize=size)


def bl_page(doc, bl="PLCN26000001", consignee="Alpha Testing Sdn Bhd", packages="46 CARTONS",
            weight="1,767.8 KGS", containers=("CSQU3054383", "TCLU1234568"), attn=None, date="05/11/2026"):
    p = doc.new_page(width=595, height=842)
    _grid(p, "BILL OF LADING", [
        (40, 90, "B/L NO.", [bl]), (250, 90, "VESSEL / VOYAGE", ["PELICAN BAY V.1"]), (430, 90, "DATE OF ISSUE", [date]),
        (40, 130, "SHIPPER", ["Test Supplier Co., Ltd", "1 Test Road, Yokohama"]),
        (300, 130, "CONSIGNEE", [consignee, "Lot 1, Jalan Ujian, Shah Alam"]),
        (40, 185, "NOTIFY PARTY", [consignee] + ([f"Attn: {attn}", f"Tel {SEED['phone']}"] if attn else [])),
        (300, 185, "PORT OF LOADING", ["Yokohama"]), (430, 185, "PORT OF DISCHARGE", ["Port Klang"]),
        (40, 245, "CONTAINER / SEAL", [f"{c} / S1 / 40'GP" for c in containers]),
        (40, 300, "FREIGHT TERMS", ["COLLECT"]), (250, 300, "PACKAGES", [packages]),
        (430, 300, "GROSS WEIGHT", [weight]),
    ])
    p.insert_text((40, 350), "Description of goods: LED LIGHTING MODULES", fontsize=9)
    p.insert_text((40, 362), "SAID TO CONTAIN. SHIPPER'S LOAD STOW AND COUNT.", fontsize=9)
    return p


def inv_page(doc, inv="SI-26-9001", buyer="Alpha Testing Sdn Bhd", lines=((100, "2.000", "200.00"), (50, "3.000", "150.00"))):
    p = doc.new_page(width=595, height=842)
    _grid(p, "COMMERCIAL INVOICE", [
        (40, 90, "INVOICE NO.", [inv]), (250, 90, "DATE", ["01/11/2026"]), (430, 90, "INCOTERM", ["CIF"]),
        (40, 130, "SELLER", ["Test Supplier Co., Ltd", "1 Test Road, Yokohama"]),
        (300, 130, "BUYER", [buyer, "Lot 1, Jalan Ujian, Shah Alam"]),
    ])
    y = 200
    for lab, x in (("Description", 40), ("Qty", 330), ("Unit USD", 400), ("Amount USD", 480)):
        p.insert_text((x, y), lab, fontsize=8)
    total = 0
    for i, (q, u, a) in enumerate(lines):
        y += 14
        p.insert_text((40, y), f"LED lighting modules - type {chr(65 + i)}", fontsize=9)
        p.insert_text((330, y), f"{q:,}", fontsize=9)
        p.insert_text((400, y), u, fontsize=9)
        p.insert_text((480, y), a, fontsize=9)
        total += float(a.replace(",", ""))
    p.insert_text((40, y + 24), f"TOTAL (CIF): USD {total:,.2f}", fontsize=9)
    return p


def pl_page(doc, inv="SI-26-9001", bl="PLCN26000001", consignee="Alpha Testing Sdn Bhd", cartons=46,
            gross="1,767.8", title="PACKING LIST"):
    p = doc.new_page(width=595, height=842)
    _grid(p, title, [
        (40, 90, "INVOICE REF.", [inv]), (250, 90, "DATE", ["01/11/2026"]), (430, 90, "B/L", [bl]),
        (40, 130, "CONSIGNEE", [consignee]), (300, 130, "CONTAINER(S)", ["CSQU3054383"]),
    ])
    p.insert_text((40, 200), f"TOTAL: {cartons} cartons   Net 1,500.0 kg   Gross {gross} kg   2.07 CBM", fontsize=9)
    return p


def k1_page(doc, form="K1/26/PKL/0000001", importer="Alpha Testing Sdn Bhd", qty="150", bl="PLCN26000001"):
    p = doc.new_page(width=595, height=842)
    _grid(p, "CUSTOMS DECLARATION FORM K1", [
        (40, 90, "DECLARATION NO.", [form]), (250, 90, "STATION", ["Port Klang"]), (430, 90, "SUBMITTED", ["09/11/2026"]),
        (40, 130, "IMPORTER", [importer]), (300, 130, "DECLARANT (LICENSED AGENT)", ["Test Agent Sdn Bhd"]),
        (40, 170, "VESSEL / B/L", [f"PELICAN BAY V.1 / {bl}"]), (300, 170, "CONTAINERS", ["CSQU3054383"]),
        (40, 210, "HS CODE", ["85395000"]), (250, 210, "DESCRIPTION", ["LED lighting modules"]),
        (430, 210, "QUANTITY", [qty]),
    ])
    return p


def do_page(doc, bl="PLCN26000001"):
    p = doc.new_page(width=595, height=842)
    _grid(p, "DELIVERY ORDER", [(40, 90, "D/O NO.", ["DO000001"]), (250, 90, "B/L", [bl]),
                                (40, 130, "DELIVER TO", ["Alpha Testing Sdn Bhd"])])
    p.insert_text((40, 190), f"Driver: {SEED['driver']}   IC: {SEED['nric']}   Vehicle: WXQ 1234", fontsize=9)
    p.insert_text((40, 205), f"Driver signature: {SEED['driver']}", fontsize=9)
    return p


def to_scan(native: pymupdf.Document, rotations: dict[int, int] | None = None, note: str | None = None) -> pymupdf.Document:
    """Image-only copy of a document (as a scanner would make), optionally with pages rotated."""
    out = pymupdf.open()
    for i, p in enumerate(native):
        if note and i == 0:
            p.insert_text((330, 800), note, fontsize=11)
        pix = p.get_pixmap(dpi=150, colorspace=pymupdf.csGRAY)
        rot = (rotations or {}).get(i, 0)
        w, h = (p.rect.height, p.rect.width) if rot in (90, 270) else (p.rect.width, p.rect.height)
        np_ = out.new_page(width=w, height=h)
        np_.insert_image(np_.rect, stream=pix.tobytes("png"), rotate=rot)
    return out


def save(doc: pymupdf.Document, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)


def write_tracker(path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "NOV 26"
    ws.append(["Job", "Customer", "BL", "Container", "ETA", "Status", "Remarks", "PIC"])
    ws.append(["IM269001", "Alpha Testing Sdn Bhd", "PLCN26000001", "CSQU 305438 3, tclu1234568", "10/11/2026",
               "HOLD", f"customer {SEED['name']} called, IC {SEED['nric']} - pls chase", SEED["pic"]])
    ws.append(["IM269005", "Nobody Known Sdn Bhd", "XXXX26000005", "BADX1234567", "15.11.26", "open", "", "Meerasee"])
    ws2 = wb.create_sheet("EXPORT 26")
    ws2.append(["OPS TRACKER - EXPORT"])
    ws2.append([])
    ws2.append(["JOB NO.", "SHIPPER", "B/L NO", "CNTR NO", "ETD", "REMARK", "HANDLER", "Cust contact"])
    ws2.append(["ex-269002", "Zara Binti Test Enterprise", "ORCH26000002", "GESU 765432 7", "12-Nov",
                "lesen eksport tunggu, belum lulus kastam", "Faisseed", f"{SEED['contact']} {SEED['phone']}"])
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def write_email(path, subject, body, sender=None, date="Tue, 10 Nov 2026 09:15:00 +0800"):
    sender = sender or f"{SEED['name']} <{SEED['email']}>"
    raw = (f"From: {sender}\nTo: {SEED['pic']} <ops@selatbestari.example>\nDate: {date}\nSubject: {subject}\n"
           f"Message-ID: <{path.stem}@mail.example>\nMIME-Version: 1.0\nContent-Type: text/plain; charset=utf-8\n\n{body}\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw)


def build_sources(settings):
    """All Phase 2 sources for the conftest shipments (IM269001 is the fully documented one)."""
    ex = settings.exports_dir
    docs = ex / "documents"
    # native single documents
    for name, maker in [("BL_PLCN26000001.pdf", lambda d: bl_page(d, attn=SEED["contact"])),
                        ("INV_SI-26-9001.pdf", lambda d: inv_page(d)),
                        ("PL_SI-26-9001.pdf", lambda d: pl_page(d, gross="1,600.0")),       # true weight mismatch
                        ("K1_IM269001.pdf", lambda d: k1_page(d, importer="ALPHA TESTING SDN. BHD."))]:  # cosmetic
        d = pymupdf.open()
        maker(d)
        save(d, docs / name)
    # a scanned bundle: B/L + invoice + D/O, the D/O page upside down, a handwritten-style note on page 1
    b = pymupdf.open()
    bl_page(b, consignee="Alpha Testing Industries Sdn Bhd")  # true consignee mismatch
    inv_page(b)
    do_page(b)
    save(to_scan(b, {2: 180}, note=f"pls call {SEED['note_name']} 012-555 1234"), docs / "scan_20261110_0900_001.pdf")
    write_tracker(ex / "Ops_Tracker.xlsx")
    write_email(ex / "emails" / "20261110_0001.eml", "Shipment advice - IM269001",
                f"Dear {SEED['pic']},\n\nContainers CSQU 305438 3 and TCLU1234568 arrived. Please call me at "
                f"{SEED['phone']}, my IC is {SEED['nric']}.\n\nBest regards,\n{SEED['name']}\nAlpha Testing Sdn Bhd")
    # container on three jobs and no other reference: must be queued for review, not guessed
    write_email(ex / "emails" / "20261111_0002.eml", "Box status", "Any update on CSQU3054383?",
                sender="Ops Desk <desk@alpha.example>", date="Sun, 01 Mar 2026 10:00:00 +0800")
    write_email(ex / "emails" / "20261111_0003.eml", "System maintenance", "SMK down on Sunday.",
                sender="Customs Helpdesk <help@customs.example>")


def png_bytes(page: pymupdf.Page) -> bytes:
    return io.BytesIO(page.get_pixmap(dpi=72).tobytes("png")).getvalue()
