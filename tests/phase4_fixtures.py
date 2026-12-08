"""Fabricated procedure and closed-case PDFs for Phase 4 tests. Every name, phone and job is made up."""
from __future__ import annotations

from pathlib import Path

import pymupdf

FOOT = ["Selat Bestari Logistics | {code} | {status}", "Fictional document for a training exercise.", "Page {n} of {m}"]


def _pdf(path: Path, pages: list[list[str]], footer: dict):
    doc = pymupdf.open()
    for n, lines in enumerate(pages, 1):
        pg = doc.new_page()
        y = 60
        for ln in lines:
            pg.insert_text((50, y), ln, fontsize=10)
            y += 16
        for f in FOOT:
            pg.insert_text((50, y + 20), f.format(n=n, m=len(pages), **footer), fontsize=8)
            y += 12
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)


def procedure(path: Path, code: str, ver: int, title: str, eff: str, status: str, pages: list[list[str]]):
    head = [title, f"Document {code}, version {ver}. Effective {eff}. Status: {status}. Owner: Test Supervisor."]
    _pdf(path, [head + pages[0]] + pages[1:], {"code": f"{code} version {ver}", "status": status.upper()})


def case(path: Path, cid: str, job: str, direction: str, customer: str, handler: str, sections: list[list[str]]):
    doc = pymupdf.open()
    pg = doc.new_page()
    pg.insert_text((50, 50), f"Closed case {cid}", fontsize=12)
    xs = [50, 130, 210, 300, 420, 500]
    for x, lab in zip(xs, ["Job", "Direction", "Carrier", "Customer", "Closed", "Handler"]):
        pg.insert_text((x, 80), lab, fontsize=9)
    for x, val in zip(xs, [job, direction, "Pelican", customer, "02/02/2026", handler]):
        for i, part in enumerate(val.split(" ", 1) if len(val) > 12 else [val]):
            pg.insert_text((x, 96 + 12 * i), part, fontsize=8)
    y = 140
    for lines in sections:
        for ln in lines:
            pg.insert_text((50, y), ln, fontsize=10)
            y += 16
    pg.insert_text((50, y + 20), f"Selat Bestari Logistics | Closed case {cid} | Internal", fontsize=8)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)


PERMIT_V3 = [
    ["1. Purpose and scope", "1.1 This procedure applies to: import permits and agency approvals.",
     "2. How to recognise it", "2.1 The goods are controlled and no approved permit is on file."],
    ["3. Actions: pending permit", "3.1 Check the HS code in the permit reference before the vessel arrives.",
     "3.2 Tell the customer in writing on the same day that release cannot proceed without the approval.",
     "3.3 Ask the customer for the application reference and check its status every working day."],
    ["4. Escalation", "4.1 Escalate to the supervisor on day 3 of waiting."],
]
PERMIT_V2 = [
    ["1. Purpose and scope", "1.1 This procedure applies to: import permits and agency approvals."],
    ["3. Actions: pending permit", "3.1 Check the permit after the vessel arrives.",
     "3.2 Wait for the customer to send the approved permit before telling anyone."],
    ["4. Escalation", "4.1 Escalate to the supervisor on day 7 of waiting."],
]
CUTOFF_V3 = [
    ["1. Purpose and scope", "1.1 This procedure applies to: missed vessel cut-off and late documents."],
    ["3. Actions: late documents", "3.1 Remind the exporter of the cut-off 3 working days before it.",
     "3.2 If the cut-off is missed, ask the carrier for the next vessel and the new cut-off the same day."],
    ["6. Charges and responsibility", "6.1 Storage and rebooking fees from late documents are for the exporter."],
]
CASE_SECTIONS = [
    ["1. Customer question", "Kenapa IM269901 belum release? permit belum ada."],
    ["2. What happened", "Goods are controlled and the customer applied only after arrival.",
     "Called Encik Testname Farouk at 012-555 0199 about the permit."],
    ["3. Cause found", "An import permit or agency approval was not yet issued."],
    ["4. Action taken", "Followed up application reference daily until approval."],
    ["5. Outcome", "Outcome not recorded."],
    ["6. Reply sent and lesson", "Cleared once the permit was approved, 5 day(s) later."],
]
CASE2_SECTIONS = [
    ["1. Customer question", "Why did EX269902 miss the vessel?"],
    ["2. What happened", "Invoice and packing list sent after cut-off."],
    ["3. Cause found", "Shipping documents reached us after the vessel cut-off."],
    ["4. Action taken", "Rebooked next vessel and told exporter the storage cost."],
    ["5. Outcome", "Resolved after 5 day(s). Exporter paid."],
    ["6. Reply sent and lesson", "Told exporter documents were after cut-off."],
]
REGISTER = (
    "doc_code,version,title,effective_date,status,file\n"
    "SOP-IMP-04,3,Import permits and agency approvals,01/03/2026,Current,SOP-IMP-04_v3_permit.pdf\n"
    "SOP-IMP-04,2,Import permits and agency approvals,01/06/2024,Superseded,SOP-IMP-04_v2_permit.pdf\n"
    "SOP-EXP-01,3,Missed vessel cut-off and late documents,01/03/2026,Current,SOP-EXP-01_v3_cutoff.pdf\n"
)
CASE_INDEX = ("case_id,closed_date,direction,carrier,job_no,file\n"
              "CC-2026-901,2026-02-02,IMPORT,PLCN,IM269901,CC-2026-901.pdf\n"
              "CC-2026-902,2026-02-03,EXPORT,PLCN,EX269902,CC-2026-902.pdf\n")
HANDLER = "Nurul Testa binti Rahim"
CUSTOMER = "Tan Ah Testing Enterprise"


def make_company_files(co: Path, register: str = REGISTER):
    p = co / "procedures"
    procedure(p / "SOP-IMP-04_v3_permit.pdf", "SOP-IMP-04", 3, "Import permits and agency approvals", "01/03/2026",
              "Current", PERMIT_V3)
    procedure(p / "SOP-IMP-04_v2_permit.pdf", "SOP-IMP-04", 2, "Import permits and agency approvals", "01/06/2024",
              "Superseded", PERMIT_V2)
    procedure(p / "SOP-EXP-01_v3_cutoff.pdf", "SOP-EXP-01", 3, "Missed vessel cut-off and late documents", "01/03/2026",
              "Current", CUTOFF_V3)
    (p / "PROCEDURE_REGISTER.csv").write_text(register)
    c = co / "closed_cases"
    case(c / "CC-2026-901.pdf", "CC-2026-901", "IM269901", "IMPORT", CUSTOMER, HANDLER, CASE_SECTIONS)
    case(c / "CC-2026-902.pdf", "CC-2026-902", "EX269902", "EXPORT", "Gamma Test Sdn Bhd", "Kelwyn Testlim", CASE2_SECTIONS)
    (c / "CASE_INDEX.csv").write_text(CASE_INDEX)
