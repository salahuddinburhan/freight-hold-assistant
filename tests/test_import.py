from pathlib import Path

from app.db import connect_app, connect_restricted
from app.ingest.importer import run_import
from app.search import lookup, shipment, trace


def _review(con):
    return [dict(r) for r in con.execute("SELECT * FROM review_item")]


def test_import_counts_and_cp1252(settings):
    run_import(settings)
    con = connect_app(settings)
    assert con.execute("SELECT COUNT(*) FROM job").fetchone()[0] == 4  # one malformed of five
    assert con.execute("SELECT customer_name FROM job WHERE job_no='IM269003'").fetchone()[0].startswith("Café")
    # page headers, blank lines, subtotals and totals are not imported as data
    assert con.execute("SELECT COUNT(*) FROM job WHERE job_no NOT LIKE 'IM%' AND job_no NOT LIKE 'EX%'").fetchone()[0] == 0


def test_amounts_trailing_minus_and_exchange_rate(settings):
    run_import(settings)
    con = connect_app(settings)
    rows = {r["line_no"]: r for r in con.execute("SELECT * FROM charge WHERE job_no='IM269001'")}
    assert rows[1]["amount"] == "1720.00"
    assert rows[2]["amount_myr"] == "450.00"
    assert rows[3]["amount"] == "-220.00"
    # report total 1.950,00 == 1720 + 450 - 220, so no total mismatch is reported
    assert not [r for r in _review(con) if r["ref"] == "IM269001" and "report total" in r["detail"]]


def test_each_identifier_finds_import_and_export(settings):
    run_import(settings)
    con = connect_app(settings)
    today = settings.scenario_date
    for term in ["IM269001", "im 269001", "PLCN26000001", "K1/26/PKL/0000001", "PRM000001", "TCLU1234568"]:
        assert lookup(con, term, today).chosen == "IM269001", term
    for term in ["EX269002", "ORCH26000002", "K1/26/PKL/0000002", "gesu 765432 7"]:
        assert lookup(con, term, today).chosen == "EX269002", term


def test_container_on_several_jobs_chosen_by_date(settings):
    run_import(settings)
    con = connect_app(settings)
    res = lookup(con, "CSQU3054383", settings.scenario_date)
    assert set(res.jobs) == {"IM269001", "EX269002", "IM269003"}
    # IM269003 cycle is closed (empty returned in June); two others are active on 20 Nov -> staff review
    assert res.chosen is None and "several jobs" in res.note
    assert any(r["kind"] == "ambiguous_match" and r["ref"] == "CSQU3054383" for r in _review(con))


def test_reimport_is_idempotent(settings):
    run_import(settings)
    con = connect_app(settings)
    before = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ["job", "container_move", "charge", "customs_decl", "permit", "party", "review_item"]}
    ids_before = con.execute("SELECT move_id, job_no, cntr_no FROM container_move ORDER BY move_id").fetchall()
    con.close()
    run_import(settings)
    con = connect_app(settings)
    after = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}
    assert before == after
    assert ids_before == con.execute("SELECT move_id, job_no, cntr_no FROM container_move ORDER BY move_id").fetchall()
    assert con.execute("SELECT COUNT(*) FROM import_run").fetchone()[0] == 2


def test_review_report_covers_malformed_and_unresolved(settings):
    run_import(settings)
    con = connect_app(settings)
    items = _review(con)
    kinds = {(r["kind"], r["ref"]) for r in items}
    assert any(k == "malformed_row" and r["src_line"] == 13 for r in items for k in [r["kind"]])  # broken job row
    assert ("malformed_row", "IM269001") in kinds  # bad container number, bad date, bad amount
    assert ("unresolved_link", "TGHU1234567") in kinds  # movement for a job not in the job list
    assert ("unresolved_link", "IM269888") in kinds  # charge for a job not in the job list
    assert ("unresolved_link", "IM269005") in kinds  # unknown customer and unknown carrier prefix
    assert ("ambiguous_match", "IM269003") in kinds  # customer name matches two parties
    assert ("check_failed", "K1/26/PKL/0000002") in kinds  # K1 on an export job
    assert ("unresolved_link", "P9999") in kinds  # Telegram chat for unknown party


def test_review_items_hold_no_personal_data(settings):
    run_import(settings)
    con = connect_app(settings)
    text = " ".join(f"{r['detail']} {r['ref']}" for r in _review(con))
    for secret in ["Zara", "000000-00-0000", "+60", "example.test", "Jalan", "Test Person"]:
        assert secret not in text


def test_personal_fields_only_in_restricted_store(settings):
    run_import(settings)
    app_dump = "\n".join(connect_app(settings).iterdump())
    for secret in ["000000-00-0000", "a@example.test", "+60 00-000 0001", "Jalan Ujian", "Test Person A"]:
        assert secret not in app_dump
    r = connect_restricted(settings).execute("SELECT nric FROM party_contact WHERE party_id='P9002'").fetchone()
    assert r["nric"] == "000000-00-0000"
    assert (settings.restricted_db_path.stat().st_mode & 0o077) == 0


def test_personal_customer_name_masked_by_default(settings):
    run_import(settings)
    con = connect_app(settings)
    assert "Zara" not in shipment(con, "EX269002")["job"]["customer_name"]
    assert shipment(con, "EX269002", reveal=True)["job"]["customer_name"].startswith("Zara")
    assert shipment(con, "IM269001")["job"]["customer_name"] == "Alpha Testing Sdn Bhd"


def test_trace_returns_original_line_and_masks_restricted(settings):
    run_import(settings)
    con = connect_app(settings)
    row = con.execute("SELECT src_file, src_line FROM charge WHERE job_no='IM269001' AND line_no=3").fetchone()
    root = settings.exports_dir.parent
    assert trace(root, row["src_file"], row["src_line"]) == "IM269001;3;CRD;CREDIT NOTE;MYR;220,00-;1;INV3;12.11.2026"
    masked = trace(root, "exports/SE16_PTYMST.txt", 6)
    assert "Zara" not in masked and "x" in masked


def test_trace_rejects_path_escape(settings):
    import pytest

    with pytest.raises(ValueError):
        trace(settings.exports_dir.parent, "../../etc/passwd", 1)
