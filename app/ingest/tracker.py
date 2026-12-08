"""Operations tracker (Excel): sheets with different layouts, mixed English/Malay remarks.

Each sheet's header row is found by looking for a job column within the first rows,
and columns are mapped by name (Job / JOB NO. / job, Customer / Shipper / Company, ...).
Every row keeps its sheet name and row number.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import openpyxl

from app.ingest.normalise import container_check_ok, normalise_bl, normalise_container, normalise_job

_COLS = {
    "job": {"job", "job no", "job no.", "jobno", "job #"},
    "party": {"customer", "shipper", "consignee", "company", "client"},
    "bl": {"bl", "b/l", "b/l no", "bl no", "booking/bl", "booking / bl", "b/l no."},
    "containers": {"container", "containers", "cntr no", "cntr", "cont #", "cont no", "container no"},
    "date": {"eta", "etd", "arrival", "eta pkl", "eta/etd", "date"},
    "cutoff": {"cut-off", "cutoff", "cut off"},
    "status": {"status"},
    "remarks": {"remarks", "remark", "notes", "note", "status / remarks", "comments", "catatan"},
    "pic": {"pic", "handler", "staff", "ops"},
    "contact": {"cust contact", "contact", "customer contact"},
}

# remark vocabulary (English and Malay) -> English tags, so remarks can be searched in one language
_TAGS = [
    ("waiting", r"\b(wait|waiting|tunggu|menunggu|belum)\b"),
    ("permit", r"\b(permit|lesen|licen[cs]e|sirim|miti|mtib|maqis|approval|kelulusan)\b"),
    ("export licence", r"\blesen eksport\b"),
    ("customs", r"\b(customs|kastam|k1|k2|jkdm|smk)\b"),
    ("customs query", r"\b(query|tanya|asking|proof|bukti)\b"),
    ("hs code", r"\b(hs|tariff code|kod tarif)\b"),
    ("valuation", r"\b(value|nilai|valuation)\b"),
    ("delay", r"\b(delay|lewat|lambat|tertangguh)\b"),
    ("chase", r"\b(chase|kejar|follow up|f/up|susulan)\b"),
    ("hold", r"\b(hold|tahan|ditahan)\b"),
    ("payment", r"\b(payment|bayar|pembayaran|duty|cukai|sst)\b"),
    ("documents", r"\b(doc|docs|document|dokumen)\b"),
    ("inspection", r"\b(exam|inspection|periksa|pemeriksaan)\b"),
    ("status request", r"\bstatus\s*\?"),
    ("closed", r"\b(closed|selesai|tutup)\b"),
]


def remark_tags(text: str) -> list[str]:
    t = (text or "").lower()
    return [tag for tag, rx in _TAGS if re.search(rx, t)]


def remark_language(text: str) -> str:
    t = (text or "").lower()
    malay = len(re.findall(r"\b(tunggu|lesen|eksport|kastam|belum|sudah|lewat|bayar|dokumen|tahan|periksa|dan|untuk|ada|tiada|lagi|minta)\b", t))
    english = len(re.findall(r"\b(waiting|wait|pls|please|delay|chase|customs|check|permit|pending|payment|hold|status|asking|with|for)\b", t))
    if malay and english:
        return "mixed"
    return "ms" if malay else "en" if english else ""


@dataclass
class TrackerRow:
    sheet: str
    row: int
    job_raw: str
    job: str | None
    party: str = ""
    bl: str | None = None
    containers: list[str] = field(default_factory=list)
    bad_containers: list[str] = field(default_factory=list)
    date: str | None = None
    status: str = ""
    remarks: str = ""
    pic: str = ""
    contact: str = ""

    @property
    def loc(self) -> str:
        return f"sheet={self.sheet};row={self.row}"


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.date().isoformat()
    return str(v).strip()


def _header_map(row) -> dict[str, int]:
    m = {}
    for i, v in enumerate(row):
        h = re.sub(r"\s+", " ", _cell(v).lower())
        for key, names in _COLS.items():
            if h in names and key not in m:
                m[key] = i
    return m


def _date(raw, sheet: str, year_hint: int) -> str | None:
    if isinstance(raw, (datetime, date)):
        return (raw.date() if isinstance(raw, datetime) else raw).isoformat()
    s = _cell(raw)
    if not s:
        return None
    for fmt in ("%d/%m/%Y", "%d.%m.%y", "%d.%m.%Y", "%Y-%m-%d", "%d/%m/%y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    y = re.search(r"\b(\d{2})\b", sheet)  # no year: take it from the sheet name or the scenario year
    year = 2000 + int(y[1]) if y else year_hint
    for fmt in ("%d-%b-%Y", "%d %b %Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(f"{s}{fmt[2]}{year}", fmt).date().isoformat()
        except ValueError:
            pass
    return None


def read_tracker(path: Path, year_hint: int) -> tuple[list[TrackerRow], list[tuple[str, int, str]]]:
    """Returns the data rows and problems (sheet, row, detail without personal data)."""
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    rows: list[TrackerRow] = []
    problems: list[tuple[str, int, str]] = []
    for ws in wb.worksheets:
        values = list(ws.iter_rows(values_only=True))
        header_at, cols = None, {}
        for i, r in enumerate(values[:8]):
            m = _header_map(r)
            if "job" in m:
                header_at, cols = i, m
                break
        if header_at is None:
            problems.append((ws.title, 1, "no header row with a job column found; sheet skipped"))
            continue
        for i, r in enumerate(values[header_at + 1:], start=header_at + 2):
            get = lambda k: r[cols[k]] if k in cols and cols[k] < len(r) else None  # noqa: E731
            if not any(_cell(v) for v in r):
                continue
            raw_job = _cell(get("job"))
            tr = TrackerRow(ws.title, i, raw_job, normalise_job(raw_job))
            tr.party = _cell(get("party"))
            tr.bl = normalise_bl(_cell(get("bl"))) if "bl" in cols else None
            for c in re.split(r"[,;/\n]+", _cell(get("containers"))):
                if not c.strip():
                    continue
                n = normalise_container(c)
                (tr.containers if n and container_check_ok(n) else tr.bad_containers).append(n or c.strip())
            tr.date = _date(get("date"), ws.title, year_hint)
            tr.status = _cell(get("status"))
            remarks = _cell(get("remarks"))
            if "remarks" in cols and "status" not in cols:  # combined "Status / Remarks" column
                tr.status = remarks
            tr.remarks = remarks
            tr.pic = _cell(get("pic"))
            tr.contact = _cell(get("contact"))
            if not tr.job:
                problems.append((ws.title, i, "row has no valid job number"))
            rows.append(tr)
    return rows, problems


def contact_name(contact: str) -> str:
    """Name part of a 'Name +60 12-345 6789' contact cell."""
    return re.split(r"[+\d<(]", contact or "", maxsplit=1)[0].strip()
