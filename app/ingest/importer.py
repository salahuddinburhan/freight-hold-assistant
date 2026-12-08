"""Import the legacy exports into application storage.

Every stored row keeps its source file and line number. Natural keys
(job no, job+container, job+charge line, form no, permit no, party id) are
upserted, so reimporting the same files never creates duplicates and keeps
existing row identities. Malformed rows are recorded as review items (with a
masked shape of the row, never its personal content) and the import continues.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from app.config import Settings
from app.db import connect_app, connect_restricted
from app.ingest.normalise import (
    container_check_ok,
    normalise_bl,
    normalise_container,
    normalise_job,
    parse_amount,
    parse_date,
)

ENCODING = "cp1252"


def _read_lines(path: Path) -> list[str]:
    return path.read_bytes().decode(ENCODING).splitlines()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def masked_shape(text: str, limit: int = 80) -> str:
    """Shape of a row with letters -> x and digits -> 9, safe to show in reports."""
    s = re.sub(r"[A-Za-z]", "x", text)
    s = re.sub(r"\d", "9", s)
    return s[:limit]


def _iso(raw: str) -> str | None:
    d = parse_date(raw)
    return d.isoformat() if d else None


def _amt(raw: str) -> str | None:
    v = parse_amount(raw)
    return str(v) if v is not None else None


class Importer:
    def __init__(self, settings: Settings):
        self.s = settings
        self.con: sqlite3.Connection = connect_app(settings)
        self.rcon: sqlite3.Connection = connect_restricted(settings)
        self.counts: dict[str, int] = {}

    # -- helpers ---------------------------------------------------------------
    def review(self, kind, severity, src_file, src_line, ref, detail):
        self.con.execute(
            "INSERT OR IGNORE INTO review_item(kind,severity,src_file,src_line,ref,detail) "
            "VALUES (?,?,?,?,?,?)",
            (kind, severity, src_file, src_line, ref, detail),
        )

    def bump(self, key, n=1):
        self.counts[key] = self.counts.get(key, 0) + n

    def _rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.s.exports_dir.parent))
        except ValueError:
            return path.name

    # -- legacy reports ----------------------------------------------------------
    JOB_ROW = re.compile(
        r"^(?P<job>\S+)\s+(?P<t>[EI])\s(?P<name>.*?)\s*(?P<bl>\b[A-Z]{4}\d{6,}\b)\s+(?P<vessel>.*?)\s+"
        r"(?P<date>\d{2}\.\d{2}\.\d{2,4})\s+(?P<stat>[A-Z]{3})\s*$"
    )

    def import_job_list(self, path: Path):
        """Fixed-width report. The printed header is not aligned with the data and a
        full 22-character name runs straight into the B/L, so rows are matched by
        pattern (B/L shape, trailing date and status) rather than by column."""
        f = self._rel(path)
        for ln, line in enumerate(_read_lines(path), 1):
            if not re.match(r"^\s*(EX|IM)\S*\s", line):
                continue  # page header, column header, rule, subtotal, total, blank
            job = normalise_job(line.split()[0])
            m = self.JOB_ROW.match(line.strip())
            try:
                if not job or not m:
                    raise ValueError("unreadable job row")
                if m["t"] != job[0]:
                    self.review("check_failed", "warning", f, ln, job, f"direction flag {m['t']} does not match job prefix")
                eta = _iso(m["date"])
            except ValueError as e:
                self.review("malformed_row", "error", f, ln, job, f"{e}: {masked_shape(line)}")
                self.bump("jobs_malformed")
                continue
            self.con.execute(
                """INSERT INTO job(job_no,direction,customer_name,bl_raw,bl_no,vessel,eta_etd,status,src_file,src_line)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(job_no) DO UPDATE SET direction=excluded.direction,
                     customer_name=excluded.customer_name, bl_raw=excluded.bl_raw, bl_no=excluded.bl_no,
                     vessel=excluded.vessel, eta_etd=excluded.eta_etd, status=excluded.status,
                     src_file=excluded.src_file, src_line=excluded.src_line""",
                (job, "IMPORT" if job.startswith("IM") else "EXPORT", m["name"].strip(), m["bl"],
                 normalise_bl(m["bl"]), m["vessel"].strip(), eta, m["stat"], f, ln),
            )
            self.bump("jobs")

    def import_container_list(self, path: Path):
        f = self._rel(path)
        for ln, line in enumerate(_read_lines(path), 1):
            p = line.split(";")
            if not line.strip() or line.startswith(("CONTAINER MOVEMENT", "JOB;", "-- page")):
                continue
            job = normalise_job(p[0]) if p else None
            if len(p) != 9 or not job:
                self.review("malformed_row", "error", f, ln, job, f"expected 9 fields: {masked_shape(line)}")
                self.bump("moves_malformed")
                continue
            cntr = normalise_container(p[1])
            if not cntr:
                self.review("malformed_row", "error", f, ln, job, f"bad container number: {masked_shape(p[1])}")
                self.bump("moves_malformed")
                continue
            try:
                dates = [_iso(x) for x in p[5:9]]
            except ValueError as e:
                self.review("malformed_row", "error", f, ln, job, str(e))
                self.bump("moves_malformed")
                continue
            ok = container_check_ok(cntr)
            if not ok:
                self.review("check_failed", "warning", f, ln, cntr, "container check digit (ISO 6346) does not match")
            self.con.execute(
                """INSERT INTO container_move(job_no,cntr_raw,cntr_no,check_ok,size,type,seal,
                     discharge,gate_out,gate_in,empty_return,src_file,src_line)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(job_no,cntr_no) DO UPDATE SET cntr_raw=excluded.cntr_raw,
                     check_ok=excluded.check_ok, size=excluded.size, type=excluded.type, seal=excluded.seal,
                     discharge=excluded.discharge, gate_out=excluded.gate_out, gate_in=excluded.gate_in,
                     empty_return=excluded.empty_return, src_file=excluded.src_file, src_line=excluded.src_line""",
                (job, p[1].strip(), cntr, int(ok), p[2].strip(), p[3].strip(), p[4].strip(), *dates, f, ln),
            )
            self.bump("container_moves")

    def import_charges(self, path: Path):
        f = self._rel(path)
        for ln, line in enumerate(_read_lines(path), 1):
            p = line.split(";")
            if not line.strip() or line.startswith("JOB;"):
                continue
            if p[0].startswith("TOTAL"):
                job = normalise_job(p[0][5:])
                try:
                    total = _amt(p[5]) if len(p) > 5 else None
                except ValueError:
                    total = None
                if job and total is not None:
                    self.con.execute(
                        """INSERT INTO charge_total(job_no,reported_total,src_file,src_line) VALUES (?,?,?,?)
                           ON CONFLICT(job_no) DO UPDATE SET reported_total=excluded.reported_total,
                             src_file=excluded.src_file, src_line=excluded.src_line""",
                        (job, total, f, ln),
                    )
                else:
                    self.review("malformed_row", "warning", f, ln, job, f"unreadable total row: {masked_shape(line)}")
                continue
            job = normalise_job(p[0]) if p else None
            try:
                if len(p) != 9 or not job:
                    raise ValueError("expected 9 fields with a job number")
                line_no = int(p[1])
                amount = parse_amount(p[5])
                rate = parse_amount(p[6]) or Decimal(1)
                posted = _iso(p[8])
                if amount is None:
                    raise ValueError("missing amount")
            except ValueError as e:
                self.review("malformed_row", "error", f, ln, job, f"{e}: {masked_shape(line)}")
                self.bump("charges_malformed")
                continue
            self.con.execute(
                """INSERT INTO charge(job_no,line_no,code,description,currency,amount,rate,amount_myr,invoice,posted,
                     src_file,src_line) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(job_no,line_no) DO UPDATE SET code=excluded.code, description=excluded.description,
                     currency=excluded.currency, amount=excluded.amount, rate=excluded.rate,
                     amount_myr=excluded.amount_myr, invoice=excluded.invoice, posted=excluded.posted, src_file=excluded.src_file,
                     src_line=excluded.src_line""",
                (job, line_no, p[2].strip(), p[3].strip(), p[4].strip(), str(amount), str(rate),
                 str((amount * rate).quantize(Decimal("0.01"))), p[7].strip(), posted, f, ln),
            )
            self.bump("charges")

    # -- SE16 table downloads ----------------------------------------------------
    def _se16_rows(self, path: Path, expected_header: list[str]):
        f = self._rel(path)
        header_seen = False
        for ln, line in enumerate(_read_lines(path), 1):
            if "\t" not in line:
                continue  # title lines ("Data Browser: ...", "Number of hits")
            p = [x.strip() for x in line.split("\t")]
            if p[: len(expected_header)] == expected_header:
                header_seen = True
                continue
            if not header_seen:
                continue
            if len(p) != len(expected_header):
                self.review("malformed_row", "error", f, ln, normalise_job(p[0]) or None,
                            f"expected {len(expected_header)} fields: {masked_shape(line)}")
                continue
            yield f, ln, p

    def import_cusref(self, path: Path):
        hdr = ["JOBNO", "FORMTYPE", "FORMNO", "SUBMITDT", "CUSSTATUS", "APPRDT", "HSCODE", "CIFMYR", "DUTYMYR"]
        for f, ln, p in self._se16_rows(path, hdr):
            job = normalise_job(p[0])
            try:
                if not job or not p[2]:
                    raise ValueError("missing job or form number")
                vals = (p[2].upper(), job, p[1], _iso(p[3]), p[4], _iso(p[5]), p[6], _amt(p[7]), _amt(p[8]))
            except ValueError as e:
                self.review("malformed_row", "error", f, ln, job, f"{e}: {masked_shape(chr(9).join(p))}")
                continue
            self.con.execute(
                """INSERT INTO customs_decl(form_no,job_no,form_type,submit_date,status,approval_date,hs_code,
                     cif_myr,duty_myr,src_file,src_line) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(form_no) DO UPDATE SET job_no=excluded.job_no, form_type=excluded.form_type,
                     submit_date=excluded.submit_date, status=excluded.status, approval_date=excluded.approval_date,
                     hs_code=excluded.hs_code, cif_myr=excluded.cif_myr, duty_myr=excluded.duty_myr,
                     src_file=excluded.src_file, src_line=excluded.src_line""",
                (*vals, f, ln),
            )
            self.bump("customs_decls")

    def import_prmmst(self, path: Path):
        hdr = ["JOBNO", "PRMTYPE", "PRMNO", "APPLDT", "APPRDT", "STATUS"]
        for f, ln, p in self._se16_rows(path, hdr):
            job = normalise_job(p[0])
            try:
                if not job or not p[2]:
                    raise ValueError("missing job or permit number")
                vals = (p[2].upper(), job, p[1], _iso(p[3]), _iso(p[4]), p[5])
            except ValueError as e:
                self.review("malformed_row", "error", f, ln, job, f"{e}: {masked_shape(chr(9).join(p))}")
                continue
            self.con.execute(
                """INSERT INTO permit(permit_no,job_no,permit_type,applied_date,approval_date,status,src_file,src_line)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(permit_no) DO UPDATE SET job_no=excluded.job_no, permit_type=excluded.permit_type,
                     applied_date=excluded.applied_date, approval_date=excluded.approval_date,
                     status=excluded.status, src_file=excluded.src_file, src_line=excluded.src_line""",
                (*vals, f, ln),
            )
            self.bump("permits")

    def import_ptymst(self, path: Path):
        """Party master: company-level fields to app.db, personal fields to the restricted store."""
        hdr = ["PARTYID", "NAME", "PTYPE", "COUNTRY", "ADDR", "REGNO", "NRIC", "CONTACT", "PHONE", "EMAIL"]
        for f, ln, p in self._se16_rows(path, hdr):
            pid = p[0].upper()
            if not re.fullmatch(r"P\d+", pid):
                self.review("malformed_row", "error", f, ln, None, f"bad party id: {masked_shape(pid)}")
                continue
            self.con.execute(
                """INSERT INTO party(party_id,name,party_type,country,name_personal,src_file,src_line)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(party_id) DO UPDATE SET name=excluded.name, party_type=excluded.party_type,
                     country=excluded.country, name_personal=excluded.name_personal,
                     src_file=excluded.src_file, src_line=excluded.src_line""",
                (pid, p[1], p[2], p[3], int(name_looks_personal(p[1], p[6])), f, ln),
            )
            self.rcon.execute(
                """INSERT INTO party_contact(party_id,address,reg_no,nric,contact_name,phone,email,src_file,src_line)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(party_id) DO UPDATE SET address=excluded.address, reg_no=excluded.reg_no,
                     nric=excluded.nric, contact_name=excluded.contact_name, phone=excluded.phone,
                     email=excluded.email, src_file=excluded.src_file, src_line=excluded.src_line""",
                (pid, p[4], p[5], p[6], p[7], p[8], p[9], f, ln),
            )
            self.bump("parties")

    # -- company file: Telegram mapping (restricted) -------------------------------
    def import_telegram_contacts(self, path: Path):
        f = self._rel(path)
        text = path.read_bytes().decode("utf-8-sig", errors="replace")
        for ln, row in enumerate(csv.reader(io.StringIO(text)), 1):
            if ln == 1 or not row:
                continue
            if len(row) != 5 or not row[0].strip().lstrip("-").isdigit():
                self.review("malformed_row", "error", f, ln, None, "unreadable Telegram mapping row")
                continue
            self.rcon.execute(
                """INSERT INTO telegram_link(chat_id,party_id,company,contact_name,phone,src_file,src_line)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(chat_id) DO UPDATE SET party_id=excluded.party_id, company=excluded.company,
                     contact_name=excluded.contact_name, phone=excluded.phone,
                     src_file=excluded.src_file, src_line=excluded.src_line""",
                (row[0].strip(), row[1].strip().upper(), *[x.strip() for x in row[2:]], f, ln),
            )
            self.bump("telegram_links")

    # -- reference CSVs ------------------------------------------------------------
    def _csv(self, path: Path):
        f = self._rel(path)
        text = path.read_bytes().decode(ENCODING)
        rows = list(csv.reader(io.StringIO(text)))
        header = rows[0] if rows else []
        for ln, row in enumerate(rows[1:], 2):
            if not any(c.strip() for c in row):
                continue
            if len(row) != len(header):
                if len(row) == 1:  # free-text note under the table
                    self.con.execute(
                        "INSERT OR REPLACE INTO ref_note(src_file,src_line,text) VALUES (?,?,?)", (f, ln, row[0].strip())
                    )
                    continue
                self.review("malformed_row", "error", f, ln, None, f"expected {len(header)} fields")
                continue
            yield f, ln, dict(zip(header, (c.strip() for c in row)))

    def import_refs(self):
        d = self.s.exports_dir
        for f, ln, r in self._csv(d / "REF_carrier_free_time_and_tariff.csv"):
            self.con.execute(
                "INSERT OR REPLACE INTO ref_tariff VALUES (?,?,?,?,?,?,?,?,?,?)",
                (r["carrier_code"], r["carrier"], int(r["import_combined_free_days"]),
                 int(r["export_empty_detention_free_days"]), r["tier_days"], r["rate_20ft_RM_per_day"],
                 r["rate_40ft_RM_per_day"], r["valid_from"], f, ln),
            )
            self.bump("ref_tariff")
        for f, ln, r in self._csv(d / "REF_hs_codes_and_permits.csv"):
            self.con.execute(
                "INSERT OR REPLACE INTO ref_hs_code VALUES (?,?,?,?,?,?)",
                (r["hs_code"], r["direction"], r["description"], r["permit_or_approval_needed"] or None, f, ln),
            )
            self.bump("ref_hs_codes")
        for f, ln, r in self._csv(d / "REF_terminals.csv"):
            self.con.execute("INSERT OR REPLACE INTO ref_terminal VALUES (?,?,?,?)", (r["code"], r["terminal"], f, ln))
            self.bump("ref_terminals")

    # -- orchestration -------------------------------------------------------------
    def run(self) -> dict:
        from app.linking import link_and_check

        started = datetime.now().isoformat(timespec="seconds")
        cur = self.con.execute("INSERT INTO import_run(started_at) VALUES (?)", (started,))
        run_id = cur.lastrowid
        # review items describe the current state of the data, so rebuild them each run
        self.con.execute("DELETE FROM review_item")
        d = self.s.exports_dir
        steps = [
            (d / "LEGACY_JOB_LIST.txt", self.import_job_list),
            (d / "LEGACY_CONTAINER_LIST.csv", self.import_container_list),
            (d / "LEGACY_CHARGES.csv", self.import_charges),
            (d / "SE16_CUSREF.txt", self.import_cusref),
            (d / "SE16_PRMMST.txt", self.import_prmmst),
            (d / "SE16_PTYMST.txt", self.import_ptymst),
            (self.s.company_dir / "telegram_contacts.csv", self.import_telegram_contacts),
        ]
        for path, fn in steps:
            if not path.exists():
                self.review("malformed_row", "error", self._rel(path), None, None, "source file missing")
                continue
            fn(path)
            self.con.execute(
                "INSERT INTO source_file(file,sha256,last_run_id) VALUES (?,?,?) "
                "ON CONFLICT(file) DO UPDATE SET sha256=excluded.sha256, last_run_id=excluded.last_run_id",
                (self._rel(path), _sha256(path), run_id),
            )
        self.import_refs()
        link_and_check(self.con, self.s)
        known = {r[0] for r in self.con.execute("SELECT party_id FROM party")}
        for r in self.rcon.execute("SELECT chat_id, party_id, src_file, src_line FROM telegram_link"):
            if r["party_id"] not in known:
                self.review("unresolved_link", "error", r["src_file"], r["src_line"], r["party_id"],
                            "Telegram chat mapped to a party that is not in the party master")
        summary = dict(self.counts)
        summary["review_items"] = self.con.execute("SELECT COUNT(*) FROM review_item").fetchone()[0]
        self.con.execute(
            "UPDATE import_run SET finished_at=?, summary=? WHERE run_id=?",
            (datetime.now().isoformat(timespec="seconds"), json.dumps(summary), run_id),
        )
        self.con.commit()
        self.rcon.commit()
        return summary


_COMPANY_MARKERS = re.compile(
    r"\b(SDN|BHD|BERHAD|LTD|LIMITED|LLC|INC|GMBH|CO\b|CORP|PTE|PVT|PLC|AB|KK|PTY|PT|CV|JSC|TBK|S\.?A\.?|AG|"
    r"SRL|SPA|BV|NV|OY|AS|"
    r"TRADING|INDUSTRIES|LOGISTICS|MANUFACTURING|INTERNATIONAL)\b",
    re.I,
)


def name_looks_personal(name: str, nric: str = "") -> bool:
    """A sole proprietor ('X Enterprise', owner NRIC on file) carries a person's name."""
    if nric.strip():
        return True
    return not _COMPANY_MARKERS.search(name or "")


def run_import(settings: Settings) -> dict:
    return Importer(settings).run()
