"""Deterministic demurrage & detention (D&D) calculation (Phase 3).

All arithmetic is done here, in code, with Decimal. A model never calculates charges
(POL-01 v2 s.2.4).

Rules (TAR-01 v3, REF_carrier_free_time_and_tariff.csv, POL-01 v2):
- Import: combined demurrage + detention, starting on the day of discharge and ending when
  the empty container is returned. Free days = import_combined_free_days.
- Export: empty detention, starting when the empty container is picked up (gate-out) and
  ending when the full container is gated in at the port. Free days = export free days.
- Rolled export port storage: 4 free days from gate-in, then RM30 (20ft) / RM60 (40ft) per day
  (REF note line). The loading date is not in the movement export, so it must be supplied.
- Day count: chargeable days = (end date - start date) in calendar days - free days.
  Equivalently, the start day is day 1 and the end day (return / gate-in) is not charged.
  This convention reproduces every posted DEM/DET line checked (see `reconcile_all`).
- When the container is still out, the calculation runs "as of" the scenario date and
  counts that day as used (end = as_of + 1 day). Such results are marked provisional.
- Tiers are applied in order, per container (TAR-01 s.3.1): a numeric tier covers that many
  chargeable days, 'thereafter' covers the rest. Rates by size: 20 -> 20ft rate, any other
  size (40, 45, 40HC) -> 40ft rate (flagged as an assumption when not 20 or 40).
- Tariff row: the carrier's rows with the latest valid_from on or before the start date.
- Attribution (POL-01 s.2.2-2.3): days caused by a hold = min(chargeable days, hold days
  overlapping the container's dwell); amount = total * days caused / chargeable days.
  Causes are applied in date order and capped at the chargeable days; what is left is
  shown as unresolved.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

TWO = Decimal("0.01")
STORAGE_FREE_DAYS = 4

# POL-01 v2 s.3: who pays, by cause
PAYER = {
    "customs_hs_query": "Consignee",
    "customs_valuation_query": "Consignee",
    "permit_pending": "Consignee",
    "duty_payment": "Consignee",
    "customs_exam": "Consignee (waiver may be requested by a supervisor)",
    "document_mismatch": "Billed to consignee; recoverable from shipper",
    "do_not_released": "Billed to consignee; recoverable from shipper (freight unpaid)",
    "port_congestion": "Claim from carrier or terminal",
    "vessel_delay": "Claim from carrier or terminal",
    "company_haulier": "Company, with supervisor approval",
    "consignee_not_ready": "Consignee",
    "rolled_cargo": "Claim from carrier",
    "empty_shortage": "Claim from carrier",
    "missed_cutoff": "Shipper",
    "vgm_missing": "Shipper",
    "k2_query": "Shipper",
    "export_permit": "Shipper",
}


def _d(s) -> date | None:
    if not s:
        return None
    return s if isinstance(s, date) else date.fromisoformat(str(s)[:10])


def money(x: Decimal) -> Decimal:
    return x.quantize(TWO, rounding=ROUND_HALF_UP)


@dataclass
class Tier:
    days: int | None          # None = thereafter
    rate: Decimal
    src: str


@dataclass
class TierAmount:
    tier: str                 # '1-7' / '8+'
    days: int
    rate: Decimal
    amount: Decimal
    first_date: str | None
    last_date: str | None


@dataclass
class ContainerDnD:
    job_no: str
    cntr_no: str
    size: str | None
    kind: str                 # import_combined / export_detention / export_storage
    carrier_code: str | None
    start: str | None
    end: str | None           # actual end (exclusive) or None
    provisional: bool = False
    free_days: int | None = None
    last_free_date: str | None = None
    first_chargeable_date: str | None = None
    last_chargeable_date: str | None = None
    dwell_days: int | None = None
    chargeable_days: int = 0
    tiers: list[TierAmount] = field(default_factory=list)
    total: Decimal = Decimal("0.00")
    tariff_src: list[str] = field(default_factory=list)
    status: str = "calculated"  # calculated / not_started / no_tariff / needs_input
    notes: list[str] = field(default_factory=list)
    attribution: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        d = dict(self.__dict__)
        d["total"] = str(self.total)
        d["tiers"] = [{**t.__dict__, "rate": str(t.rate), "amount": str(t.amount)} for t in self.tiers]
        return d


# -- tariff selection ---------------------------------------------------------------

def select_tariff(con: sqlite3.Connection, carrier: str | None, on: date) -> tuple[int, int, list[sqlite3.Row]] | None:
    """(import free days, export free days, tier rows) effective on a date, or None."""
    if not carrier:
        return None
    rows = con.execute("SELECT * FROM ref_tariff WHERE carrier_code=? AND valid_from<=? ORDER BY valid_from DESC",
                       (carrier, on.isoformat())).fetchall()
    if not rows:
        return None
    vf = rows[0]["valid_from"]
    rows = [r for r in rows if r["valid_from"] == vf]
    rows.sort(key=lambda r: (r["tier_days"] == "thereafter", int(r["tier_days"]) if r["tier_days"].isdigit() else 0))
    return rows[0]["import_free_days"], rows[0]["export_free_days"], rows


def _tiers_for_size(rows, size: str | None) -> tuple[list[Tier], list[str]]:
    notes = []
    s = (size or "").strip().upper()
    use20 = s.startswith("20")
    if s not in ("20", "40"):
        notes.append(f"size '{size}' not 20/40: {'20ft' if use20 else '40ft'} rate assumed")
    tiers = [Tier(None if r["tier_days"] == "thereafter" else int(r["tier_days"]),
                  Decimal(r["rate_20"] if use20 else r["rate_40"]), f"{r['src_file']}:{r['src_line']}") for r in rows]
    return tiers, notes


def storage_rates(con: sqlite3.Connection) -> tuple[Decimal, Decimal, str] | None:
    """Rolled-export storage rates from the REF note line ('20ft RM30/day, 40ft RM60/day')."""
    for r in con.execute("SELECT * FROM ref_note WHERE text LIKE '%storage%'"):
        m20 = re.search(r"20ft RM(\d+(?:\.\d+)?)", r["text"])
        m40 = re.search(r"40ft RM(\d+(?:\.\d+)?)", r["text"])
        if m20 and m40:
            return Decimal(m20[1]), Decimal(m40[1]), f"{r['src_file']}:{r['src_line']}"
    return None


# -- core calculation ----------------------------------------------------------------

def apply_tiers(chargeable_days: int, tiers: list[Tier], first_chargeable: date | None) -> list[TierAmount]:
    out, left, n_done = [], chargeable_days, 0
    for t in tiers:
        if left <= 0:
            break
        n = left if t.days is None else min(t.days, left)
        fd = first_chargeable + timedelta(days=n_done) if first_chargeable else None
        ld = fd + timedelta(days=n - 1) if fd else None
        label = f"{n_done + 1}+" if t.days is None else f"{n_done + 1}-{n_done + t.days}"
        out.append(TierAmount(label, n, t.rate, money(t.rate * n),
                              fd.isoformat() if fd else None, ld.isoformat() if ld else None))
        left -= n
        n_done += n
    if left > 0:  # no 'thereafter' row: charge remaining days at the last rate, and say so
        raise ValueError("tariff has no 'thereafter' tier")
    return out


def calc_period(start: date, end_excl: date, free_days: int, tiers: list[Tier]) -> dict:
    dwell = (end_excl - start).days
    chargeable = max(0, dwell - free_days)
    first_ch = start + timedelta(days=free_days)
    tier_amounts = apply_tiers(chargeable, tiers, first_ch if chargeable else None)
    return {
        "dwell_days": dwell,
        "chargeable_days": chargeable,
        "last_free_date": (start + timedelta(days=free_days - 1)).isoformat() if free_days else None,
        "first_chargeable_date": first_ch.isoformat(),
        "last_chargeable_date": (end_excl - timedelta(days=1)).isoformat() if chargeable else None,
        "tiers": tier_amounts,
        "total": money(sum((t.amount for t in tier_amounts), Decimal("0"))),
    }


def container_dnd(con: sqlite3.Connection, job: sqlite3.Row, move: sqlite3.Row, as_of: date) -> ContainerDnD:
    imp = job["direction"] == "IMPORT"
    kind = "import_combined" if imp else "export_detention"
    start = _d(move["discharge"] if imp else move["gate_out"])
    end = _d(move["empty_return"] if imp else move["gate_in"])
    r = ContainerDnD(job["job_no"], move["cntr_no"], move["size"], kind, job["carrier_code"],
                     start.isoformat() if start else None, end.isoformat() if end else None)
    if not start:
        r.status = "not_started"
        r.notes.append("no discharge date yet" if imp else "empty not picked up yet")
        return r
    tar = select_tariff(con, job["carrier_code"], start)
    if not tar:
        r.status = "no_tariff"
        r.notes.append(f"no tariff for carrier {job['carrier_code']!r} effective {start}")
        return r
    imp_free, exp_free, rows = tar
    tiers, notes = _tiers_for_size(rows, move["size"])
    r.notes += notes
    r.free_days = imp_free if imp else exp_free
    r.tariff_src = sorted({t.src for t in tiers})
    if end is None:
        r.provisional = True
        end_excl = as_of + timedelta(days=1)
        r.notes.append(f"container still out: provisional, counted to end of {as_of.isoformat()}")
    else:
        end_excl = end
    if end_excl < start:
        r.status = "needs_input"
        r.notes.append("end date before start date: check movement record")
        return r
    p = calc_period(start, end_excl, r.free_days, tiers)
    for k, v in p.items():
        setattr(r, k, v)
    return r


def storage_dnd(con: sqlite3.Connection, job_no: str, cntr_no: str, size: str, gate_in: date,
                loaded: date | None) -> ContainerDnD:
    r = ContainerDnD(job_no, cntr_no, size, "export_storage", None, gate_in.isoformat(),
                     loaded.isoformat() if loaded else None, free_days=STORAGE_FREE_DAYS)
    rates = storage_rates(con)
    if not rates:
        r.status = "no_tariff"
        r.notes.append("no storage rate note in REF tariff")
        return r
    if not loaded:
        r.status = "needs_input"
        r.notes.append("loading date not in the movement export: supply it to calculate storage")
        return r
    rate = rates[0] if str(size).startswith("20") else rates[1]
    r.tariff_src = [rates[2]]
    p = calc_period(gate_in, loaded, STORAGE_FREE_DAYS, [Tier(None, rate, rates[2])])
    for k, v in p.items():
        setattr(r, k, v)
    return r


# -- attribution -----------------------------------------------------------------------

def attribute(c: ContainerDnD, holds: list[dict]) -> list[dict]:
    """Attribute chargeable days to supported hold intervals (POL-01 s.2.2-2.3).

    holds: [{cause, start, end (exclusive, may be None = still open), citations}]
    Returns rows incl. an 'unresolved' row for days no supported cause explains.
    """
    if c.chargeable_days <= 0 or not c.start:
        return []
    dwell_start = _d(c.start)
    dwell_end = _d(c.end) or (_d(c.start) + timedelta(days=c.dwell_days or 0))
    left = c.chargeable_days
    rows = []
    for h in sorted(holds, key=lambda h: h["start"]):
        hs = max(_d(h["start"]), dwell_start)
        he = min(_d(h["end"]) if h.get("end") else dwell_end, dwell_end)
        hold_days = max(0, (he - hs).days)
        days = min(left, hold_days)
        if days <= 0:
            continue
        amount = money(c.total * days / c.chargeable_days)
        rows.append({"cause": h["cause"], "payer": PAYER.get(h["cause"], "Needs staff decision"),
                     "hold_from": hs.isoformat(), "hold_to_excl": he.isoformat(),
                     "hold_days": hold_days, "days": days, "amount": str(amount),
                     "citations": h.get("citations", [])})
        left -= days
    if left > 0:
        assigned = sum(Decimal(r["amount"]) for r in rows)
        rows.append({"cause": "unresolved", "payer": "Needs staff decision", "days": left,
                     "amount": str(money(c.total - assigned)), "citations": []})
    elif rows:  # rounding: make the parts add up to the total exactly
        diff = c.total - sum(Decimal(r["amount"]) for r in rows)
        rows[-1]["amount"] = str(Decimal(rows[-1]["amount"]) + diff)
    c.attribution = rows
    return rows


# -- job level and posted-charge comparison ------------------------------------------

_DAYS = re.compile(r"(\d+)\s*D\b")


def posted_dnd(con: sqlite3.Connection, job_no: str) -> list[dict]:
    out = []
    for r in con.execute("SELECT * FROM charge WHERE job_no=? AND code IN ('DEM','DET','STO','CRD') ORDER BY line_no",
                         (job_no,)):
        m = _DAYS.search(r["description"] or "")
        out.append({"line_no": r["line_no"], "code": r["code"], "description": r["description"],
                    "days": int(m[1]) if m else None, "amount_myr": r["amount_myr"],
                    "src": f"{r['src_file']}:{r['src_line']}"})
    return out


def compare_posted(calcs: list[ContainerDnD], posted: list[dict]) -> list[dict]:
    """Match posted DEM/DET lines to calculated containers by days and amount."""
    open_calc = [c for c in calcs if c.kind != "export_storage" and c.status == "calculated" and c.chargeable_days > 0]
    out = []
    for p in posted:
        if p["code"] not in ("DEM", "DET"):
            continue
        amt = Decimal(p["amount_myr"]) if p["amount_myr"] is not None else None
        exact = next((c for c in open_calc if c.chargeable_days == p["days"] and c.total == amt), None)
        if exact:
            open_calc.remove(exact)
            out.append({"line_no": p["line_no"], "result": "match", "cntr_no": exact.cntr_no,
                        "detail": f"line {p['line_no']} {p['days']}D RM{amt} = {exact.cntr_no} calculated "
                                  f"{exact.chargeable_days}D RM{exact.total}", "src": p["src"]})
            continue
        near = next((c for c in open_calc if c.chargeable_days == p["days"]), None) or (open_calc[0] if open_calc else None)
        if near:
            open_calc.remove(near)
            out.append({"line_no": p["line_no"], "result": "difference", "cntr_no": near.cntr_no,
                        "detail": f"line {p['line_no']} posted {p['days']}D RM{amt} vs {near.cntr_no} calculated "
                                  f"{near.chargeable_days}D RM{near.total}"
                                  + (" (provisional)" if near.provisional else ""), "src": p["src"]})
        else:
            out.append({"line_no": p["line_no"], "result": "posted_not_calculated", "cntr_no": None,
                        "detail": f"line {p['line_no']} posted {p['days']}D RM{amt}: no container with chargeable "
                                  f"days left to match (duplicate line?)", "src": p["src"]})
    for c in open_calc:
        if not c.provisional:
            out.append({"line_no": None, "result": "calculated_not_posted", "cntr_no": c.cntr_no,
                        "detail": f"{c.cntr_no} calculated {c.chargeable_days}D RM{c.total}, no posted line", "src": None})
    return out


def check_storage_posted(con: sqlite3.Connection, job: sqlite3.Row, moves, posted: list[dict]) -> list[dict]:
    """Rate check for posted STO lines: days come from the description (loading date unknown)."""
    rates = storage_rates(con)
    out = []
    sto = [p for p in posted if p["code"] == "STO"]
    if not sto or not rates:
        return out
    sizes = [str(m["size"]) for m in moves]
    for p in sto:
        amt = Decimal(p["amount_myr"])
        ok = [s for s in sizes if p["days"] is not None and
              (rates[0] if s.startswith("20") else rates[1]) * p["days"] == amt]
        out.append({"line_no": p["line_no"], "result": "rate_ok" if ok else "rate_difference",
                    "detail": f"line {p['line_no']} STO {p['days']}D RM{amt}: "
                              + (f"= {p['days']} x rate for {ok[0]}ft" if ok else
                                 f"no container size gives this amount at RM{rates[0]}/RM{rates[1]} per day")
                              + " (storage days not verifiable: loading date not exported)",
                    "src": p["src"]})
    return out


def job_dnd(con: sqlite3.Connection, job_no: str, as_of: date, holds: list[dict] | None = None,
            loaded: date | None = None) -> dict:
    job = con.execute("SELECT * FROM job WHERE job_no=?", (job_no,)).fetchone()
    if not job:
        raise ValueError("unknown job")
    moves = con.execute("SELECT * FROM container_move WHERE job_no=? ORDER BY src_line", (job_no,)).fetchall()
    calcs = [container_dnd(con, job, m, as_of) for m in moves]
    if job["direction"] == "EXPORT" and loaded:
        calcs += [storage_dnd(con, job_no, m["cntr_no"], m["size"], _d(m["gate_in"]), loaded)
                  for m in moves if m["gate_in"]]
    for c in calcs:
        if c.status == "calculated":
            attribute(c, holds or [])
    posted = posted_dnd(con, job_no)
    return {
        "job_no": job_no, "as_of": as_of.isoformat(), "direction": job["direction"],
        "carrier_code": job["carrier_code"],
        "containers": calcs,
        "total": money(sum((c.total for c in calcs), Decimal("0"))),
        "provisional": any(c.provisional for c in calcs),
        "posted": posted,
        "posted_comparison": compare_posted(calcs, posted) + check_storage_posted(con, job, moves, posted),
    }


def reconcile_all(con: sqlite3.Connection, as_of: date) -> dict:
    """Run the calculation for every job with posted D&D and compare with the posted lines."""
    jobs = [r[0] for r in con.execute(
        "SELECT DISTINCT c.job_no FROM charge c JOIN job j USING(job_no) WHERE c.code IN ('DEM','DET','STO') ORDER BY 1")]
    results = {}
    for j in jobs:
        res = job_dnd(con, j, as_of)
        results[j] = res["posted_comparison"]
    return results
