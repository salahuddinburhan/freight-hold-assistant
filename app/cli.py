"""Staff command line for Phase 1.

    python -m app.cli import                 # import / reimport all exports
    python -m app.cli search IM269001        # job, B/L, container, K1/K2 form or permit no
    python -m app.cli trace exports/LEGACY_CHARGES.csv 12
    python -m app.cli review                 # write the review report
    python -m app.cli evidence               # Phase 2: tracker, e-mails, PDFs -> evidence + comparisons
    python -m app.cli compare IM269001       # document comparison for one shipment
    python -m app.cli diagnose IM269001      # Phase 3: timeline, likely cause, conflicts, D&D
    python -m app.cli dnd IM269001 --loaded 2026-11-28   # D&D only (export storage needs a loading date)
    python -m app.cli dnd-check              # calculated vs posted D&D for every job -> report
    python -m app.cli kb-build               # Phase 4: procedure/case catalog + masked index + privacy audit
    python -m app.cli kb-ask "permit pending, what do we do?" --direction IMPORT --user ops1 --role ops
    python -m app.cli kb-search "tertinggal kapal" --method keyword
    python -m app.cli kb-serve               # signed page links -> PDF (127.0.0.1:8090)
    Phase 5 (Telegram, tickets, approval): see app/tickets/cli.py
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter

from app.config import ROOT, load_settings
from app.db import connect_app
from app.ingest.importer import run_import
from app.search import evidence_for_job, lookup, shipment, trace


def cmd_import(s, _a):
    print(json.dumps(run_import(s), indent=2))


def cmd_search(s, a):
    con = connect_app(s)
    res = lookup(con, a.term, s.scenario_date)
    print(f"query={res.query!r} kind={res.kind} jobs={res.jobs} chosen={res.chosen}")
    if res.note:
        print(f"note: {res.note}")
    if not res.chosen:
        return 1
    sh = shipment(con, res.chosen, reveal=a.reveal)
    j = sh["job"]
    print(f"\n{j['job_no']} {j['direction']} status={j['status']} B/L={j['bl_raw']} carrier={j['carrier_code']} "
          f"vessel={j['vessel']} ETA/ETD={j['eta_etd']} customer={j['customer_name']} party={j['party_id']}")
    print(f"  source: {j['src_file']}:{j['src_line']}")
    for m in sh["containers"]:
        print(f"  CNTR {m['cntr_no']} ({m['cntr_raw']}) {m['size']}{m['type']} disch={m['discharge']} "
              f"out={m['gate_out']} in={m['gate_in']} empty_rtn={m['empty_return']}  [{m['src_file']}:{m['src_line']}]")
    for c in sh["customs"]:
        print(f"  {c['form_type']} {c['form_no']} {c['status']} submit={c['submit_date']} appr={c['approval_date']} "
              f"HS={c['hs_code']}  [{c['src_file']}:{c['src_line']}]")
    for p in sh["permits"]:
        print(f"  PERMIT {p['permit_no']} {p['permit_type']} {p['status']} appr={p['approval_date']}  "
              f"[{p['src_file']}:{p['src_line']}]")
    for c in sh["charges"]:
        print(f"  CHG {c['line_no']:>2} {c['code']} {c['description']:<28} {c['currency']} {c['amount']:>10} (MYR {c['amount_myr']})  "
              f"[{c['src_file']}:{c['src_line']}]")
    for r in sh["review"]:
        print(f"  REVIEW {r['severity']}: {r['detail']}")
    ev = evidence_for_job(con, res.chosen)
    if ev["evidence"]:
        print("\n  Evidence (masked):")
    for e in ev["evidence"]:
        flag = "  [REVIEW LINK]" if e["status"] == "review" else ("  [VERIFY]" if e["needs_review"] else "")
        snippet = " ".join((e["text_masked"] or "").split())[:110]
        print(f"  {e['source_type']:<11} {e['src_file']} [{e['src_loc']}] via {e['method']}{flag}")
        print(f"      {e['title'] or ''} | {snippet}")
    for c in ev["comparisons"]:
        if c["result"] != "match":
            print(f"  COMPARE {c['result'].upper()}: {c['detail']}")
    return 0


def cmd_trace_evidence(s, a):
    from app.db import connect_restricted
    from app.search import trace_evidence
    con = connect_app(s)
    t = trace_evidence(con, connect_restricted(s) if a.reveal else None, a.evidence_id)
    print(f"{t['source_type']} {t['src_file']} [{t['src_loc']}] {t['doc_type'] or ''} {t['doc_no'] or ''} "
          f"read={t['extraction']} conf={t['confidence']}")
    for p in t["pages"]:
        print(f"  page {p['page']}: {p['extraction']} rotation={p['rotation']} conf={p['confidence']}")
    print(t["text"])


def cmd_evidence(s, _a):
    from app.ingest.evidence import run_evidence_import
    print(json.dumps(run_evidence_import(s), indent=2))


def cmd_compare(s, a):
    con = connect_app(s)
    ev = evidence_for_job(con, a.job.upper())
    for c in ev["comparisons"]:
        print(f"{c['result']:<14} {c['detail']}")
    return 0


def _print_dnd(r):
    print(f"\nD&D (as of {r['as_of']}, carrier {r['carrier_code']}){' PROVISIONAL' if r['provisional'] else ''}:")
    for c in r["containers"]:
        head = f"  {c.cntr_no} {c.size}ft {c.kind}: {c.status}"
        if c.status != "calculated":
            print(head + " - " + "; ".join(c.notes))
            continue
        print(f"{head} start={c.start} end={c.end or 'open'} free={c.free_days}d (last free {c.last_free_date}) "
              f"dwell={c.dwell_days}d chargeable={c.chargeable_days}d total RM{c.total}"
              + (" [provisional]" if c.provisional else ""))
        for t in c.tiers:
            print(f"      tier {t.tier}: {t.days}d x RM{t.rate} = RM{t.amount}  ({t.first_date}..{t.last_date})")
        for at in c.attribution:
            print(f"      cause {at['cause']}: {at['days']}d RM{at['amount']} -> {at['payer']} "
                  f"{' '.join(at['citations'])}")
        print(f"      tariff: {', '.join(c.tariff_src)}" + ("; " + "; ".join(c.notes) if c.notes else ""))
    print(f"  calculated total RM{r['total']}")
    for p in r["posted_comparison"]:
        print(f"  POSTED {p['result']}: {p['detail']}  [{p['src']}]" if p["src"] else f"  {p['result']}: {p['detail']}")


def cmd_diagnose(s, a):
    from datetime import date as _date
    from app.diagnosis import diagnose
    from app.dnd import job_dnd
    from app.privacy import PrivacyGateway
    from app.summary import default_client, summarise
    con = connect_app(s)
    as_of = _date.fromisoformat(a.as_of) if a.as_of else s.scenario_date
    d = diagnose(con, a.term, as_of)
    print(f"query={d.query!r} job={d.job_no} status={d.status}" + (f" note: {d.note}" if d.note else ""))
    if d.job_no is None:
        for g in d.gaps + d.staff_checks:
            print(f"  ! {g}")
        return 1
    lc = d.likely_cause
    print(f"{d.job_no} {d.direction} legacy status {d.job_status}")
    print("LIKELY CAUSE: " + (f"{lc['label']} [{lc['state']}] since {lc['since']}"
                              + (f", resolved {lc['resolved_on']}" if lc['resolved_on'] else "")
                              + f"  cites {' '.join(lc['citations'])}" if lc else "WITHHELD - needs staff review"))
    print("\nTimeline:")
    for t in d.timeline:
        flag = f" [EXCLUDED: {t['excluded']}]" if t.get("excluded") else ""
        print(f"  {t['date'] or 'undated':<10} {t['citation']:<26} {t['event'][:110]}{flag}")
    for title, items in (("Conflicts", [c["detail"] for c in d.conflicts]), ("Document mismatches", [m["detail"] for m in d.mismatches]),
                         ("Unverified links", [f"{u['citation']}: {u['detail']}" for u in d.unverified_links]),
                         ("Evidence gaps", d.gaps), ("Staff checks", d.staff_checks)):
        if items:
            print(f"\n{title}:")
            for i in items:
                print(f"  - {i}")
    _print_dnd(job_dnd(con, d.job_no, as_of, holds=d.holds,
                       loaded=_date.fromisoformat(a.loaded) if a.loaded else None))
    if a.model:
        ev = {f"EV{e['evidence_id']}": e["text_masked"] for e in evidence_for_job(con, d.job_no)["evidence"]}
        r = summarise(d, ev, PrivacyGateway.from_settings(s), default_client(), con=con)
        print(f"\nModel summary: {r.status}" + (f" ({'; '.join(r.reasons)})" if r.reasons else ""))
        if r.summary:
            print(json.dumps(r.summary, indent=2, ensure_ascii=False))
    print("\nSources:")
    for cid, src in d.sources.items():
        print(f"  {cid:<26} {src.get('file', '')} {src.get('loc', '')} {src.get('kind', '')}")
    return 0


def cmd_dnd(s, a):
    from datetime import date as _date
    from app.dnd import job_dnd
    con = connect_app(s)
    res = lookup(con, a.term, s.scenario_date)
    if not res.chosen:
        print(f"no single job: {res.note} {res.jobs}")
        return 1
    as_of = _date.fromisoformat(a.as_of) if a.as_of else s.scenario_date
    _print_dnd(job_dnd(con, res.chosen, as_of, loaded=_date.fromisoformat(a.loaded) if a.loaded else None))
    return 0


def cmd_dnd_check(s, a):
    from app.dnd import reconcile_all
    con = connect_app(s)
    res = reconcile_all(con, s.scenario_date)
    counts = Counter(x["result"] for v in res.values() for x in v)
    out = s.data_dir / "reports" / "dnd_check.md"
    lines = ["# D&D check: calculated vs posted", "", f"Scenario date: {s.scenario_date}", "",
             f"Jobs with posted DEM/DET/STO: {len(res)}", "",
             "| Result | Lines |", "| --- | --- |"] + [f"| {k} | {n} |" for k, n in sorted(counts.items())]
    lines += ["", "| Job | Result | Detail | Source |", "| --- | --- | --- | --- |"]
    for j, v in res.items():
        for x in v:
            lines.append(f"| {j} | {x['result']} | {x['detail']} | {x['src'] or ''} |")
    out.write_text("\n".join(lines) + "\n")
    for k, n in sorted(counts.items()):
        print(f"{k:<24} {n}")
    for j, v in res.items():
        for x in v:
            if x["result"] not in ("match", "rate_ok"):
                print(f"{j} {x['result']}: {x['detail']}")
    print(f"report: {out}")


def _kb(s):
    from app.kb.retrieve import Retriever
    from app.privacy import PrivacyGateway
    con = connect_app(s)
    return Retriever(con, PrivacyGateway.from_settings(s))


def cmd_kb_build(s, _a):
    from app.kb.index import build_index
    r = build_index(s)
    print(json.dumps(r, indent=2))
    con = connect_app(s)
    for f in con.execute("SELECT kind, doc_id, detail FROM kb_flag ORDER BY kind, doc_id"):
        print(f"FLAG {f['kind']:<22} {f['doc_id'] or '':<16} {f['detail']}")


def cmd_kb_search(s, a):
    r = _kb(s)
    kinds = (a.kind,) if a.kind else ("procedure", "case")
    for h in r.search(a.query, a.method, a.k, kinds, a.direction, a.include_superseded):
        tag = "CURRENT" if h.kind == "procedure" and h.eligible else ("NOT IN FORCE" if h.kind == "procedure" else "HISTORICAL")
        print(f"{h.score:8.3f} {h.passage_id:<24} {tag:<12} {h.title} s{h.section} p{h.page}")


def cmd_kb_ask(s, a):
    from app.kb.retrieve import answer
    res = answer(_kb(s), a.question, a.direction, settings=s, user=a.user, role=a.role)
    print(f"status: {res['status']}" + (f" - {res['message']}" if res.get("message") else ""))
    if res["guidance"]:
        print("\nCURRENT PROCEDURE:")
    for g in res["guidance"]:
        print(f"  - {g['text']}\n      [{g['source']}] {g.get('link') or ''}")
    for h in res["historical"]:
        print(f"\n{h['label']}\n  {h['case_id']} closed {h['closed']} ({h['direction']}), related {h['related_procedure']}, "
              f"quality {h['quality']}{': ' + h['quality_notes'] if h['quality_notes'] else ''}\n  {h['caution']}")
        print("  " + h["excerpt"].replace("\n", "\n  ") + f"\n  [{h['citation']['passage_id']}] {h.get('link') or ''}")
    for rr in res["review_reasons"]:
        print(f"  REVIEW: {rr}")
    return 0 if res["status"] != "needs_review" else 2


def cmd_kb_serve(s, a):
    from app.kb.access import serve
    serve(s, connect_app(s), port=a.port)


def cmd_trace(s, a):
    print(trace(ROOT, a.file, a.line))


def cmd_review(s, a):
    con = connect_app(s)
    rows = con.execute(
        "SELECT * FROM review_item ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, "
        "kind, src_file, src_line"
    ).fetchall()
    out = s.data_dir / "reports" / "review_report.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Import review report", "", f"Scenario date: {s.scenario_date}", "",
             "| Severity | Kind | Reference | Source | Detail |", "| --- | --- | --- | --- | --- |"]
    for r in rows:
        src = f"{r['src_file']}:{r['src_line']}" if r["src_file"] else ""
        lines.append(f"| {r['severity']} | {r['kind']} | {r['ref'] or ''} | {src} | {r['detail']} |")
    out.write_text("\n".join(lines) + "\n")
    counts = Counter((r["severity"], r["kind"]) for r in rows)
    for (sev, kind), n in sorted(counts.items()):
        print(f"{sev:<8} {kind:<16} {n}")
    print(f"report: {out}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="app.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("import")
    sp = sub.add_parser("search")
    sp.add_argument("term")
    sp.add_argument("--reveal", action="store_true", help="show unmasked personal customer names (staff only)")
    tp = sub.add_parser("trace")
    tp.add_argument("file")
    tp.add_argument("line", type=int)
    sub.add_parser("review")
    sub.add_parser("evidence")
    te = sub.add_parser("trace-evidence")
    te.add_argument("evidence_id", type=int)
    te.add_argument("--reveal", action="store_true", help="unmasked text from the restricted store (staff only)")
    cp = sub.add_parser("compare")
    cp.add_argument("job")
    dg = sub.add_parser("diagnose")
    dg.add_argument("term")
    dg.add_argument("--as-of", help="calculation date (default: scenario date)")
    dg.add_argument("--loaded", help="export loading date, for rolled-cargo storage")
    dg.add_argument("--model", action="store_true", help="add a model summary (needs SUMMARY_MODEL_ENABLED=1)")
    dd = sub.add_parser("dnd")
    dd.add_argument("term")
    dd.add_argument("--as-of")
    dd.add_argument("--loaded")
    sub.add_parser("dnd-check")
    sub.add_parser("kb-build")
    ks = sub.add_parser("kb-search")
    ks.add_argument("query")
    ks.add_argument("--method", choices=["semantic", "keyword"], default="semantic")
    ks.add_argument("--kind", choices=["procedure", "case"])
    ks.add_argument("--direction", choices=["IMPORT", "EXPORT"])
    ks.add_argument("-k", type=int, default=5)
    ks.add_argument("--include-superseded", action="store_true", help="staff audit only; answers never do this")
    ka = sub.add_parser("kb-ask")
    ka.add_argument("question")
    ka.add_argument("--direction", choices=["IMPORT", "EXPORT"])
    ka.add_argument("--user", help="staff id for signed document links")
    ka.add_argument("--role", help="ops / supervisor / admin / sales")
    kv = sub.add_parser("kb-serve")
    kv.add_argument("--port", type=int, default=8090)
    from app.tickets.cli import register
    phase5 = register(sub)
    a = p.parse_args(argv)
    s = load_settings()
    fn = {**phase5, "import": cmd_import, "search": cmd_search, "trace": cmd_trace, "review": cmd_review,
          "evidence": cmd_evidence, "compare": cmd_compare,
          "trace-evidence": cmd_trace_evidence, "diagnose": cmd_diagnose, "dnd": cmd_dnd,
          "dnd-check": cmd_dnd_check, "kb-build": cmd_kb_build, "kb-search": cmd_kb_search,
          "kb-ask": cmd_kb_ask, "kb-serve": cmd_kb_serve}[a.cmd]
    return fn(s, a) or 0


if __name__ == "__main__":
    sys.exit(main())
