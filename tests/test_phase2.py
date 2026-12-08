"""Phase 2: evidence extraction, linking, document comparison and the privacy gateway."""
from __future__ import annotations

import logging
import os
import shutil
import stat

import pymupdf
import pytest

from app.ai_context import shipment_context
from app.compare import compare_values
from app.db import connect_app, connect_restricted
from app.ingest.documents import load_pages, normalise_party, parse_weight, split_bundle
from app.ingest.evidence import run_evidence_import
from app.ingest.importer import run_import
from app.ingest.tracker import read_tracker, remark_language, remark_tags
from app.privacy import PrivacyGateway, PrivacyViolation
from app.search import evidence_for_job, trace_evidence
import phase2_fixtures as fx

needs_ocr = pytest.mark.skipif(not shutil.which("tesseract"), reason="local tesseract not installed")


# --- native text ------------------------------------------------------------------------------

def test_native_bl_fields_and_page_reference(tmp_path):
    d = pymupdf.open()
    fx.bl_page(d)
    fx.save(d, tmp_path / "BL.pdf")
    [doc] = split_bundle("BL.pdf", load_pages(tmp_path / "BL.pdf"))
    assert (doc.doc_type, doc.doc_no, doc.extraction, doc.page_range) == ("BL", "PLCN26000001", "native", "pages=1")
    f = doc.fields
    assert f["consignee"].norm == "ALPHA TESTING SDN BHD" and f["consignee"].page == 1
    assert f["gross_weight_kg"].norm == "1767.8"
    assert (f["packages"].norm, f["packages"].unit) == ("46", "CARTON")
    assert doc.ids["container"] == {"CSQU3054383", "TCLU1234568"}


def test_native_bundle_split_keeps_original_pages(tmp_path):
    d = pymupdf.open()
    fx.bl_page(d)
    fx.inv_page(d)
    fx.pl_page(d)
    fx.pl_page(d, title="PACKING LIST")  # second page of the same packing list (same invoice ref)
    fx.k1_page(d)
    fx.save(d, tmp_path / "bundle.pdf")
    docs = split_bundle("bundle.pdf", load_pages(tmp_path / "bundle.pdf"))
    assert [(x.doc_type, x.page_range) for x in docs] == [
        ("BL", "pages=1"), ("INV", "pages=2"), ("PL", "pages=3-4"), ("K1", "pages=5")]
    assert docs[1].fields["goods_qty"].norm == "150" and docs[1].fields["goods_qty"].certain
    assert docs[3].fields["goods_qty"].page == 5


# --- scans: local OCR, rotation, bundles ------------------------------------------------------------

@needs_ocr
@pytest.mark.parametrize("angle", [90, 180, 270])
def test_rotated_scan_is_read_upright(tmp_path, angle):
    d = pymupdf.open()
    fx.bl_page(d)
    fx.save(fx.to_scan(d, {0: angle}), tmp_path / "scan.pdf")
    pages = load_pages(tmp_path / "scan.pdf")
    assert pages[0].extraction == "ocr" and pages[0].rotation != 0
    [doc] = split_bundle("scan.pdf", pages)
    assert doc.doc_type == "BL" and doc.doc_no == "PLCN26000001"
    assert doc.fields["gross_weight_kg"].norm == "1767.8"


@needs_ocr
def test_scanned_bundle_types_pages_and_rotation(tmp_path):
    d = pymupdf.open()
    fx.bl_page(d)
    fx.inv_page(d)
    fx.pl_page(d)
    fx.save(fx.to_scan(d, {2: 180}), tmp_path / "scan_bundle.pdf")
    rcon = connect_restricted(type("S", (), {"restricted_db_path": tmp_path / "r" / "pii.db"})())
    pages = load_pages(tmp_path / "scan_bundle.pdf", rcon)
    docs = split_bundle("scan_bundle.pdf", pages)
    assert [(x.doc_type, x.page_range) for x in docs] == [("BL", "pages=1"), ("INV", "pages=2"), ("PL", "pages=3")]
    assert [p.rotation for p in pages] == [0, 0, 180]
    assert docs[2].fields["packages"].norm == "46"
    # second read comes from the restricted OCR cache, same result
    assert [p.text for p in load_pages(tmp_path / "scan_bundle.pdf", rcon)] == [p.text for p in pages]


@needs_ocr
def test_unreadable_scan_is_marked_for_manual_verification(tmp_path):
    d = pymupdf.open()
    p = d.new_page()
    for i in range(60):  # noise, no document text
        p.draw_line((10 + i * 9, 10), (600 - i * 7, 830), width=3)
    fx.save(fx.to_scan(d), tmp_path / "noise.pdf")
    [doc] = split_bundle("noise.pdf", load_pages(tmp_path / "noise.pdf"))
    assert doc.needs_review and doc.review_reasons


# --- comparison: true mismatches vs harmless differences ----------------------------------------------

def _f(raw, norm, unit=None, certain=1, extraction="native"):
    return {"raw_value": raw, "norm_value": norm, "unit": unit, "certain": certain, "extraction": extraction}


def _w(raw):
    v, tol, _ = parse_weight(raw)
    return _f(raw, str(v), str(tol))


def test_harmless_formatting_differences_are_not_mismatches():
    a, b = "ALPHA TESTING SDN. BHD.", "Alpha Testing Sdn Bhd"
    assert compare_values("consignee", _f(a, normalise_party(a)), _f(b, normalise_party(b)))[0] == "cosmetic"
    assert normalise_party("Alpha Testing S/B") == normalise_party("Alpha Testing (M) Sdn Bhd")
    assert compare_values("gross_weight_kg", _w("1,767.8 KGS"), _w("1767.80 kg"))[0] == "cosmetic"
    assert compare_values("gross_weight_kg", _w("1,767.8 KGS"), _w("1.7678 MT"))[0] == "cosmetic"
    assert compare_values("gross_weight_kg", _w("1.767,8 KGS"), _w("1,767.8 KGS"))[0] == "cosmetic"
    assert compare_values("packages", _f("46 CTNS", "46", "CARTON"), _f("46 CARTONS", "46", "CARTON"))[0] == "cosmetic"
    assert compare_values("goods_qty", _f("1,656", "1656"), _f("1656", "1656"))[0] == "cosmetic"
    # SOP-IMP-07 v3 2.2: a weight difference within 1 percent is not a mismatch
    assert compare_values("gross_weight_kg", _w("1,000.0 KGS"), _w("995.0 kg"))[0] == "within_tolerance"


def test_true_mismatches_and_uncertain_values():
    a, b = "Alpha Testing Industries Sdn Bhd", "Alpha Testing Sdn Bhd"
    assert compare_values("consignee", _f(a, normalise_party(a)), _f(b, normalise_party(b)))[0] == "mismatch"
    assert compare_values("gross_weight_kg", _w("1,767.8 KGS"), _w("1,600.0 kg"))[0] == "mismatch"
    assert compare_values("packages", _f("46", "46", "CARTON"), _f("64", "64", "CARTON"))[0] == "mismatch"
    assert compare_values("goods_qty", _f("150", "150"), _f("1,500", "1500"))[0] == "mismatch"
    # unreadable or differently counted values are flagged, not called mismatches
    assert compare_values("gross_weight_kg", _w("1,767.8 KGS"), {**_w("1,600.0 kg"), "certain": 0})[0] == "uncertain"
    assert compare_values("packages", _f("46", "46", "CARTON"), _f("2", "2", "PALLET"))[0] == "not_comparable"
    ocr_cut = _f("Alpha Testing", "ALPHA TESTING", extraction="ocr")
    assert compare_values("consignee", ocr_cut, _f(b, normalise_party(b)))[0] == "uncertain"


# --- tracker ----------------------------------------------------------------------------------------

def test_tracker_layouts_and_mixed_language_remarks(tmp_path):
    fx.write_tracker(tmp_path / "t.xlsx")
    rows, problems = read_tracker(tmp_path / "t.xlsx", 2026)
    by_job = {r.job: r for r in rows}
    r = by_job["EX269002"]  # header on row 3, different column names, lower-case job, no-year date
    assert (r.sheet, r.row, r.bl, r.containers, r.date) == ("EXPORT 26", 4, "ORCH26000002", ["GESU7654327"], "2026-11-12")
    assert {"waiting", "permit", "export licence", "customs"} <= set(remark_tags(r.remarks))
    assert remark_language(r.remarks) == "ms"
    assert by_job["IM269001"].containers == ["CSQU3054383", "TCLU1234568"]
    assert by_job["IM269005"].bad_containers == ["BADX1234567"]


# --- end to end: linking, source references, review queue, privacy ----------------------------------------

@pytest.fixture
def phase2(settings, caplog):
    fx.build_sources(settings)
    run_import(settings)
    caplog.set_level(logging.INFO, logger="app")
    summary = run_evidence_import(settings)
    logging.getLogger("app").info("debug: contact %s IC %s tel %s", fx.SEED["name"], fx.SEED["nric"], fx.SEED["phone"])
    return settings, summary, caplog


@needs_ocr
def test_linked_shipment_shows_remark_email_and_pdf_with_sources(phase2):
    settings, summary, _ = phase2
    con = connect_app(settings)
    ev = evidence_for_job(con, "IM269001")
    linked = [e for e in ev["evidence"] if e["status"] == "linked"]
    kinds = {e["source_type"] for e in linked}
    assert kinds == {"tracker_row", "email", "document"}
    row = next(e for e in linked if e["source_type"] == "tracker_row")
    assert (row["src_file"], row["src_loc"]) == ("exports/Ops_Tracker.xlsx", "sheet=NOV 26;row=2")
    assert "pls chase" in row["text_masked"] and "chase" in row["tags"]
    mail = next(e for e in linked if e["source_type"] == "email")
    assert mail["src_file"] == "exports/emails/20261110_0001.eml"
    docs = {(e["src_file"], e["src_loc"], e["doc_type"]) for e in linked if e["source_type"] == "document"}
    assert ("exports/documents/BL_PLCN26000001.pdf", "pages=1", "BL") in docs
    assert ("exports/documents/INV_SI-26-9001.pdf", "pages=1", "INV") in docs  # via its invoice no. on the PL
    assert ("exports/documents/scan_20261110_0900_001.pdf", "pages=3", "DO") in docs  # rotated bundle page
    # the source can be traced to the page and how it was read
    do = next(e for e in linked if e["src_loc"] == "pages=3" and "scan_" in e["src_file"])
    t = trace_evidence(con, None, do["evidence_id"])
    assert t["pages"] == [{"page": 3, "extraction": "ocr", "rotation": 180, "confidence": t["pages"][0]["confidence"]}]


@needs_ocr
def test_document_comparison_cites_both_pages(phase2):
    settings, *_ = phase2
    con = connect_app(settings)
    cmp_ = evidence_for_job(con, "IM269001")["comparisons"]
    weight = [c for c in cmp_ if c["field"] == "gross_weight_kg" and c["result"] == "mismatch"]
    assert weight and "BL_PLCN26000001.pdf p.1" in weight[0]["detail"] and "PL_SI-26-9001.pdf p.1" in weight[0]["detail"]
    cons = [c for c in cmp_ if c["field"] == "consignee" and c["result"] == "mismatch"]
    assert any("scan_20261110_0900_001.pdf p.1" in c["detail"] and "Industries" in c["detail"] for c in cons)
    assert any(c["field"] == "consignee" and c["result"] == "cosmetic" and "K1_IM269001.pdf" in c["detail"] for c in cmp_)
    assert not any(c["field"] == "goods_qty" and c["result"] == "mismatch" for c in cmp_)
    review = con.execute("SELECT detail FROM review_item WHERE kind='doc_mismatch' AND ref='IM269001'").fetchall()
    assert len(review) >= 2


@needs_ocr
def test_uncertain_links_are_queued_for_review(phase2):
    settings, *_ = phase2
    con = connect_app(settings)
    items = con.execute("SELECT src_file, detail FROM review_item WHERE kind='evidence_link'").fetchall()
    assert any(r["src_file"] == "exports/emails/20261111_0002.eml" and "CSQU3054383" in r["detail"] for r in items)
    ev = con.execute("SELECT evidence_id FROM evidence WHERE src_file='exports/emails/20261111_0002.eml'").fetchone()
    assert not con.execute("SELECT 1 FROM evidence_link WHERE evidence_id=? AND status='linked'", (ev[0],)).fetchone()
    # tracker row with an unknown job is linked by nothing and reported
    assert con.execute("SELECT 1 FROM review_item WHERE kind='evidence_extract' AND detail LIKE '%check digit%'").fetchone()


@needs_ocr
def test_reimport_is_stable(phase2):
    settings, summary, _ = phase2
    con = connect_app(settings)
    before = [con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("evidence", "evidence_link", "doc_field", "doc_comparison", "review_item")]
    ids = con.execute("SELECT evidence_id, src_file, src_loc FROM evidence ORDER BY 1").fetchall()
    run_evidence_import(settings)
    after = [con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
             for t in ("evidence", "evidence_link", "doc_field", "doc_comparison", "review_item")]
    assert before == after
    assert ids == con.execute("SELECT evidence_id, src_file, src_loc FROM evidence ORDER BY 1").fetchall()


# --- privacy ------------------------------------------------------------------------------------------

def _leaks(text: str) -> list[str]:
    low = (text or "").lower()
    return [s for s in fx.SEED_FRAGMENTS + list(fx.SEED.values()) if s.lower() in low]


@needs_ocr
def test_seeded_personal_data_stays_out_of_index_logs_and_reports(phase2):
    settings, _, caplog = phase2
    con = connect_app(settings)
    dump = "\n".join(con.iterdump())  # every table, including the evidence_fts search index
    assert _leaks(dump) == []
    assert "[PERSON:" in dump and "[ID]" in dump and "[PHONE]" in dump
    records = caplog.get_records("setup")  # the import and the deliberate log line ran in the fixture
    assert records and _leaks("\n".join(r.getMessage() for r in records)) == []
    assert any("[PERSON:" in r.getMessage() and "[ID]" in r.getMessage() for r in records)
    # the originals stay available to staff, only in the restricted store
    rdump = "\n".join(connect_restricted(settings).iterdump())
    assert fx.SEED["nric"] in rdump and fx.SEED["pic"] in rdump
    mode = stat.S_IMODE(os.stat(settings.restricted_db_path).st_mode)
    assert mode == 0o600


@needs_ocr
def test_seeded_personal_data_stays_out_of_model_inputs(phase2):
    settings, *_ = phase2
    con, rcon = connect_app(settings), connect_restricted(settings)
    gw = PrivacyGateway.from_settings(settings, rcon)
    prompt = shipment_context(con, gw, "IM269001", "Why is this shipment on hold?")
    assert "IM269001" in prompt and "BL_PLCN26000001.pdf" in prompt
    assert _leaks(prompt) == []
    # raw sources pushed through the gate directly are masked too
    raw = "\n".join(r[0] for r in rcon.execute("SELECT text FROM raw_text"))
    assert _leaks(raw) != []  # the seeds really are in the sources
    assert _leaks(gw.for_model(raw)) == []
    # images never pass, and the gate fails closed if masking misses something
    with pytest.raises(PrivacyViolation):
        gw.image(b"\x89PNG")
    gw.mask_text = lambda t: t
    with pytest.raises(PrivacyViolation):
        gw.for_model(f"call {fx.SEED['phone']}")


def test_gateway_masks_patterns_and_keeps_business_identifiers():
    gw = PrivacyGateway(["Kelwyn Seedname"])
    text = (f"Dear Kelwyn,\nB/L PLCN26000001 cntr CSQU 305438 3 K1/26/PKL/0000001 HS 03061700 gross 1,767.8 KGS "
            f"ETA 05-06-2026.\nDriver: {fx.SEED['driver']}  IC: {fx.SEED['nric']}  Vehicle: WXQ 1234\n"
            f"Attn: {fx.SEED['contact'].upper()}  Tel {fx.SEED['phone']}  {fx.SEED['email']}\n"
            f"pls call {fx.SEED['note_name']} 012-55\nBank A/C: 5140 1234 5678\n"
            "Best regards,\nKelwyn Seedname\nOperations Executive")
    out = gw.mask_text(text)
    assert _leaks(out) == [] and "Kelwyn" not in out and "5140" not in out and "WXQ" not in out
    for keep in ("PLCN26000001", "CSQU 305438 3", "K1/26/PKL/0000001", "03061700", "1,767.8 KGS", "05-06-2026",
                 "Operations Executive"):
        assert keep in out
    assert gw.mask_text("Dear Kelwyn Seedname") == gw.mask_text("Dear KELWYN SEEDNAME")  # stable pseudonym
