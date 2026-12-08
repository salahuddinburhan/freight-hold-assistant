from datetime import date
from decimal import Decimal

import pytest

from app.ingest.normalise import (
    classify_identifier,
    container_check_ok,
    normalise_container,
    parse_amount,
    parse_date,
)


@pytest.mark.parametrize("raw,expected", [
    ("1.060,00", Decimal("1060.00")),
    ("830,00-", Decimal("-830.00")),
    ("58298.71", Decimal("58298.71")),
    ("4,5775", Decimal("4.5775")),
    ("", None),
])
def test_parse_amount(raw, expected):
    assert parse_amount(raw) == expected


def test_parse_amount_rejects_garbage():
    with pytest.raises(ValueError):
        parse_amount("abc")


@pytest.mark.parametrize("raw,expected", [
    ("25.06.2026", date(2026, 6, 25)),
    ("19.06.26", date(2026, 6, 19)),
    ("2026-06-14", date(2026, 6, 14)),
    ("", None),
])
def test_parse_date(raw, expected):
    assert parse_date(raw) == expected


@pytest.mark.parametrize("raw", ["CSQU 305438 3", "csqu-3054383", "CSQU3054383"])
def test_container_formats_normalise_to_one_value(raw):
    assert normalise_container(raw) == "CSQU3054383"
    assert container_check_ok("CSQU3054383")  # ISO 6346 reference example


def test_check_digit_detects_typo():
    assert not container_check_ok("CSQU3054384")


@pytest.mark.parametrize("term,kind", [
    ("im-269001", "job"),
    ("PLCN 26000001", "bl"),
    ("csqu 305438 3", "container"),
    ("K1/26/PKL/0000001", "customs_form"),
    ("prm000001", "permit"),
    ("hello", None),
])
def test_classify_identifier(term, kind):
    c = classify_identifier(term)
    assert (c[0] if c else None) == kind
