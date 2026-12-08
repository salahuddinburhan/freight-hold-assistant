"""Held-out retrieval evaluation for Phase 4: semantic vs keyword on the same masked corpus.

    .venv/bin/python -m tests.heldout_phase4        # needs `python -m app.cli kb-build` first

The questions are written by hand and are not used to tune the concept lexicon or thresholds.
Expected sources are page/section passages in the version in force on the scenario date.
Both methods use the same masked passages and the same eligibility filter (k=5 procedures,
top-3 distinct cases). Results go to data/reports/kb_eval.md.
"""
from __future__ import annotations

import json

from app.config import load_settings
from app.db import connect_app, connect_restricted
from app.kb.embed import concepts
from app.kb.retrieve import PROC_MIN, Retriever, answer
from app.privacy import PrivacyGateway

K = 5
# (id, question, direction, kind, expected passage ids / expected related procedure, tags)
PROCEDURE_Q = [
    ("P01", "Customs is asking about the HS code of our LED lamps. What documents do we need from the customer?",
     "IMPORT", ["SOP-IMP-01_v3_p2_s4", "SOP-IMP-01_v3_p2_s3"], "en"),
    ("P02", "Kastam tanya pasal nilai barang terlalu rendah, apa dokumen perlu dari customer?",
     "IMPORT", ["SOP-IMP-02_v3_p2_s4", "SOP-IMP-02_v3_p2_s3"], "ms"),
    ("P03", "Container selected for physical exam - who must attend and what do we record?",
     "IMPORT", ["SOP-IMP-03_v3_p2_s3"], "en"),
    ("P04", "When should I escalate a pending import permit to the supervisor?",
     "IMPORT", ["SOP-IMP-04_v3_p4_s7"], "en"),
    ("P05", "Customer has not paid the duty yet, can we advance the duty for them?",
     "IMPORT", ["SOP-IMP-05_v3_p2_s3", "SOP-IMP-05_v3_p4_s7"], "en"),
    ("P06", "Shipping line tak release DO sebab freight belum bayar by shipper, siapa tanggung D&D?",
     "IMPORT", ["SOP-IMP-06_v3_p3_s5"], "mixed"),
    ("P07", "Invoice weight differs from the B/L by 0.5 percent, is that a mismatch?",
     "IMPORT", ["SOP-IMP-07_v3_p1_s2"], "en"),
    ("P08", "Vessel delayed 4 days, will the customer be charged demurrage?",
     "IMPORT", ["SOP-IMP-08_v3_p2_s3", "SOP-IMP-08_v3_p3_s6"], "en"),
    ("P09", "Lori tak ada, haulier cancel trip lagi. What do we tell the customer?",
     "IMPORT", ["SOP-IMP-09_v3_p2_s4", "SOP-IMP-09_v3_p4_s7"], "mixed"),
    ("P10", "Consignee warehouse is full and they want to delay delivery by 5 days",
     "IMPORT", ["SOP-IMP-09_v3_p2_s3"], "en"),
    ("P11", "VGM not filed yet and cut-off is tomorrow, can we estimate the weight for the exporter?",
     "EXPORT", ["SOP-EXP-01_v3_p2_s4"], "en"),
    ("P12", "K2 kena query oleh kastam, berapa lama kita ada untuk jawab?",
     "EXPORT", ["SOP-EXP-02_v3_p2_s3"], "ms"),
    ("P13", "Depot has no empty containers for our export loading, what action?",
     "EXPORT", ["SOP-EXP-03_v3_p2_s4"], "en"),
    ("P14", "Carrier rolled the same booking twice, do I escalate?",
     "EXPORT", ["SOP-EXP-03_v3_p4_s8"], "en"),
    ("P15", "Nak export palm oil derivatives, lesen apa yang perlu?",
     "EXPORT", ["GDE-01_v1_p2_s4", "SOP-EXP-02_v3_p3_s5", "SOP-EXP-02_v3_p2_s4"], "mixed"),
    ("P16", "Can I promise the customer that the detention charges will be waived?",
     None, ["POL-01_v2_p2_s4", "POL-02_v4_p2_s3"], "en"),
    ("P17", "How many free days does Orchid Container Line give for imports?",
     "IMPORT", ["TAR-01_v3_p2_s2"], "en"),
    ("P18", "Customer disputes our D&D invoice, how fast must we respond?",
     None, ["POL-01_v2_p3_s5"], "en"),
    ("P19", "Someone on Telegram who is not linked to the customer asks where a container is",
     None, ["POL-02_v4_p1_s1"], "en"),
    # superseded traps: wording follows the old version
    ("S01", "Should we wait for the amended document before telling the customer about a mismatch?",
     "IMPORT", ["SOP-IMP-07_v3_p2_s3", "SOP-IMP-07_v3_p3_s6"], "superseded"),
    ("S02", "Escalate a pending permit after day 7 of waiting?",
     "IMPORT", ["SOP-IMP-04_v3_p4_s7"], "superseded"),
    ("S03", "Pelican Shipping import free time is 4 days, right?",
     "IMPORT", ["TAR-01_v3_p2_s2"], "superseded"),
    ("S04", "Any difference between documents is treated as a mismatch?",
     "IMPORT", ["SOP-IMP-07_v3_p1_s2"], "superseded"),
]
CASE_Q = [
    ("C01", "Past case where an export missed the vessel cut-off because documents were late", "EXPORT", "SOP-EXP-01", "en"),
    ("C02", "Pernah ada kes kontena kena pemeriksaan fizikal kastam?", "IMPORT", "SOP-IMP-03", "ms"),
    ("C03", "Previous example where no haulier driver was available after release", "IMPORT", "SOP-IMP-09", "en"),
    ("C04", "Old case: depot had no empty box for export", "EXPORT", "SOP-EXP-03", "en"),
    ("C05", "Kes lama DO ditahan sebab freight belum bayar", "IMPORT", "SOP-IMP-06", "ms"),
]
NO_MATCH_Q = [
    ("N01", "What is the company policy on annual leave?"),
    ("N02", "Can you recommend a good restaurant near Port Klang?"),
    ("N03", "How do I reset my email password?"),
    ("N04", "Air freight dangerous goods rules for lithium batteries"),
]


def run(write: bool = True) -> dict:
    s = load_settings()
    con = connect_app(s)
    retr = Retriever(con, PrivacyGateway.from_settings(s, connect_restricted(s)))
    out = {"semantic": {}, "keyword": {}}
    rows = []
    for m in ("semantic", "keyword"):
        r = out[m]
        hit1 = hit5 = cite_ok = valid = 0
        misses = []
        for qid, q, d, exp, tag in PROCEDURE_Q:
            hits = retr.search(q, m, K, ("procedure",), d)
            ids = [h.passage_id for h in hits]
            h1, h5 = bool(ids) and ids[0] in exp, any(i in exp for i in ids)
            hit1 += h1
            hit5 += h5
            a = answer(retr, q, d, method=m)
            first = a["guidance"][0]["citation"]["passage_id"] if a["guidance"] else None
            cite_ok += first in exp
            valid += a["status"] == "ok"
            if not h5 or first not in exp:
                misses.append(f"{qid} ({tag}) top={ids[:2]} first_cited={first} expected={exp}")
            rows.append((m, qid, tag, h1, h5, first in exp, a["status"]))
        # superseded leakage with vs without the eligibility filter
        leak = sum(any(not h.eligible for h in retr.search(q, m, K, ("procedure",), d)) for _i, q, d, _e, _t in PROCEDURE_Q)
        would_leak = sum(any(not h.eligible for h in retr.search(q, m, 1, ("procedure",), d, include_ineligible=True))
                         for _i, q, d, _e, t in PROCEDURE_Q if t == "superseded")
        case_hit = 0
        for qid, q, d, code, tag in CASE_Q:
            seen = []
            for h in retr.search(q, m, 15, ("case",), d):
                if h.doc_id not in seen:
                    seen.append((h.doc_id, h.cause_code))
            top3 = list(dict.fromkeys(seen))[:3]
            ok = any(c == code for _d, c in top3)
            case_hit += ok
            if not ok:
                misses.append(f"{qid} ({tag}) cases={top3} expected cause {code}")
            rows.append((m, qid, tag, None, ok, None, None))
        nm_raw = nm_gate = 0
        for qid, q in NO_MATCH_Q:
            hits = retr.search(q, m, K)
            raw_none = not hits or (m == "semantic" and max(h.score for h in hits) < PROC_MIN)
            nm_raw += raw_none
            a = answer(retr, q, method=m)
            nm_gate += a["status"] == "no_match"
            if a["status"] != "no_match":
                misses.append(f"{qid} answered instead of no-match: {[g['citation']['passage_id'] for g in a['guidance']][:2]}")
        n = len(PROCEDURE_Q)
        r.update({"procedure_hit@1": f"{hit1}/{n}", f"procedure_hit@{K}": f"{hit5}/{n}",
                  "first_citation_correct": f"{cite_ok}/{n}", "answers_passing_validation": f"{valid}/{n}",
                  "superseded_in_results": leak, "superseded_would_rank_first_without_filter":
                  f"{would_leak}/{sum(t == 'superseded' for *_x, t in PROCEDURE_Q)}",
                  "similar_case_hit@3": f"{case_hit}/{len(CASE_Q)}",
                  "no_match_by_retrieval_alone": f"{nm_raw}/{len(NO_MATCH_Q)}",
                  "no_match_with_topic_gate": f"{nm_gate}/{len(NO_MATCH_Q)}", "misses": misses})
    by_tag = {}
    for m, _q, tag, _h1, h5, _c, _st in rows:
        by_tag.setdefault((m, tag), [0, 0])
        by_tag[(m, tag)][0] += bool(h5)
        by_tag[(m, tag)][1] += 1
    out["by_language_or_type"] = {f"{m}:{t}": f"{a}/{b}" for (m, t), (a, b) in sorted(by_tag.items())}
    audit = json.loads(con.execute("SELECT value FROM kb_meta WHERE key='privacy_audit'").fetchone()[0])
    out["privacy_audit"] = {k: audit[k] for k in ("checked", "names_checked", "findings")}
    out["queries_without_domain_concept"] = [qid for qid, q, *_ in PROCEDURE_Q + CASE_Q if not concepts(q)]
    if write:
        _report(s, out)
    return out


def _report(s, out):
    p = s.data_dir / "reports" / "kb_eval.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    keys = [k for k in out["semantic"] if k != "misses"]
    lines = ["# Phase 4 retrieval evaluation", "", f"Scenario date: {s.scenario_date}", "",
             "| Metric | Semantic | Keyword (FTS5 BM25) |", "| --- | --- | --- |"]
    lines += [f"| {k} | {out['semantic'][k]} | {out['keyword'][k]} |" for k in keys]
    lines += ["", "## Hit by question type", ""] + [f"- {k}: {v}" for k, v in out["by_language_or_type"].items()]
    for m in ("semantic", "keyword"):
        lines += ["", f"## Misses ({m})", ""] + [f"- {x}" for x in out[m]["misses"] or ["none"]]
    lines += ["", f"Privacy audit of indexed content: {out['privacy_audit']}"]
    p.write_text("\n".join(lines) + "\n")
    print(f"report: {p}")


if __name__ == "__main__":
    res = run()
    print(json.dumps(res, indent=1, ensure_ascii=False))
