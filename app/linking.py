"""Cross-source linking and consistency checks run after every import.

Links: job -> party (customer), job -> carrier (B/L prefix), and checks that
movements, charges, customs declarations and permits point at known jobs.
Anything that cannot be resolved safely becomes a review item for staff.
"""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from decimal import Decimal


def _key(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").upper()).strip()


def resolve_parties(con: sqlite3.Connection):
    parties = [(r["party_id"], _key(r["name"])) for r in con.execute("SELECT party_id, name FROM party")]
    for job in con.execute("SELECT job_no, customer_name, src_file, src_line FROM job").fetchall():
        printed = _key(job["customer_name"])
        # the job list truncates names, so match on prefix
        cands = [pid for pid, name in parties if printed and name.startswith(printed)]
        if len(cands) == 1:
            con.execute("UPDATE job SET party_id=? WHERE job_no=?", (cands[0], job["job_no"]))
            continue
        con.execute("UPDATE job SET party_id=NULL WHERE job_no=?", (job["job_no"],))
        if not cands:
            detail = "customer name does not match any party in the party master"
            kind = "unresolved_link"
        else:
            detail = f"customer name matches several parties: {', '.join(sorted(cands))}"
            kind = "ambiguous_match"
        _review(con, kind, "warning", job["src_file"], job["src_line"], job["job_no"], detail)


def resolve_carriers(con: sqlite3.Connection):
    known = {r[0] for r in con.execute("SELECT DISTINCT carrier_code FROM ref_tariff")}
    for job in con.execute("SELECT job_no, bl_no, src_file, src_line FROM job").fetchall():
        prefix = (job["bl_no"] or "")[:4]
        code = prefix if prefix in known else None
        con.execute("UPDATE job SET carrier_code=? WHERE job_no=?", (code, job["job_no"]))
        if not code:
            _review(con, "unresolved_link", "warning", job["src_file"], job["src_line"], job["job_no"],
                    "B/L prefix does not match a carrier in the free-time tariff")


def check_orphans(con: sqlite3.Connection):
    for table, ref_col in [("container_move", "cntr_no"), ("charge", "job_no"),
                           ("customs_decl", "form_no"), ("permit", "permit_no")]:
        rows = con.execute(
            f"SELECT t.job_no, t.{ref_col} AS ref, t.src_file, t.src_line FROM {table} t "
            f"LEFT JOIN job j ON j.job_no=t.job_no WHERE j.job_no IS NULL"
        ).fetchall()
        for r in rows:
            _review(con, "unresolved_link", "error", r["src_file"], r["src_line"], r["ref"],
                    f"{table} row refers to job {r['job_no']}, which is not in the job list")

    for r in con.execute(
        "SELECT j.job_no, j.status, j.src_file, j.src_line FROM job j "
        "LEFT JOIN container_move m ON m.job_no=j.job_no WHERE m.job_no IS NULL"
    ):
        _review(con, "unresolved_link", "info", r["src_file"], r["src_line"], r["job_no"],
                f"job (status {r['status']}) has no container movement rows")

    # K1 is an import declaration, K2 an export declaration
    for r in con.execute(
        "SELECT c.form_no, c.form_type, j.direction, c.src_file, c.src_line FROM customs_decl c "
        "JOIN job j ON j.job_no=c.job_no"
    ):
        expected = {"IMPORT": "K1", "EXPORT": "K2"}[r["direction"]]
        if r["form_type"] != expected:
            _review(con, "check_failed", "warning", r["src_file"], r["src_line"], r["form_no"],
                    f"{r['form_type']} declaration on an {r['direction'].lower()} job (expected {expected})")


def check_duplicates(con: sqlite3.Connection, scenario_date: str):
    # the same container on several jobs (boxes are reused): fine, but lookups must pick by date
    for r in con.execute(
        "SELECT cntr_no, GROUP_CONCAT(job_no, ', ') AS jobs, COUNT(*) AS n FROM container_move "
        "GROUP BY cntr_no HAVING n > 1"
    ):
        _review(con, "ambiguous_match", "info", None, None, r["cntr_no"],
                f"container appears on {r['n']} jobs ({r['jobs']}); lookups choose by movement dates")
    for r in con.execute(
        "SELECT bl_no, GROUP_CONCAT(job_no, ', ') AS jobs, COUNT(*) AS n FROM job GROUP BY bl_no HAVING n > 1"
    ):
        _review(con, "ambiguous_match", "warning", None, None, r["bl_no"],
                f"B/L number appears on {r['n']} jobs ({r['jobs']})")


def check_charge_totals(con: sqlite3.Connection):
    """The report TOTAL line is in MYR: sum of amount x exchange rate."""
    sums: dict[str, Decimal] = defaultdict(Decimal)
    for r in con.execute("SELECT job_no, amount_myr FROM charge"):
        sums[r["job_no"]] += Decimal(r["amount_myr"])
    for r in con.execute("SELECT job_no, reported_total, src_file, src_line FROM charge_total"):
        computed = sums.get(r["job_no"], Decimal(0))
        reported = Decimal(r["reported_total"])
        if abs(computed - reported) > Decimal("0.05"):
            _review(con, "check_failed", "warning", r["src_file"], r["src_line"], r["job_no"],
                    f"charge lines sum to MYR {computed}, report total says MYR {reported}")


def _review(con, kind, severity, src_file, src_line, ref, detail):
    con.execute(
        "INSERT OR IGNORE INTO review_item(kind,severity,src_file,src_line,ref,detail) VALUES (?,?,?,?,?,?)",
        (kind, severity, src_file, src_line, ref, detail),
    )


def link_and_check(con: sqlite3.Connection, settings) -> None:
    resolve_parties(con)
    resolve_carriers(con)
    check_orphans(con)
    check_duplicates(con, settings.scenario_date.isoformat())
    check_charge_totals(con)
