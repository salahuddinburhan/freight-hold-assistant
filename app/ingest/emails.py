"""E-mail exports (.eml): headers, date and plain-text body."""
from __future__ import annotations

import email
from dataclasses import dataclass
from email import policy
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path


@dataclass
class Mail:
    path: Path
    message_id: str
    in_reply_to: str
    date: str | None  # ISO date (local date as sent)
    sent_at: str | None  # ISO timestamp with offset
    subject: str
    from_name: str
    from_domain: str
    to_names: list[str]
    to_domains: list[str]
    body: str
    attachments: list[str]

    @property
    def people(self) -> list[str]:
        return [n for n in [self.from_name, *self.to_names] if n]


def read_mail(path: Path) -> Mail:
    msg = email.message_from_bytes(path.read_bytes(), policy=policy.default)
    try:
        dt = parsedate_to_datetime(str(msg["Date"]))
        sent_at, day = dt.isoformat(), dt.date().isoformat()
    except (TypeError, ValueError):
        sent_at = day = None
    frm = getaddresses([str(msg.get("From", ""))])
    to = getaddresses([str(msg.get("To", "")), str(msg.get("Cc", ""))])
    body_part = msg.get_body(preferencelist=("plain", "html"))
    body = body_part.get_content() if body_part else ""
    atts = [p.get_filename() for p in msg.iter_attachments() if p.get_filename()]
    return Mail(
        path=path,
        message_id=str(msg.get("Message-ID", "")).strip(),
        in_reply_to=str(msg.get("In-Reply-To", "") or "").strip(),
        date=day,
        sent_at=sent_at,
        subject=str(msg.get("Subject", "")),
        from_name=frm[0][0] if frm else "",
        from_domain=frm[0][1].split("@")[-1].lower() if frm and "@" in frm[0][1] else "",
        to_names=[n for n, _ in to if n],
        to_domains=sorted({a.split("@")[-1].lower() for _, a in to if "@" in a}),
        body=body,
        attachments=atts,
    )
