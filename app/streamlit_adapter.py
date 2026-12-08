"""Thin adapter between the optional Streamlit frontend and the existing services.

It adds no rules of its own. Sign-in, sessions and role checks come from `app.auth`; every ticket
read and action goes through `app.tickets.review`, which re-reads the caller's role from
`staff_user` and applies the per-ticket queue check on every call. Cited pages are released only
after `app.kb.access.check_access` has re-checked the signed link (signature, expiry, role policy,
page range) and logged the request, exactly as the web app's document route does.

Dispatch is untouched: approval writes the outbox record (in `review.approve`), and the separate
`tg-dispatch` worker sends it. Streamlit only reads the outbox status.
"""
from __future__ import annotations

import dataclasses
import sqlite3
from urllib.parse import parse_qs, urlsplit

from app.auth import session_user, sign_in, sign_out
from app.config import load_settings
from app.db import connect_app, connect_restricted
from app.kb.access import check_access
from app.tickets import review
from app.tickets.common import APPROVED, CLOSED, MANUAL, PENDING, REJECTED, SENT, audit
from app.tickets.triage import TEMPLATES

STATUS_LABELS = {PENDING: "Awaiting approval", MANUAL: "Manual reply needed", APPROVED: "Approved, queued to send",
                 SENT: "Sent to customer", REJECTED: "Rejected", CLOSED: "Closed", "NEW": "New"}
OUTBOX_LABELS = {"queued": "Queued for sending", "sending": "Sending", "retry": "Retrying",
                 "sent": "Delivered", "uncertain": "Delivery uncertain (reconcile)", "failed": "Send failed",
                 "blocked": "Blocked before sending", "cancelled": "Cancelled"}


def status_label(status: str | None) -> str:
    return STATUS_LABELS.get(status or "", status or "-")


class Desk:
    """One request's view of the services: fresh connections per Streamlit run, like one web request."""

    def __init__(self, settings=None):
        s = settings or load_settings()
        # the web app serves cited PDFs, so signed links point at it (same as app.web.App)
        self.s = dataclasses.replace(s, kb_link_base=s.app_base_url)
        self.con = self._open(self.s.db_path)
        self.rcon = self._open(self.s.restricted_db_path)

    @staticmethod
    def prepare(settings=None) -> None:
        """Create or upgrade the schema once per process (the per-run connections skip this)."""
        s = settings or load_settings()
        connect_app(s).close()
        connect_restricted(s).close()

    @staticmethod
    def _open(path) -> sqlite3.Connection:
        con = sqlite3.connect(path, timeout=30, check_same_thread=False)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        return con

    def close(self) -> None:
        self.con.close()
        self.rcon.close()

    # -- sessions (app.auth) -------------------------------------------------------------
    def sign_in(self, user: str, password: str) -> str | None:
        got = sign_in(self.con, user, password)
        return got[0] if got else None

    def me(self, token: str | None) -> dict | None:
        """Re-read on every run: a role change or deactivation applies at once."""
        return session_user(self.con, token)

    def sign_out(self, token: str | None) -> None:
        sign_out(self.con, token)

    # -- tickets (app.tickets.review) ----------------------------------------------------
    def queue(self, user: str, include_closed: bool = False) -> list[dict]:
        statuses = (PENDING, MANUAL, APPROVED, SENT, REJECTED, CLOSED) if include_closed else (PENDING, MANUAL)
        return review.queue(self.con, user, statuses)

    def pending_count(self, user: str) -> int:
        return review.pending_count(self.con, user)

    def ticket(self, user: str, tid: int) -> dict:
        return review.show(self.con, self.rcon, user, tid, settings=self.s)

    def approve(self, user: str, tid: int, version: int) -> int:
        return review.approve(self.con, user, tid, version)

    def edit(self, user: str, tid: int, text: str, version: int | None) -> int:
        return review.edit(self.con, user, tid, text, version)

    def use_template(self, user: str, tid: int, template: str, version: int | None) -> int:
        return review.reply_template(self.con, user, tid, template, version)

    def reject(self, user: str, tid: int, reason: str) -> None:
        review.reject(self.con, user, tid, reason or "no reason given")

    def reassign(self, user: str, tid: int, to: str) -> None:
        review.reassign(self.con, user, tid, to)

    def reviewers(self) -> list[str]:
        return [r[0] for r in self.con.execute("SELECT user_id FROM staff_user WHERE active=1 AND role IN "
                                               "('ops','supervisor') ORDER BY user_id")]

    @staticmethod
    def templates() -> list[str]:
        return sorted(TEMPLATES)

    # -- cited pages (app.kb.access) -----------------------------------------------------
    def cited_page(self, me: dict, link: str) -> tuple[str, int, bytes]:
        """(doc_id, page, PNG of that page) for a signed link issued to this user and role.

        Same checks as the web app's /kb/doc route: the link must belong to the signed-in user
        and current role, then check_access verifies signature, expiry, role policy and page,
        and logs the request."""
        u = urlsplit(link)
        if not u.path.startswith("/kb/doc/"):
            raise ValueError("not a document link")
        doc_id = u.path[len("/kb/doc/"):]
        params = {k: v[0] for k, v in parse_qs(u.query).items()}
        if params.get("user") != me["user"] or params.get("role") != me["role"]:
            with self.con:
                audit(self.con, None, me["user"], "denied", role=me["role"], detail="document link of another user")
            raise PermissionError("this link was issued to another user or role")
        status, reason, path = check_access(self.s, self.con, doc_id, params)
        if status != 200:
            raise PermissionError(f"{status}: {reason}")
        import pymupdf
        page = int(params["page"])
        with pymupdf.open(path) as doc:
            png = doc[page - 1].get_pixmap(dpi=110).tobytes("png")
        return doc_id, page, png

    # -- links to screens that stay in the existing web app ------------------------------
    def web_url(self, path: str = "/") -> str:
        return f"{self.s.app_base_url.rstrip('/')}{path}"
