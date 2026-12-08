"""Phase 8: time-saved table from a timed staff walkthrough.

Reads `ticket_audit` from the walkthrough data dir (DATA_DIR) and the triage seconds recorded by
`tests.eval_phase8` (final_v2 report), and writes data/reports/phase8_timing.md/.json in the repo.

Measured: intake -> triage, review_open -> approve (staff step, operated in the staff web app),
approve -> send_sent (dispatcher), triage compute seconds. Audit timestamps have 1 s resolution.
Estimated (stated assumptions, no time study exists): the manual baseline per step, and the human
reading/checking time that an agent-operated review does not represent.

Usage: DATA_DIR=<walk>/data .venv/bin/python -m tests.time_phase8 [--exclude-gap 144]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics as st
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPORTS = ROOT / "data" / "reports"

# Manual baseline, minutes per customer question (ESTIMATE; see the Phase 8 note for reasons).
BASELINE_DRAFT = [
    ("Read message, identify customer and job in legacy screens", 3.0),
    ("Search e-mails (job, B/L, container) and Ops tracker for the hold", 8.0),
    ("Compare B/L, invoice and packing list for discrepancies", 5.0),
    ("Calculate D&D per container across tariff tiers", 6.0),
    ("Find the current SOP and what may be told to the customer", 3.0),
    ("Write the reply", 4.0),
    ("Supervisor check and approval", 2.0),
    ("Send on Telegram", 1.0),
]
BASELINE_MANUAL = [
    ("Read message, check sender against the customer's shipments", 3.0),
    ("Write a holding / refusal reply", 2.0),
    ("Supervisor check and approval", 1.0),
    ("Send on Telegram", 1.0),
]
# Human time an agent-operated review does not show (ESTIMATE): reading the draft and opening the
# cited evidence, extra time per edit, writing a manual reply that needs a lookup.
HUMAN_READ_DRAFT = 3.0
HUMAN_EDIT = 2.0
HUMAN_MANUAL_TEMPLATE = 1.5
HUMAN_MANUAL_WRITTEN = 8.0  # e.g. a D&D explanation written by hand (the manual page shows no D&D)


def ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def load(data_dir: Path, ids: list[int] | None):
    con = sqlite3.connect(data_dir / "app.db")
    q = "SELECT ticket_id, actor, action, ts, to_status, version FROM ticket_audit"
    rows = con.execute(q + " ORDER BY ticket_id, audit_id").fetchall()
    out: dict[int, dict] = {}
    for tid, actor, action, t, to, ver in rows:
        if ids and tid not in ids:
            continue
        d = out.setdefault(tid, {"events": []})
        d["events"].append((action, ts(t), to, ver))
    return out


def summarise(tid, d):
    ev = d["events"]
    first = {}
    for a, t, to, ver in ev:
        first.setdefault(a, (t, to, ver))
    triage_to = first.get("triage", (None, None, None))[1]
    kind = "draft" if triage_to == "PENDING_REVIEW" else "manual"
    actions = {a for a, *_ in ev}
    if kind == "draft":
        sub = "draft edited" if "staff_edit" in actions else "draft as-is"
    else:
        sub = "manual written" if "staff_manual" in actions else "manual template"
    def gap(a, b):
        if a in first and b in first:
            return (first[b][0] - first[a][0]).total_seconds()
        return None
    # the step before approval (edit/template/manual) is part of the review span
    return {"ticket": tid, "kind": kind, "sub": sub,
            "intake_to_triage_s": gap("intake", "triage"),
            "review_s": gap("review_open", "approve"),
            "act_to_approve_s": gap(next((a for a in ("staff_edit", "staff_manual", "template") if a in first), "review_open"), "approve"),
            "approve_to_sent_s": gap("approve", "send_sent")}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", default="136-147")
    ap.add_argument("--exclude-gap", default="144,147",
                    help="tickets whose review span contains an operator interruption (lost approve click, session break); "
                         "their span is replaced by the median of the same path's other tickets")
    ap.add_argument("--eval-report", default=str(REPORTS / "phase8_eval_final_v2.json"))
    a = ap.parse_args(argv)
    lo, hi = (int(x) for x in a.ids.split("-"))
    ids = list(range(lo, hi + 1))
    gaps = {int(x) for x in a.exclude_gap.split(",") if x}
    data_dir = Path(os.environ["DATA_DIR"])
    rows = [summarise(t, d) for t, d in sorted(load(data_dir, ids).items())]
    for r in rows:
        r["review_s_used"] = r["review_s"]
    for r in rows:
        if r["ticket"] in gaps:
            peers = [x["review_s"] for x in rows if x["sub"] == r["sub"] and x["ticket"] not in gaps]
            r["review_s_used"] = st.median(peers) if peers else r["review_s"]
            r["note"] = f"operator interruption; raw {r['review_s']:g} s replaced by path median"
    ev = json.loads(Path(a.eval_report).read_text())
    triage_secs = [m.get("secs_triage") for m in ev["messages"]["rows"]]
    triage_secs = [float(x) for x in triage_secs if x is not None]

    def mean(xs):
        xs = [x for x in xs if x is not None]
        return round(st.mean(xs), 1) if xs else None
    groups = {}
    for r in rows:
        groups.setdefault(r["sub"], []).append(r)
    base_d = sum(m for _, m in BASELINE_DRAFT)
    base_m = sum(m for _, m in BASELINE_MANUAL)
    table = []
    for sub, rs in sorted(groups.items()):
        n = len(rs)
        review_min = mean([r["review_s_used"] for r in rs]) / 60
        sys_min = (mean([r["intake_to_triage_s"] for r in rs]) or 0) / 60
        human = {"draft as-is": HUMAN_READ_DRAFT, "draft edited": HUMAN_READ_DRAFT + HUMAN_EDIT,
                 "manual template": HUMAN_MANUAL_TEMPLATE, "manual written": HUMAN_MANUAL_WRITTEN}[sub]
        base = base_d if sub.startswith("draft") or sub == "manual written" else base_m
        measured_total = sys_min + review_min
        adjusted_total = sys_min + max(review_min, human)
        table.append({"group": sub, "n": n, "baseline_min": base, "system_min": round(sys_min, 3),
                      "review_measured_min": round(review_min, 2), "review_human_est_min": human,
                      "total_measured_min": round(measured_total, 2), "total_adjusted_min": round(adjusted_total, 2),
                      "saved_adjusted_min": round(base - adjusted_total, 2),
                      "saved_adjusted_pct": round(100 * (base - adjusted_total) / base, 1)})
    n_all = sum(t["n"] for t in table)
    tot_base = sum(t["baseline_min"] * t["n"] for t in table)
    tot_meas = sum(t["total_measured_min"] * t["n"] for t in table)
    tot_adj = sum(t["total_adjusted_min"] * t["n"] for t in table)
    totals = {"n": n_all, "baseline_min": round(tot_base, 1), "measured_min": round(tot_meas, 1),
              "adjusted_min": round(tot_adj, 1), "saved_adjusted_min": round(tot_base - tot_adj, 1),
              "saved_adjusted_pct": round(100 * (tot_base - tot_adj) / tot_base, 1),
              "saved_measured_pct": round(100 * (tot_base - tot_meas) / tot_base, 1)}
    out = {"generated": datetime.now().isoformat(timespec="seconds"), "rows": rows, "groups": table,
           "totals": totals, "triage_secs": {"n": len(triage_secs), "mean": round(st.mean(triage_secs), 3) if triage_secs else None,
                                             "max": max(triage_secs) if triage_secs else None},
           "baseline_draft": BASELINE_DRAFT, "baseline_manual": BASELINE_MANUAL}
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / "phase8_timing.json").write_text(json.dumps(out, indent=1, default=str))
    L = ["# Phase 8 timed walkthrough", "",
         "Measured from `ticket_audit` (1 s resolution). Review was operated in the staff web app by an agent, "
         "so the review span shows the mechanics of the flow, not human reading time; the adjusted column adds "
         "an estimated human time where it is larger.", "",
         "| Ticket | Path | intake→triage s | review_open→approve s | approve→sent s | note |", "|---|---|---|---|---|---|"]
    for r in rows:
        L.append(f"| {r['ticket']} | {r['sub']} | {r['intake_to_triage_s']} | {r['review_s_used']} | {r['approve_to_sent_s']} | {r.get('note','')} |")
    L += ["", "| Group | n | Baseline min (est.) | System min (meas.) | Review min (meas.) | Review min (human est.) | Total meas. | Total adjusted | Saved adj. | Saved % |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for t in table:
        L.append(f"| {t['group']} | {t['n']} | {t['baseline_min']} | {t['system_min']} | {t['review_measured_min']} | {t['review_human_est_min']} | "
                 f"{t['total_measured_min']} | {t['total_adjusted_min']} | {t['saved_adjusted_min']} | {t['saved_adjusted_pct']} |")
    L += ["", f"Totals: {totals}", f"Triage compute seconds (eval run): {out['triage_secs']}"]
    (REPORTS / "phase8_timing.md").write_text("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
