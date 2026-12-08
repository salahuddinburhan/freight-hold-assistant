"""Document catalog: procedure register + closed-case index -> rows with version eligibility.

Eligibility (procedures): for each document code, the version in force on the scenario date is
the highest version whose effective date is on or before that date and whose register status
is Current or Superseded (a later Superseded entry can only be explained by a newer version).
Nothing is guessed: register contradictions, missing PDFs, PDFs whose printed header disagrees
with the register, and codes with no version in force are recorded as review flags.
A missing PDF is never eligible.
"""
from __future__ import annotations

import csv
import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import pymupdf

REGISTER = "procedures/PROCEDURE_REGISTER.csv"
CASE_INDEX = "closed_cases/CASE_INDEX.csv"
USABLE_STATUS = {"CURRENT", "SUPERSEDED"}


@dataclass
class CatalogDoc:
    doc_id: str
    kind: str  # procedure / case
    doc_code: str
    file: str  # relative to company_files/
    src_file: str
    src_line: int
    version: int | None = None
    title: str | None = None
    effective_date: str | None = None  # ISO
    status: str | None = None
    sha256: str | None = None
    pages: int | None = None
    eligible: bool = False
    direction: str | None = None
    job_no: str | None = None
    carrier: str | None = None


@dataclass
class Catalog:
    docs: list[CatalogDoc] = field(default_factory=list)
    flags: list[tuple[str, str | None, str]] = field(default_factory=list)  # (kind, doc_id, detail)
    content_hash: str = ""  # files + register + index

    def flag(self, kind: str, doc_id: str | None, detail: str):
        self.flags.append((kind, doc_id, detail))

    @property
    def version(self) -> str:
        """Changes when content or the set of eligible versions changes (cache key)."""
        elig = ",".join(sorted(d.doc_id for d in self.docs if d.eligible))
        return hashlib.sha256(f"{self.content_hash}|{elig}".encode()).hexdigest()[:16]


def _dmy(s: str) -> str | None:
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.strip(), fmt).date().isoformat()
        except ValueError:
            pass
    return None


def _direction(code: str) -> str | None:
    return "IMPORT" if code.startswith("SOP-IMP") else "EXPORT" if code.startswith("SOP-EXP") else None


_HEADER = re.compile(r"Document (\S+), version (\d+)\. Effective (\d{2}/\d{2}/\d{4})\. Status: (\w+)")


def build_catalog(company_dir: Path, scenario_date: date) -> Catalog:
    cat = Catalog()
    h = hashlib.sha256()
    reg_path = company_dir / REGISTER
    by_code: dict[str, list[CatalogDoc]] = {}
    with reg_path.open(encoding="utf-8-sig", newline="") as f:
        h.update(reg_path.read_bytes())
        for line, row in enumerate(csv.DictReader(f), 2):
            code = row["doc_code"].strip()
            try:
                ver = int(row["version"])
            except ValueError:
                cat.flag("malformed_register_row", None, f"{REGISTER}:{line} version {row['version']!r}")
                continue
            eff = _dmy(row["effective_date"])
            d = CatalogDoc(f"{code}_v{ver}", "procedure", code, f"procedures/{row['file'].strip()}", REGISTER, line,
                           version=ver, title=row["title"].strip(), effective_date=eff,
                           status=row["status"].strip(), direction=_direction(code))
            if not eff:
                cat.flag("malformed_register_row", d.doc_id, f"{REGISTER}:{line} effective date {row['effective_date']!r}")
            if any(x.doc_id == d.doc_id for x in by_code.get(code, [])):
                cat.flag("contradictory_register", d.doc_id, f"{REGISTER}:{line} repeats {code} version {ver}")
                continue
            by_code.setdefault(code, []).append(d)
            cat.docs.append(d)

    for d in cat.docs:  # files: presence, hash, printed header vs register
        p = company_dir / d.file
        if not p.exists():
            cat.flag("missing_pdf", d.doc_id, f"{d.file} listed in {d.src_file}:{d.src_line} is missing")
            continue
        d.sha256 = hashlib.sha256(p.read_bytes()).hexdigest()
        h.update(d.sha256.encode())
        with pymupdf.open(p) as pdf:
            d.pages = len(pdf)
            m = _HEADER.search(" ".join(pdf[0].get_text().split())) if len(pdf) else None
        if not m:
            cat.flag("pdf_register_mismatch", d.doc_id, f"{d.file}: no printed document header found")
        else:
            printed = (m[1], int(m[2]), _dmy(m[3]), m[4].upper())
            want = (d.doc_code, d.version, d.effective_date, (d.status or "").upper())
            for name, a, b in zip(("code", "version", "effective date", "status"), printed, want):
                if a != b:
                    cat.flag("pdf_register_mismatch", d.doc_id, f"{d.file}: printed {name} {a} but register says {b}")

    today = scenario_date.isoformat()
    for code, versions in by_code.items():
        usable = [d for d in versions if (d.status or "").upper() in USABLE_STATUS and d.effective_date]
        in_force = [d for d in usable if d.effective_date <= today]
        current = [d for d in versions if (d.status or "").upper() == "CURRENT"]
        for d in versions:
            if (d.status or "").upper() not in USABLE_STATUS:
                cat.flag("unknown_status", d.doc_id, f"register status {d.status!r}")
        if len(current) > 1:
            cat.flag("contradictory_register", code, f"{len(current)} versions marked Current: "
                     + ", ".join(str(d.version) for d in current))
        for d in current:
            if d.effective_date and d.effective_date > today:
                cat.flag("not_yet_effective", d.doc_id, f"marked Current but effective {d.effective_date} (after {today})")
        if not in_force:
            cat.flag("no_version_in_force", code, f"no version of {code} is effective on {today}")
            continue
        best = max(in_force, key=lambda d: (d.version, d.effective_date))
        if (best.status or "").upper() == "SUPERSEDED" and not any(
                d.version > best.version for d in versions):
            cat.flag("contradictory_register", best.doc_id, "latest version in force is marked Superseded")
        newer_dates = [d for d in in_force if d.version < best.version and d.effective_date > best.effective_date]
        for d in newer_dates:
            cat.flag("contradictory_register", d.doc_id,
                     f"older version {d.version} has a later effective date than version {best.version}")
        if best.sha256 is None:
            cat.flag("no_version_in_force", code, f"version in force {best.doc_id} has no PDF; nothing eligible")
            continue
        best.eligible = True

    idx_path = company_dir / CASE_INDEX
    h.update(idx_path.read_bytes())
    with idx_path.open(encoding="utf-8-sig", newline="") as f:
        for line, row in enumerate(csv.DictReader(f), 2):
            cid = row["case_id"].strip()
            d = CatalogDoc(cid, "case", cid, f"closed_cases/{row['file'].strip()}", CASE_INDEX, line,
                           title=f"Closed case {cid}", effective_date=_dmy(row["closed_date"]), status="Historical",
                           direction=row["direction"].strip().upper() or None, job_no=row["job_no"].strip(),
                           carrier=row["carrier"].strip())
            p = company_dir / d.file
            if not p.exists():
                cat.flag("missing_pdf", cid, f"{d.file} listed in {CASE_INDEX}:{line} is missing")
            else:
                d.sha256 = hashlib.sha256(p.read_bytes()).hexdigest()
                h.update(d.sha256.encode())
                with pymupdf.open(p) as pdf:
                    d.pages = len(pdf)
            if d.effective_date and d.effective_date > today:
                cat.flag("case_after_scenario_date", cid, f"closed {d.effective_date} after {today}")
            cat.docs.append(d)
    listed = {d.file for d in cat.docs}
    for folder in ("procedures", "closed_cases"):
        for p in sorted((company_dir / folder).glob("*.pdf")):
            if f"{folder}/{p.name}" not in listed:
                cat.flag("unlisted_pdf", None, f"{folder}/{p.name} is not in the register/index (not indexed)")
    cat.content_hash = h.hexdigest()
    return cat
