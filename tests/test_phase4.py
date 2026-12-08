"""Phase 4: catalog eligibility, masked index, retrieval, citation validation, signed links.
All documents are fabricated in tests/phase4_fixtures.py."""
from __future__ import annotations

import dataclasses
import time
from datetime import date

import pytest

from app.db import connect_app, connect_restricted
from app.kb.access import DocServer, check_access, make_link
from app.kb.catalog import build_catalog
from app.kb.index import build_index
from app.kb.retrieve import NO_MATCH, Retriever, answer, resolve_reference, validate_answer
from app.privacy import PrivacyGateway
from tests.phase4_fixtures import CUSTOMER, HANDLER, REGISTER, make_company_files


@pytest.fixture
def kb(settings):
    make_company_files(settings.company_dir)
    res = build_index(settings)
    con = connect_app(settings)
    retr = Retriever(con, PrivacyGateway.from_settings(settings, connect_restricted(settings)))
    return settings, con, retr, res


# --- catalog ----------------------------------------------------------------------

def test_catalog_selects_version_in_force(settings):
    make_company_files(settings.company_dir)
    cat = build_catalog(settings.company_dir, date(2026, 11, 20))
    elig = {d.doc_id for d in cat.docs if d.eligible}
    assert elig == {"SOP-IMP-04_v3", "SOP-EXP-01_v3"}
    assert cat.flags == []
    old = build_catalog(settings.company_dir, date(2025, 1, 1))  # before v3 took effect
    assert {d.doc_id for d in old.docs if d.eligible} == {"SOP-IMP-04_v2"}
    kinds = {k for k, *_ in old.flags}
    assert {"not_yet_effective", "no_version_in_force"} <= kinds


def test_catalog_flags_contradictions_and_missing_files(settings):
    reg = REGISTER.replace("01/06/2024,Superseded", "01/06/2024,Current") + \
        "SOP-IMP-09,1,Ghost procedure,01/01/2026,Current,SOP-IMP-09_v1_missing.pdf\n" + \
        "SOP-EXP-01,4,Missed vessel cut-off and late documents,01/04/2026,Current,SOP-EXP-01_v3_cutoff.pdf\n"
    make_company_files(settings.company_dir, reg)
    cat = build_catalog(settings.company_dir, date(2026, 11, 20))
    flags = {(k, d) for k, d, _ in cat.flags}
    assert ("contradictory_register", "SOP-IMP-04") in flags  # two versions marked Current
    assert ("pdf_register_mismatch", "SOP-IMP-04_v2") in flags  # PDF says Superseded
    assert ("missing_pdf", "SOP-IMP-09_v1") in flags
    assert ("no_version_in_force", "SOP-IMP-09") in flags
    assert ("pdf_register_mismatch", "SOP-EXP-01_v4") in flags  # v4 points at the v3 file
    assert not any(d.eligible for d in cat.docs if d.doc_code == "SOP-IMP-09")


# --- masking before indexing --------------------------------------------------------

def test_index_is_masked_and_audited(kb):
    settings, con, retr, res = kb
    assert res["withheld_passages"] == 0
    assert res["privacy_audit"]["findings"] == 0 and res["privacy_audit"]["names_checked"] >= 2
    blob = "\n".join(r[0] for r in con.execute("SELECT text_masked FROM kb_passage")).upper()
    blob += "\n".join(f"{r[0]} {r[1]}" for r in con.execute("SELECT title, body FROM kb_passage_fts")).upper()
    for secret in (HANDLER.upper(), "TAN AH TESTING", "TESTNAME FAROUK", "012-555 0199", "5550199"):
        assert secret not in blob
    assert "[PHONE]" in blob and "[PERSON:" in blob
    # the header block (customer, handler) is never indexed
    assert "HANDLER" not in blob and "ENTERPRISE" not in blob
    # embedding input is exactly the masked text
    retr.search("permit", "semantic")
    assert all(HANDLER.upper() not in t.upper() and "012-555" not in t for t in retr.embedding_inputs)


def test_queries_are_masked_in_traces(kb):
    _s, con, retr, _ = kb
    retr.search("customer Encik Testname Farouk 012-555 0199 asks about his permit", "semantic")
    q = con.execute("SELECT query_masked FROM kb_trace ORDER BY trace_id DESC").fetchone()[0]
    assert "012-555" not in q and "Farouk" not in q and "[PHONE]" in q


# --- retrieval ----------------------------------------------------------------------

def test_import_and_export_questions_get_current_procedure_with_link(kb):
    settings, con, retr, _ = kb
    imp = answer(retr, "Import permit still pending, what should ops do?", "IMPORT", settings=settings, user="ops1", role="ops")
    assert imp["status"] == "ok"
    assert imp["guidance"][0]["citation"]["doc_id"] == "SOP-IMP-04_v3"
    link = imp["guidance"][0]["link"]
    assert link.endswith(f"#page={imp['guidance'][0]['citation']['page']}")
    exp = answer(retr, "Dokumen lambat, kontena tertinggal kapal. Apa perlu buat?", "EXPORT", settings=settings,
                 user="ops1", role="ops")
    assert exp["status"] == "ok" and exp["guidance"][0]["citation"]["doc_id"] == "SOP-EXP-01_v3"


@pytest.mark.parametrize("method", ["semantic", "keyword"])
def test_superseded_excluded_even_with_matching_wording(kb, method):
    _s, _c, retr, _ = kb
    q = "Wait for the customer to send the approved permit; check the permit after the vessel arrives"
    audit = retr.search(q, method, 3, ("procedure",), include_ineligible=True)
    assert audit[0].doc_id == "SOP-IMP-04_v2"  # the old wording really is the closest
    hits = retr.search(q, method, 5, ("procedure",))
    assert hits and all(h.doc_id != "SOP-IMP-04_v2" for h in hits)


def test_case_is_labelled_historical_and_flags_incomplete(kb):
    settings, _c, retr, _ = kb
    a = answer(retr, "Kenapa kontena import belum release? permit belum lulus", "IMPORT")
    h = a["historical"][0]
    assert h["case_id"] == "CC-2026-901" and h["label"].startswith("HISTORICAL CASE")
    assert h["evidence_for_shipment"] is False and h["quality"] == "incomplete"
    assert "IM269901" not in h["excerpt"]
    assert all(g["citation"]["doc_id"].startswith("SOP") for g in a["guidance"])


def test_no_match(kb):
    _s, _c, retr, _ = kb
    for q in ("What is the office dress code on Friday?", "How do I apply for annual leave?"):
        a = answer(retr, q)
        assert a["status"] == "no_match" and a["message"] == NO_MATCH and not a["guidance"] and not a["historical"]


# --- citation validation --------------------------------------------------------------

def test_validation_catches_fabricated_and_wrong_citations(kb):
    _s, _c, retr, _ = kb
    a = answer(retr, "Import permit still pending, what should ops do?", "IMPORT")
    assert validate_answer(retr, a) == (True, [])
    good = a["guidance"][0]

    def bad(**cite):
        b = dict(a, guidance=[dict(good, citation=dict(good["citation"], **cite))], historical=[])
        ok, why = validate_answer(retr, b)
        assert not ok
        return why

    assert any("does not exist" in w for w in bad(passage_id="SOP-IMP-04_v3_p9_s12"))
    assert any("cited page" in w for w in bad(page=99))
    assert any("not among the sources" in w or "not the version in force" in w
               for w in bad(passage_id="SOP-IMP-04_v2_p2_s3", doc_id="SOP-IMP-04_v2", version=2))
    case_pid = a["historical"][0]["citation"]["passage_id"]
    assert any("historical case cannot support" in w
               for w in bad(passage_id=case_pid, doc_id=case_pid.split("_")[0], doc_code=None, version=None,
                            section=case_pid.split("_s")[1], page=1))
    made_up = dict(a, guidance=[dict(good, text="Customs always waives all D&D within one day.")], historical=[])
    assert any("not supported" in w for w in validate_answer(retr, made_up)[1])
    no_cite = dict(a, guidance=[{"text": good["text"]}], historical=[])
    assert any("without full citation" in w for w in validate_answer(retr, no_cite)[1])


def test_old_ticket_reference_still_resolves(kb):
    _s, _c, retr, _ = kb
    ref = resolve_reference(retr, "SOP-IMP-04_v2_p2_s3")
    assert ref["in_force"] is False and ref["status"] == "Superseded" and ref["page"] == 2


# --- refresh / invalidation ----------------------------------------------------------

def test_new_version_refreshes_catalog_and_invalidates_cache(kb):
    settings, con, retr, res = kb
    retr.search("pending permit escalation", "semantic", 3, ("procedure",))
    assert con.execute("SELECT COUNT(*) FROM kb_result_cache").fetchone()[0] > 0
    earlier = dataclasses.replace(settings, scenario_date=date(2025, 1, 1))  # v2 in force then
    res2 = build_index(earlier)
    assert res2["catalog_version"] != res["catalog_version"] and res2["stale_cache_rows_deleted"] > 0
    hits = retr.search("pending permit escalation", "semantic", 3, ("procedure",))
    assert hits[0].doc_id == "SOP-IMP-04_v2"


# --- links and server-side access ------------------------------------------------------

def _params(link):
    from urllib.parse import parse_qs, urlparse
    u = urlparse(link)
    return u.path.split("/kb/doc/")[1], {k: v[0] for k, v in parse_qs(u.query).items()}


def test_signed_links_and_server_checks(kb):
    settings, con, _r, _ = kb
    doc, p = _params(make_link(settings, con, "ops1", "ops", "SOP-IMP-04_v3", 2))
    assert check_access(settings, con, doc, p)[0] == 200

    out = {}
    body = DocServer(settings, con)({"REQUEST_METHOD": "GET", "PATH_INFO": f"/kb/doc/{doc}",
                                     "QUERY_STRING": "&".join(f"{k}={v}" for k, v in p.items())},
                                    lambda s, h: out.update(status=s, headers=dict(h)))
    assert out["status"].startswith("200") and out["headers"]["Content-Type"] == "application/pdf"
    assert b"".join(body).startswith(b"%PDF")

    assert check_access(settings, con, doc, dict(p, role="admin"))[:2] == (403, "invalid signature")
    assert check_access(settings, con, doc, dict(p, page="3"))[0] == 403  # page not signed
    assert check_access(settings, con, "SOP-EXP-01_v3", p)[0] == 403  # link for another document
    assert check_access(settings, con, doc, p, now=time.time() + 9 * 3600)[1] == "link expired"
    assert make_link(settings, con, "cust7", "customer", "SOP-IMP-04_v3", 1) is None
    assert make_link(settings, con, "sales1", "sales", "CC-2026-901", 1) is None
    _d, bad_page = _params(make_link(settings, con, "ops1", "ops", "SOP-IMP-04_v3", 9))
    assert check_access(settings, con, doc, bad_page)[1] == "page does not exist"
    _d, ghost = _params(make_link(settings, con, "ops1", "ops", "SOP-IMP-04_v3", 1))
    assert check_access(settings, con, "SOP-IMP-99_v1", ghost)[0] in (403, 404)
    logged = con.execute("SELECT COUNT(*) FROM kb_access_log WHERE result NOT LIKE '200%'").fetchone()[0]
    assert logged >= 6


def test_diagnosis_does_not_use_historical_cases():
    import app.diagnosis
    import app.dnd
    for mod in (app.diagnosis, app.dnd):
        src = open(mod.__file__).read()
        assert "app.kb" not in src and "kb_passage" not in src
