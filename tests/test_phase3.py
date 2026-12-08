"""Phase 3: diagnosis, D&D calculation, citation validation and fallback.

All data here is made up. Expected amounts were worked out by hand from the tariff
(see the comments on each case) before running the code.
"""
from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal

import pytest

from app.db import connect_app
from app.diagnosis import diagnose
from app.dnd import attribute, compare_posted, job_dnd, select_tariff
from app.privacy import PrivacyGateway
from app.summary import build_payload, summarise, validate

TODAY = date(2026, 11, 20)
OPS = "From: [PERSON:aaaaaa] (selatbestari.example)\nTo: [PERSON:bbbbbb]\n\n"
CUST = "From: [PERSON:cccccc] (customer.example)\nTo: [PERSON:aaaaaa]\n\n"


@pytest.fixture
def con(settings):
    c = connect_app(settings)
    rows = [  # carrier, imp free, exp free, tier, r20, r40, valid_from
        ("PLCN", 5, 4, "5", "90", "160", "2026-01-01"), ("PLCN", 5, 4, "thereafter", "150", "260", "2026-01-01"),
        ("MRDN", 7, 5, "7", "85", "150", "2026-01-01"), ("MRDN", 7, 5, "thereafter", "135", "240", "2026-01-01"),
        ("ORCH", 10, 5, "5", "75", "140", "2026-01-01"), ("ORCH", 10, 5, "thereafter", "125", "225", "2026-01-01"),
        # a future tariff that must not be used for 2026 movements
        ("PLCN", 3, 2, "5", "999", "999", "2027-01-01"), ("PLCN", 3, 2, "thereafter", "999", "999", "2027-01-01"),
    ]
    for i, r in enumerate(rows):
        c.execute("INSERT INTO ref_tariff VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (r[0], r[0], r[1], r[2], r[3], r[4], r[5], r[6], "exports/REF.csv", i + 2))
    c.execute("INSERT INTO ref_note VALUES ('exports/REF.csv', 20, "
              "'Port storage for rolled export boxes (after 4 free days): 20ft RM30/day, 40ft RM60/day')")
    c.commit()
    return c


_line = iter(range(1000, 100000))


def job(c, job_no, carrier="PLCN", status="HLD", eta="2026-11-10", vessel="TEST VESSEL"):
    c.execute("INSERT INTO job(job_no,direction,customer_name,carrier_code,bl_no,vessel,eta_etd,status,src_file,src_line)"
              " VALUES (?,?,?,?,?,?,?,?,?,?)",
              (job_no, "IMPORT" if job_no.startswith("IM") else "EXPORT", "Made Up Sdn Bhd", carrier,
               f"{carrier}{job_no[2:]}", vessel, eta, status, "exports/JOBS.txt", next(_line)))


def move(c, job_no, cntr, size="20", discharge=None, gate_out=None, gate_in=None, empty_return=None):
    c.execute("INSERT INTO container_move(job_no,cntr_raw,cntr_no,check_ok,size,type,discharge,gate_out,gate_in,"
              "empty_return,src_file,src_line) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
              (job_no, cntr, cntr, 1, size, "GP", discharge, gate_out, gate_in, empty_return,
               "exports/CNTR.csv", next(_line)))


def customs(c, job_no, status="SUB", submit="2026-11-09", appr=None):
    c.execute("INSERT INTO customs_decl VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (f"K1/26/PKL/{job_no}", job_no, "K1", submit, status, appr, "85395000", "1", "1",
               "exports/CUSREF.txt", next(_line)))


def permit(c, job_no, status="PND", applied="2026-11-05", appr=None):
    c.execute("INSERT INTO permit VALUES (?,?,?,?,?,?,?,?)",
              (f"PRM{job_no}", job_no, "SIRIM approval", applied, appr, status, "exports/PRM.txt", next(_line)))


def evidence(c, job_no, text, day, kind="email", title="", link_status="linked"):
    cur = c.execute("INSERT INTO evidence(source_type,src_file,src_loc,doc_date,title,text_masked,extraction) "
                    "VALUES (?,?,?,?,?,?,?)", (kind, f"exports/emails/{next(_line)}.eml", "message", day, title, text,
                                               "email"))
    c.execute("INSERT INTO evidence_link VALUES (?,?,?,?,?)", (cur.lastrowid, job_no, "job", link_status, None))
    return f"EV{cur.lastrowid}"


def charge(c, job_no, line_no, code, desc, amount):
    c.execute("INSERT INTO charge VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
              (job_no, line_no, code, desc, "MYR", amount, "1", amount, "INV", "2026-11-20", "exports/CHG.csv",
               next(_line)))


# -- D&D ---------------------------------------------------------------------------

@pytest.mark.parametrize("returned,days,total", [
    ("2026-11-06", 0, "0.00"),     # dwell 5 = free 5 -> nothing
    ("2026-11-07", 1, "90.00"),    # first chargeable day
    ("2026-11-11", 5, "450.00"),   # exactly the end of tier 1 (5 x 90)
    ("2026-11-12", 6, "600.00"),   # first day of 'thereafter': 450 + 150
    ("2026-11-15", 9, "1050.00"),  # 450 + 4 x 150
])
def test_import_tier_boundaries(con, returned, days, total):
    job(con, "IM269001")
    move(con, "IM269001", "TEST0000001", "20", discharge="2026-11-01", empty_return=returned)
    r = job_dnd(con, "IM269001", TODAY)["containers"][0]
    assert (r.chargeable_days, str(r.total), r.provisional) == (days, total, False)
    if days:
        assert r.first_chargeable_date == "2026-11-06" and r.last_free_date == "2026-11-05"
        assert sum(t.amount for t in r.tiers) == r.total


def test_matches_posted_examples(con):
    # MRDN 40ft discharged 16.06, returned 02.07: 16 - 7 = 9 days: 7 x 150 + 2 x 240 = 1530 (matches a posted charge)
    job(con, "IM269002", "MRDN", status="CLS")
    move(con, "IM269002", "TEST0000002", "40", discharge="2026-06-16", empty_return="2026-07-02")
    # ORCH export 20ft picked up 18.08, gated in 01.09: 14 - 5 = 9 days: 5 x 75 + 4 x 125 = 875 (matches a posted charge)
    job(con, "EX269003", "ORCH", status="CLS")
    move(con, "EX269003", "TEST0000003", "20", gate_out="2026-08-18", gate_in="2026-09-01")
    charge(con, "IM269002", 1, "DEM", "DEMURRAGE/DETENTION 9D", "1530.00")
    charge(con, "EX269003", 1, "DET", "DETENTION EMPTY 9D", "900.00")
    a = job_dnd(con, "IM269002", TODAY)
    b = job_dnd(con, "EX269003", TODAY)
    assert a["total"] == Decimal("1530.00") and a["posted_comparison"][0]["result"] == "match"
    assert b["total"] == Decimal("875.00") and b["containers"][0].kind == "export_detention"
    assert b["posted_comparison"][0]["result"] == "difference"   # posted 900 vs calculated 875


def test_provisional_counts_today_and_future_tariff_ignored(con):
    job(con, "IM269004")
    move(con, "IM269004", "TEST0000004", "40", discharge="2026-11-12")   # still out
    r = job_dnd(con, "IM269004", TODAY)["containers"][0]
    # 12.11..20.11 inclusive = 9 days; 9 - 5 = 4 chargeable at the 2026 rate 160
    assert r.provisional and r.chargeable_days == 4 and r.total == Decimal("640.00")
    assert select_tariff(con, "PLCN", date(2027, 2, 1))[0] == 3


def test_missing_tariff_size_and_start(con):
    job(con, "IM269005", "ZZZZ")
    move(con, "IM269005", "TEST0000005", "40", discharge="2026-11-01", empty_return="2026-11-20")
    job(con, "IM269006")
    move(con, "IM269006", "TEST0000006", "45", discharge="2026-11-01", empty_return="2026-11-07")
    move(con, "IM269006", "TEST0000007", "20")  # not discharged
    assert job_dnd(con, "IM269005", TODAY)["containers"][0].status == "no_tariff"
    c45, c20 = job_dnd(con, "IM269006", TODAY)["containers"]
    assert c45.total == Decimal("160.00") and "40ft rate assumed" in c45.notes[0]
    assert c20.status == "not_started"


def test_storage_needs_loading_date(con):
    job(con, "EX269007", status="BKD")
    move(con, "EX269007", "TEST0000008", "40", gate_out="2026-11-10", gate_in="2026-11-14")
    assert all(c.kind != "export_storage" for c in job_dnd(con, "EX269007", TODAY)["containers"])
    r = job_dnd(con, "EX269007", TODAY, loaded=date(2026, 11, 21))
    st = [c for c in r["containers"] if c.kind == "export_storage"][0]
    assert (st.chargeable_days, st.total) == (3, Decimal("180.00"))   # 7 - 4 days x RM60


def test_attribution_policy(con):
    job(con, "IM269008")
    move(con, "IM269008", "TEST0000009", "20", discharge="2026-11-01", empty_return="2026-11-15")
    c = job_dnd(con, "IM269008", TODAY)["containers"][0]
    assert c.chargeable_days == 9 and c.total == Decimal("1050.00")
    rows = attribute(c, [{"cause": "permit_pending", "start": "2026-11-03", "end": "2026-11-09", "citations": ["X"]}])
    # hold 6 days -> min(9, 6) = 6 days; 1050 x 6 / 9 = 700; 3 days / 350 unresolved
    assert rows[0]["days"] == 6 and rows[0]["amount"] == "700.00" and rows[0]["payer"] == "Consignee"
    assert rows[1]["cause"] == "unresolved" and rows[1]["days"] == 3 and rows[1]["amount"] == "350.00"
    assert attribute(c, []) == [{"cause": "unresolved", "payer": "Needs staff decision", "days": 9,
                                 "amount": "1050.00", "citations": []}]


# -- diagnosis ---------------------------------------------------------------------------

def test_clear_import_hold(con):
    job(con, "IM269010")
    move(con, "IM269010", "TEST0000010", discharge="2026-11-11")
    customs(con, "IM269010")
    permit(con, "IM269010")
    ev = evidence(con, "IM269010", OPS + "The SIRIM approval has not been approved. Agency requested additional "
                  "documents.", "2026-11-12", title="Permit not approved yet")
    d = diagnose(con, "IM269010", TODAY)
    assert d.status == "diagnosed" and d.likely_cause["code"] == "permit_pending"
    assert d.likely_cause["state"] == "active" and ev in d.likely_cause["citations"]
    assert d.holds and d.holds[0]["start"] == "2026-11-05"
    assert all(t["citation"] in d.sources for t in d.timeline)


def test_conflicting_evidence_is_excluded(con):
    job(con, "IM269011", vessel="TEST HOPE")
    move(con, "IM269011", "TEST0000011", discharge="2026-11-11")
    job(con, "IM269012", status="REL")
    move(con, "IM269012", "OTHR0000012", discharge="2026-11-11")
    customs(con, "IM269011", status="SUB")
    good = evidence(con, "IM269011", OPS + "K1 assessed. Import duty and SST payable; release only after payment "
                    "is credited.", "2026-11-14")
    wrong = evidence(con, "IM269011", OPS + "Customs release obtained and D/O issued for OTHR 000001 2. "
                     "Vessel TEST SPIRIT V.12N", "2026-11-13", title="Released - D/O ready IM269011")
    d = diagnose(con, "IM269011", TODAY)
    assert d.likely_cause["code"] == "duty_payment" and wrong not in d.likely_cause["citations"]
    c = [x for x in d.conflicts if x["kind"] == "wrong_shipment"][0]
    assert c["citations"] == [wrong] and "IM269012" in c["detail"] and "TEST SPIRIT" in c["detail"]
    assert good in d.likely_cause["citations"]


def test_release_claim_contradicts_customs_status(con):
    job(con, "IM269013")
    move(con, "IM269013", "TEST0000013", discharge="2026-11-11")
    customs(con, "IM269013", status="SUB")
    evidence(con, "IM269013", OPS + "Customs release obtained. Haulier can collect.", "2026-11-15")
    d = diagnose(con, "IM269013", TODAY)
    assert any(c["kind"] == "status_conflict" for c in d.conflicts)
    assert d.status == "withheld" and d.likely_cause is None


def test_ambiguous_identifier_withholds(con):
    for j in ("IM269014", "IM269015"):
        job(con, j, status="OPN")
        move(con, j, "DUPL0000014", discharge="2026-11-15")
    d = diagnose(con, "DUPL 000001 4", TODAY)
    assert d.status == "ambiguous" and d.job_no is None and d.likely_cause is None
    assert set(d.jobs) == {"IM269014", "IM269015"}


def test_unsupported_evidence_withheld(con):
    job(con, "IM269016")
    move(con, "IM269016", "TEST0000016", discharge="2026-11-11")
    evidence(con, "IM269016", CUST + "Where is my container? Customs hold?", "2026-11-15",
             title="Urgent: where is my container")
    evidence(con, "IM269016", "Status: yard full, delay", "2026-11-14", kind="tracker_row")
    d = diagnose(con, "IM269016", TODAY)
    assert d.status == "withheld" and d.likely_cause is None
    assert any("weak signal only: Port congestion" in g for g in d.gaps)
    assert any("legacy status HLD" in g for g in d.gaps)


def test_export_missed_cutoff_and_resolved_vgm(con):
    job(con, "EX269017", status="BKD")
    move(con, "EX269017", "TEST0000017", "40", gate_out="2026-11-10", gate_in="2026-11-16")
    evidence(con, "EX269017", OPS + "We have not received the VGM. The terminal will not accept gate-in.",
             "2026-11-13")
    evidence(con, "EX269017", OPS + "Documents received after the cut-off. Cargo will go on next vessel.",
             "2026-11-18")
    d = diagnose(con, "EX269017", TODAY)
    states = {c["code"]: c["state"] for c in d.candidates}
    assert states == {"vgm_missing": "resolved", "missed_cutoff": "active"}
    assert d.likely_cause["code"] == "missed_cutoff"


def test_resolved_customs_query(con):
    job(con, "IM269018", status="REL")
    move(con, "IM269018", "TEST0000018", discharge="2026-11-11")
    customs(con, "IM269018", status="REL", appr="2026-11-17")
    evidence(con, "IM269018", OPS + "Customs has queried the HS classification. Tariff classification of 'X' is "
             "doubtful.", "2026-11-12")
    d = diagnose(con, "IM269018", TODAY)
    assert d.likely_cause["code"] == "customs_hs_query" and d.likely_cause["state"] == "resolved"
    assert d.likely_cause["resolved_on"] == "2026-11-17"


# -- model summary -----------------------------------------------------------------------

class FakeClient:
    def __init__(self, reply=None, exc=None):
        self.reply, self.exc, self.payload = reply, exc, None

    def summarise(self, system, payload, schema):
        self.payload = payload
        if self.exc:
            raise self.exc
        return self.reply if isinstance(self.reply, str) else json.dumps(self.reply)


@pytest.fixture
def held(con):
    job(con, "IM269020")
    move(con, "IM269020", "TEST0000020", discharge="2026-11-11")
    permit(con, "IM269020")
    ev = evidence(con, "IM269020", OPS + "Permit not approved yet. Pls call 012-555 1234 Encik Ahmad bin Ali.",
                  "2026-11-12")
    return diagnose(con, "IM269020", TODAY), ev


def _evtext(con):
    return {f"EV{r[0]}": r[1] for r in con.execute("SELECT evidence_id, text_masked FROM evidence")}


def test_valid_summary_accepted_and_payload_minimal(con, held):
    d, ev = held
    reply = {"likely_cause": {"code": "permit_pending", "explanation": "Permit pending.", "citations": [ev]},
             "timeline": [{"date": "2026-11-12", "event": "Permit not approved", "citations": [ev]}],
             "evidence_gaps": [], "staff_checks": []}
    fc = FakeClient(reply)
    r = summarise(d, _evtext(con), PrivacyGateway(["Ahmad bin Ali"]), fc)
    assert r.status == "validated" and r.summary["likely_cause"]["code"] == "permit_pending"
    assert "012-555" not in fc.payload and "Ahmad" not in fc.payload and "Made Up Sdn Bhd" not in fc.payload
    assert not re.search(r"\bRM ?\d", fc.payload)  # no money figures


@pytest.mark.parametrize("reply,reason", [
    ({"likely_cause": {"code": "permit_pending", "explanation": "x", "citations": ["EV99999"]},
      "timeline": [], "evidence_gaps": [], "staff_checks": []}, "unknown citation IDs"),
    ({"likely_cause": {"code": "vessel_delay", "explanation": "x", "citations": []},
      "timeline": [], "evidence_gaps": [], "staff_checks": []}, "not a supported candidate"),
    ({"likely_cause": {"code": "permit_pending", "explanation": "x", "citations": []},
      "timeline": [{"date": "12/11/2026", "event": "x", "citations": []}], "evidence_gaps": [], "staff_checks": []},
     "no citation"),
    ("not json {", "not valid JSON"),
])
def test_invalid_summary_falls_back(con, held, reply, reason):
    d, _ = held
    r = summarise(d, _evtext(con), PrivacyGateway(), FakeClient(reply))
    assert r.status == "manual" and any(reason in x for x in r.reasons)


def test_model_failure_and_no_model(con, held):
    d, _ = held
    assert summarise(d, _evtext(con), PrivacyGateway(), FakeClient(exc=TimeoutError())).reasons == \
        ["model call failed: TimeoutError"]
    assert summarise(d, _evtext(con), PrivacyGateway(), None).status == "manual"
    # the deterministic diagnosis and D&D are still there for staff
    assert d.likely_cause and job_dnd(con, "IM269020", TODAY)["containers"][0].status == "calculated"


def test_model_may_not_conclude_when_withheld(con):
    job(con, "IM269021")
    move(con, "IM269021", "TEST0000021", discharge="2026-11-11")
    ev = evidence(con, "IM269021", "Status: HOLD", "2026-11-12", kind="tracker_row")
    d = diagnose(con, "IM269021", TODAY)
    assert d.status == "withheld"
    _, allowed = build_payload(d, _evtext(con), PrivacyGateway())
    bad = {"likely_cause": {"code": "customs_exam", "explanation": "x", "citations": [ev]},
           "timeline": [], "evidence_gaps": [], "staff_checks": []}
    assert "evidence does not support a conclusion" in validate(json.dumps(bad), d, allowed)[1][0]
    ok = {**bad, "likely_cause": {"code": "undetermined", "explanation": "unclear", "citations": []}}
    assert validate(json.dumps(ok), d, allowed)[1] == []
