"""Value parsers and identifier normalisation for the legacy exports."""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

# --- numbers -----------------------------------------------------------------


def parse_amount(raw: str) -> Decimal | None:
    """Parse legacy amounts: '1.060,00', '830,00-' (trailing minus), '58298.71'.

    Returns None for blanks; raises ValueError for anything else unparseable.
    """
    s = (raw or "").strip().replace(" ", "")
    if not s:
        return None
    neg = False
    if s.endswith("-"):
        neg, s = True, s[:-1]
    elif s.startswith("-"):
        neg, s = True, s[1:]
    if "," in s:  # European style: '.' thousands, ',' decimal
        s = s.replace(".", "").replace(",", ".")
    if not re.fullmatch(r"\d+(\.\d+)?", s):
        raise ValueError(f"bad amount {raw!r}")
    try:
        v = Decimal(s)
    except InvalidOperation as e:  # pragma: no cover
        raise ValueError(f"bad amount {raw!r}") from e
    return -v if neg else v


# --- dates -------------------------------------------------------------------

_DATE_FORMATS = ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y", "%Y%m%d")


def parse_date(raw: str) -> date | None:
    """Parse dd.mm.yyyy, dd.mm.yy, yyyy-mm-dd and a few slash variants."""
    s = (raw or "").strip()
    if not s or s in {"00.00.0000", "0000-00-00"}:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"bad date {raw!r}")


# --- identifiers ---------------------------------------------------------------

_ISO6346_VALUES = {}
_v = 10
for _c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    if _v % 11 == 0:
        _v += 1
    _ISO6346_VALUES[_c] = _v
    _v += 1


def container_check_digit(prefix10: str) -> int:
    """ISO 6346 check digit for the first 10 characters (4 letters + 6 digits)."""
    total = 0
    for i, ch in enumerate(prefix10):
        val = int(ch) if ch.isdigit() else _ISO6346_VALUES[ch]
        total += val * (2**i)
    return total % 11 % 10


def normalise_container(raw: str) -> str | None:
    """'CSQU 305438 3', 'csqu-3054383', 'CSQU3054383' -> 'CSQU3054383'.

    Returns None when the value does not look like a container number.
    """
    s = re.sub(r"[^A-Za-z0-9]", "", raw or "").upper()
    return s if re.fullmatch(r"[A-Z]{4}\d{7}", s) else None


def container_check_ok(norm: str) -> bool:
    return container_check_digit(norm[:10]) == int(norm[10])


def normalise_bl(raw: str) -> str | None:
    s = re.sub(r"[^A-Za-z0-9]", "", raw or "").upper()
    return s or None


def normalise_job(raw: str) -> str | None:
    """'im-269001', 'IM 269001', 'IM269001' -> 'IM269001'."""
    s = re.sub(r"[^A-Za-z0-9]", "", raw or "").upper()
    return s if re.fullmatch(r"(IM|EX)\d{6}", s) else None


def classify_identifier(raw: str) -> tuple[str, str] | None:
    """Work out what kind of identifier a staff search term is."""
    if (j := normalise_job(raw)):
        return "job", j
    if (c := normalise_container(raw)):
        return "container", c
    s = (raw or "").strip().upper()
    if re.fullmatch(r"K[12]/\d{2}/[A-Z]{3}/\d+", s):
        return "customs_form", s
    if re.fullmatch(r"PRM\d+", s):
        return "permit", s
    if (b := normalise_bl(raw)) and re.fullmatch(r"[A-Z]{4}\d{6,}", b):
        return "bl", b
    return None
