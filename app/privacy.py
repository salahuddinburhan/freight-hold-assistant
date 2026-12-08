"""Privacy gateway: everything bound for an AI model, a search index or a log passes here.

- Free text, OCR text and structured fields are masked: e-mail addresses, phone numbers,
  identity numbers (MyKad/NRIC, passport, labelled IDs), bank accounts, vehicle plates and
  people's names. Names come from the restricted name list (party contacts, Telegram
  contacts, e-mail senders, tracker PIC/contact columns) and from patterns (bin/binti,
  a/l, a/p, s/o, d/o, and labels such as Attn:, Contact, Signed:, Driver:, Dear, pls call).
- Names become stable pseudonyms ([PERSON:1a2b3c]) keyed with a local secret, so the same
  person keeps the same token across documents without revealing who it is.
- `for_model()` and `for_index()` mask and then re-check; if anything personal is still
  detected they refuse (PrivacyViolation) rather than pass it on.
- Images (scans, ID copies, signatures, handwriting) are never accepted: `image()` refuses.
  They stay in local, restricted processing (see app/ingest/ocr.py).
- `PrivacyLogFilter` masks log records before any handler writes them.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
from pathlib import Path
from typing import Any, Iterable


class PrivacyViolation(RuntimeError):
    pass


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_NRIC = re.compile(r"(?<![\w/])\d{6}-\d{2}-\d{4}(?![\w])|(?<![\w/.,-])\d{12}(?![\w.,])")
_PASSPORT = re.compile(r"(?<![\w/])[A-Z]\d{8}(?![\w])")
_LABELLED_ID = re.compile(
    r"(?i)\b(IC|I/C|NRIC|MyKad|KP|No\.? K/P|Passport|ID)(\s*(?:No\.?)?\s*[:#]?\s*)([A-Z0-9][A-Z0-9-]{5,})"
)
_ACCOUNT = re.compile(r"(?i)\b(A/C|Acct|Account(?: No)?)(\s*[:.]?\s*)(\d[\d -]{5,}\d)")
_VEHICLE = re.compile(r"(?i)\b(Vehicle|Lorry|Prime mover|Plate)(\s*(?:No\.?)?\s*[:]?\s*)([A-Z]{1,3} ?\d{1,4}(?: ?[A-Z])?)\b")
_PHONE = re.compile(
    r"(?<![\w/.,])(?:\+\d{1,3}[\s-]?\(?\d{1,4}\)?(?:[\s-]?\d{2,4}){1,4}"
    r"|0\d{1,2}[\s-]\d{3,4}[\s-]?\d{3,4}"
    r"|01\d{8,9}"
    r"|01\d[\s-]\d{2,4}(?:[\s-]?\d{1,4})?)"  # mobile numbers, also partly written ones ('012-55')
    r"(?![\w])"
)
_PATRONYMIC = re.compile(
    r"\b[A-Z][A-Za-z'’-]+(?: [A-Z][A-Za-z'’-]+){0,3} (?:bin|binti|bte|bt|a/l|a/p|s/o|d/o|BIN|BINTI|A/L|A/P)"
    r" [A-Z][A-Za-z'’-]+(?: [A-Z][A-Za-z'’-]+){0,2}"
)
_CAP = r"[A-Z][A-Za-z'’-]+"
_LABELLED_NAME = re.compile(
    r"(?P<label>(?i:\b(?:Attn|Attention|Contact(?: person)?|Signed(?: for [^:\n]{1,60})?|Signature|"
    r"Driver(?: signature)?|PIC|Name|Dear|Hi|Hello|Hai|pls call|please call|call|ask for|"
    r"Mr|Mrs|Ms|Mdm|Encik|En\.|Puan|Pn\.|Cik|Tuan|Dato'?|Datin|Dr|"
    r"I am|I'm|my name is|this is|nama saya|saya|sent by|prepared by|received by)\b)\.?[ \t]*[:,]?[ \t]*)"
    rf"(?P<name>{_CAP}(?:[ \t]+{_CAP}){{0,3}})"
)
_SIGNOFF = re.compile(r"(?im)^(\s*(?:best regards|regards|thanks|thank you|terima kasih|tq|sincerely|cheers)[,.!]*\s*\n)([^\n]+)")
_TOKEN = re.compile(r"\[[A-Z_]+(?::[0-9a-f]+)?\]")

# words that the label patterns may catch but are not names
_NOT_NAMES = {
    "SDN", "BHD", "THE", "ALL", "TEAM", "SIR", "MADAM", "CUSTOMER", "CUSTOMERS", "ACCOUNTS", "OPS", "OPERATIONS",
    "CARRIER", "SHIPPING", "LINE", "NO", "TEL", "FAX", "HP", "AND", "FOR", "TO", "US", "ME", "YOU", "BACK",
    "AGENT", "PORT", "CUSTOMS", "HAULIER", "SELAT", "BESTARI", "LOGISTICS", "PELICAN", "ORCHID", "MERIDIAN",
    "STATUS", "PENDING", "APPROVED", "PLEASE", "PLS", "KINDLY", "NOTE", "NOTED", "OK", "OKAY",
}


def _key(name: str) -> str:
    return re.sub(r"\s+", " ", name or "").strip().upper()


class PrivacyGateway:
    def __init__(self, names: Iterable[str] = (), secret: bytes | None = None):
        self.secret = secret or secrets.token_bytes(32)
        self.names: set[str] = set()
        self.add_names(names)

    # -- setup -------------------------------------------------------------------
    @classmethod
    def from_settings(cls, settings, rcon=None) -> "PrivacyGateway":
        """Load the local masking key and the restricted list of known people."""
        from app.db import connect_restricted

        rcon = rcon or connect_restricted(settings)
        key_path = Path(settings.restricted_db_path).parent / "mask.key"
        if not key_path.exists():
            key_path.write_bytes(secrets.token_bytes(32))
            os.chmod(key_path, 0o600)
        names = [r[0] for r in rcon.execute("SELECT name FROM known_person")]
        names += [r[0] for r in rcon.execute("SELECT contact_name FROM party_contact WHERE contact_name<>''")]
        names += [r[0] for r in rcon.execute("SELECT contact_name FROM telegram_link WHERE contact_name<>''")]
        return cls(names, key_path.read_bytes())

    def add_names(self, names: Iterable[str]):
        for n in names:
            k = _key(re.sub(r"[<\[(].*$", "", n or ""))  # drop '<email>' / '(note)' tails
            if (" " in k and len(k) >= 5) or len(k) >= 5:
                self.names.add(k)
        # full names match in any case; single names only as Title or UPPER case words
        multi = sorted((n for n in self.names if " " in n), key=len, reverse=True)
        single = sorted(n for n in self.names if " " not in n)
        parts = []
        if multi:
            parts.append("(?i:" + "|".join(r"\s+".join(map(re.escape, n.split())) for n in multi) + ")")
        for n in single:
            parts.append(re.escape(n) + "|" + re.escape(n.title()))
        self._name_re = re.compile(r"(?<![\w:])(?:" + "|".join(parts) + r")(?!\w)") if parts else None

    # -- masking -----------------------------------------------------------------
    def pseudonym(self, name: str) -> str:
        h = hmac.new(self.secret, _key(name).encode(), hashlib.sha256).hexdigest()[:6]
        return f"[PERSON:{h}]"

    def mask_text(self, text: str | None) -> str:
        if not text:
            return text or ""
        t = text
        t = _EMAIL.sub("[EMAIL]", t)
        t = _LABELLED_ID.sub(lambda m: m[1] + m[2] + "[ID]", t)
        t = _ACCOUNT.sub(lambda m: m[1] + m[2] + "[ACCOUNT]", t)
        t = _VEHICLE.sub(lambda m: m[1] + m[2] + "[VEHICLE]", t)
        t = _NRIC.sub("[ID]", t)
        t = _PASSPORT.sub("[ID]", t)
        t = _PHONE.sub("[PHONE]", t)
        if self._name_re:
            t = self._name_re.sub(lambda m: self.pseudonym(m[0]), t)
        t = _PATRONYMIC.sub(lambda m: self.pseudonym(m[0]), t)
        t = _SIGNOFF.sub(lambda m: m[1] + self._mask_signature_line(m[2]), t)
        t = _LABELLED_NAME.sub(self._labelled, t)
        return t

    def _mask_signature_line(self, line: str) -> str:
        if _TOKEN.search(line) or not re.search(r"[A-Za-z]{2}", line):
            return line
        words = line.split()
        if 1 <= len(words) <= 5 and not any(w.upper().strip(",.") in _NOT_NAMES for w in words):
            return self.pseudonym(line)
        return line

    def _labelled(self, m: re.Match) -> str:
        words = m["name"].split()
        kept = []
        for w in words:  # stop at the first word that is clearly not part of a name
            if w.upper().strip(".,") in _NOT_NAMES:
                break
            kept.append(w)
        if not kept:
            return m[0]
        name = " ".join(kept)
        rest = m["name"][len(" ".join(m["name"].split()[: len(kept)])):]
        return m["label"] + self.pseudonym(name) + rest

    def mask_record(self, record: dict[str, Any], personal_fields: Iterable[str] = ()) -> dict[str, Any]:
        """Mask a structured record: listed fields are replaced outright, text fields are masked."""
        drop = set(personal_fields)
        out = {}
        for k, v in record.items():
            if k in drop and v not in (None, ""):
                out[k] = self.pseudonym(str(v)) if "name" in k or k in {"pic", "contact"} else "[REDACTED]"
            elif isinstance(v, str):
                out[k] = self.mask_text(v)
            else:
                out[k] = v
        return out

    # -- detection ----------------------------------------------------------------
    def find_pii(self, text: str) -> list[str]:
        """What still looks personal in text (kinds only, never the values)."""
        if not text:
            return []
        bare = _TOKEN.sub(" ", text)
        found = []
        for kind, rx in [("email", _EMAIL), ("id", _NRIC), ("passport", _PASSPORT), ("phone", _PHONE),
                         ("patronymic_name", _PATRONYMIC)]:
            if rx.search(bare):
                found.append(kind)
        if self._name_re and self._name_re.search(bare):
            found.append("known_name")
        return found

    # -- gates ---------------------------------------------------------------------
    def for_model(self, payload: str | dict) -> str | dict:
        """The only way text may reach an AI model."""
        return self._gate(payload, "model input")

    def for_index(self, payload: str | dict) -> str | dict:
        """The only way text may reach a search/vector index."""
        return self._gate(payload, "index")

    def _gate(self, payload, where):
        if isinstance(payload, dict):
            masked = self.mask_record(payload)
            texts = [v for v in masked.values() if isinstance(v, str)]
        else:
            masked = self.mask_text(payload)
            texts = [masked]
        for t in texts:
            if (left := self.find_pii(t)):
                raise PrivacyViolation(f"{where} still contains personal data after masking: {', '.join(left)}")
        return masked

    def image(self, *_a, **_k):
        raise PrivacyViolation(
            "images (scans, ID copies, signatures, handwriting) stay in restricted local processing; "
            "send masked OCR text instead"
        )


class PrivacyLogFilter(logging.Filter):
    def __init__(self, gateway: PrivacyGateway):
        super().__init__()
        self.gw = gateway

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self.gw.mask_text(record.getMessage())
        record.args = ()
        return True


def install_log_filter(gateway: PrivacyGateway, logger_name: str = "app") -> logging.Logger:
    """All application modules log through the 'app' logger; its records are masked first."""
    log = logging.getLogger(logger_name)
    for target in [log, *log.handlers]:
        for f in list(target.filters):
            if isinstance(f, PrivacyLogFilter):
                target.removeFilter(f)
        target.addFilter(PrivacyLogFilter(gateway))
    return log
