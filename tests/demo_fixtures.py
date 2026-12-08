"""Write a fabricated demo dataset for a local demo and the tests.

Usage:  .venv/bin/python tests/demo_fixtures.py "$DEMO_DIR"

Creates $DEMO_DIR/exports and $DEMO_DIR/company_files from the made-up test fixtures only
(tests/conftest.py, tests/phase2_fixtures.py, tests/phase4_fixtures.py). No course export,
company file or legacy database is read. The demo customer is P9001 and its shipment IM269001.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]

import conftest as c  # noqa: E402
import pymupdf  # noqa: E402
from phase2_fixtures import (bl_page, do_page, inv_page, k1_page, pl_page, save, write_email,  # noqa: E402
                             write_tracker)
from phase4_fixtures import PERMIT_V3, make_company_files, procedure  # noqa: E402


OPS_EMAIL = (
    "Hi team,\n\nIM269001 (B/L PLCN26000001, LED lamps HS 85395000) is on hold. The SIRIM approval "
    "PRM000001 applied on 01/11/2026 is still pending, so release cannot proceed until it is approved. "
    "Customs query is about the same approval.\n\nOps desk (fabricated demo e-mail)")


# The test SOP has no customer-wording section; the cited draft needs one (triage looks for this title).
DEMO_PERMIT_V3 = PERMIT_V3 + [[
    "5. What to tell the customer",
    "5.1 Tell the customer the shipment is held because the agency approval for the goods is still pending.",
    "5.2 Ask the customer for the application reference and any update they receive from the agency.",
    "5.3 Do not promise a release date until the approval is issued.",
]]


def write_sources(ex: Path) -> None:
    """A clean permit-pending hold for IM269001: the documents agree, and one ops e-mail states the cause.

    The test fixtures in phase2_fixtures.build_sources plant deliberate document mismatches; the demo
    leaves those out so the cited-draft path can be shown."""
    for name, maker in [("BL_PLCN26000001.pdf", bl_page), ("INV_SI-26-9001.pdf", inv_page),
                        ("PL_SI-26-9001.pdf", pl_page), ("K1_IM269001.pdf", k1_page), ("DO_PLCN26000001.pdf", do_page)]:
        d = pymupdf.open()
        maker(d)
        save(d, ex / "documents" / name)
    write_tracker(ex / "Ops_Tracker.xlsx")
    write_email(ex / "emails" / "20261112_0001.eml", "IM269001 hold - SIRIM approval pending", OPS_EMAIL,
                sender="Ops Desk <ops@selatbestari.test>", date="Thu, 12 Nov 2026 10:00:00 +0800")


def main(target: str) -> None:
    root = Path(target).expanduser().resolve()
    ex, co = root / "exports", root / "company_files"
    if ex.exists() or co.exists():
        raise SystemExit(f"{root} already has exports/ or company_files/; use a new, empty folder")
    for d in (ex / "documents", ex / "emails", co):
        d.mkdir(parents=True)
    files = {
        ex / "LEGACY_JOB_LIST.txt": c.JOB_LIST,
        ex / "LEGACY_CONTAINER_LIST.csv": c.CONTAINERS,
        ex / "LEGACY_CHARGES.csv": c.CHARGES,
        ex / "SE16_CUSREF.txt": c.CUSREF,
        ex / "SE16_PRMMST.txt": c.PRMMST,
        ex / "SE16_PTYMST.txt": c.PTYMST,
        ex / "REF_carrier_free_time_and_tariff.csv": c.REF_TARIFF,
        ex / "REF_hs_codes_and_permits.csv": c.REF_HS,
        ex / "REF_terminals.csv": c.REF_TERM,
        co / "telegram_contacts.csv": c.TELEGRAM,
    }
    for p, text in files.items():
        p.write_bytes(text.encode("cp1252"))
    write_sources(ex)                                # consistent PDFs, tracker, operations e-mail
    make_company_files(co)                           # fabricated SOPs and closed cases
    procedure(co / "procedures" / "SOP-IMP-04_v3_permit.pdf", "SOP-IMP-04", 3, "Import permits and agency approvals",
              "01/03/2026", "Current", DEMO_PERMIT_V3)
    print(f"fabricated demo fixtures written: {ex.name}/ and {co.name}/ under the demo folder")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: tests/demo_fixtures.py <empty demo folder>")
    main(sys.argv[1])
