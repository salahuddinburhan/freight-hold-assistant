"""Phase 6 durable review reminders (e-mail through the simulator's SMTP service).

1. `schedule_due` finds tickets still awaiting review longer than REVIEW_REMINDER_MINUTES since
   `ticket.pending_since` and writes one `review_reminder` row per ticket and review episode.
   `UNIQUE(ticket_id, pending_since)` makes this idempotent across workers and restarts.
2. `send_due` claims a row with a lease, re-checks that the ticket is still awaiting review in the
   same episode, resolves the CURRENT reviewer and their supervisor (or every active supervisor),
   removes duplicate addresses, and sends ONE e-mail to all of them: generic subject, ticket
   number, waiting time and a link that needs sign-in. No customer data, message text or job
   details go into the e-mail.
3. Failures before the message body is handed over (connect, MAIL, RCPT) are retried. A failure
   during or after DATA is "uncertain": the server may have accepted the mail. A worker that dies
   while sending leaves a row in `sending` with an expired lease, which is also uncertain. Before
   any retry, uncertain rows are reconciled against the mailbox by the opaque reference printed in
   the body: found -> sent; not found -> retry; mailbox unreachable -> stay uncertain.
"""
from __future__ import annotations

import html
import json
import secrets
import smtplib
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from app.tickets.common import REVIEW_STATES, audit

SUBJECT = "Review reminder: a customer reply is waiting for approval"
MAX_ATTEMPTS = 5
LEASE_SECONDS = 120


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class PreSendSMTPError(RuntimeError):
    """The server cannot have accepted the message (connect / MAIL / RCPT failed)."""


class UncertainSMTPError(RuntimeError):
    """The message may have been accepted (failure during or after DATA)."""


class SMTPMailer:
    def __init__(self, host: str, port: int, sender: str, timeout: float = 15.0):
        self.host, self.port, self.sender, self.timeout = host, port, sender, timeout

    def send(self, to: list[str], subject: str, body: str) -> None:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.sender, ", ".join(to), subject
        msg["Message-ID"] = f"<{uuid.uuid4().hex}@reminders.local>"
        msg.set_content(body)
        try:
            s = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
            s.ehlo()
            code, _ = s.mail(self.sender)
            if code != 250:
                raise PreSendSMTPError(f"MAIL refused ({code})")
            for addr in to:
                code, _ = s.rcpt(addr)
                if code not in (250, 251):
                    raise PreSendSMTPError(f"RCPT refused ({code})")
        except PreSendSMTPError:
            raise
        except (OSError, smtplib.SMTPException) as e:
            raise PreSendSMTPError(type(e).__name__) from None
        try:
            code, _ = s.data(msg.as_bytes())
        except (OSError, smtplib.SMTPException) as e:
            raise UncertainSMTPError(type(e).__name__) from None
        if code != 250:
            raise PreSendSMTPError(f"DATA refused ({code})")  # a definite refusal: nothing was accepted
        try:
            s.quit()
        except (OSError, smtplib.SMTPException):
            pass


class SimulatorMailbox:
    """Looks for a reminder reference on the simulator's test-mailbox page."""

    def __init__(self, url: str, timeout: float = 5.0):
        self.url, self.timeout = url, timeout

    def contains(self, ref: str) -> bool | None:
        try:
            with urllib.request.urlopen(self.url, timeout=self.timeout) as r:
                page = html.unescape(r.read().decode("utf-8", "replace"))
        except OSError:
            return None  # unknown: keep the row uncertain
        return ref in page


def schedule_due(con, minutes: int, at: datetime | None = None) -> list[int]:
    """Create one reminder row for each ticket waiting longer than `minutes`. Returns new reminder ids."""
    at = at or _utcnow()
    cutoff = _iso(at - timedelta(minutes=minutes))
    new = []
    with con:
        con.execute("BEGIN IMMEDIATE")
        rows = con.execute(f"SELECT t.ticket_id, t.pending_since FROM ticket t WHERE t.status IN "
                           f"({','.join('?' * len(REVIEW_STATES))}) AND t.pending_since IS NOT NULL "
                           f"AND t.pending_since <= ? AND NOT EXISTS (SELECT 1 FROM review_reminder r WHERE "
                           f"r.ticket_id=t.ticket_id AND r.pending_since=t.pending_since)",
                           (*REVIEW_STATES, cutoff)).fetchall()
        for r in rows:
            due = _iso(datetime.fromisoformat(r["pending_since"]) + timedelta(minutes=minutes))
            cur = con.execute("INSERT OR IGNORE INTO review_reminder(ticket_id,pending_since,due_at,ref,status,"
                              "created_at,updated_at) VALUES (?,?,?,?,'scheduled',?,?)",
                              (r["ticket_id"], r["pending_since"], due, f"RMD-{r['ticket_id']}-{secrets.token_hex(4)}",
                               _iso(at), _iso(at)))
            if cur.rowcount:
                new.append(cur.lastrowid)
                audit(con, r["ticket_id"], "system", "reminder_scheduled", detail={"due_at": due})
    return new


def recipients(con, ticket_id: int) -> list[dict]:
    """Current reviewer plus their supervisor (or all active supervisors), one entry per address."""
    t = con.execute("SELECT assigned_to FROM ticket WHERE ticket_id=?", (ticket_id,)).fetchone()
    people = []
    rv = con.execute("SELECT user_id, email, supervisor FROM staff_user WHERE user_id=? AND active=1",
                     (t["assigned_to"],)).fetchone() if t and t["assigned_to"] else None
    if rv:
        people.append(("reviewer", rv["user_id"], rv["email"]))
    sup = con.execute("SELECT user_id, email FROM staff_user WHERE user_id=? AND role='supervisor' AND active=1",
                      (rv["supervisor"],)).fetchall() if rv and rv["supervisor"] else []
    if not sup:
        sup = con.execute("SELECT user_id, email FROM staff_user WHERE role='supervisor' AND active=1 "
                          "ORDER BY user_id").fetchall()
    people += [("supervisor", s["user_id"], s["email"]) for s in sup]
    out, seen = [], {}
    for kind, user, email in people:
        if not email:
            continue
        key = email.strip().lower()
        if key in seen:  # shared mailbox or reviewer who is also the supervisor
            seen[key]["roles"].append(kind)
            continue
        seen[key] = {"user": user, "email": email.strip(), "roles": [kind]}
        out.append(seen[key])
    return out


def body(ticket_id: int, waited_min: int, threshold: int, base_url: str, ref: str) -> str:
    h, m = divmod(waited_min, 60)
    return (f"A customer reply has been waiting for review for {h} h {m:02d} min "
            f"(reminder threshold: {threshold} min).\n\n"
            f"Ticket: #{ticket_id}\n"
            f"Open it here (sign-in required): {base_url.rstrip('/')}/tickets/{ticket_id}\n\n"
            f"This e-mail contains no customer details. Reference: {ref}\n")


def _still_waiting(con, rem) -> bool:
    t = con.execute("SELECT status, pending_since FROM ticket WHERE ticket_id=?", (rem["ticket_id"],)).fetchone()
    return bool(t and t["status"] in REVIEW_STATES and t["pending_since"] == rem["pending_since"])


def _set(con, rid, **kw):
    kw["updated_at"] = _iso(_utcnow())
    con.execute(f"UPDATE review_reminder SET {', '.join(f'{k}=?' for k in kw)} WHERE reminder_id=?",
                (*kw.values(), rid))


def reconcile(con, mailbox, at: datetime | None = None) -> dict[int, str]:
    """Settle uncertain rows (and rows left 'sending' by a dead worker) before anything is retried."""
    at = at or _utcnow()
    out = {}
    with con:
        con.execute("UPDATE review_reminder SET status='uncertain', last_error='worker stopped during send', "
                    "lease_owner=NULL, lease_until=NULL, updated_at=? WHERE status='sending' AND lease_until < ?",
                    (_iso(at), _iso(at)))
    for rem in con.execute("SELECT * FROM review_reminder WHERE status='uncertain'").fetchall():
        found = mailbox.contains(rem["ref"])
        with con:
            if found is True:
                _set(con, rem["reminder_id"], status="sent", sent_at=_iso(at), last_error=None)
                audit(con, rem["ticket_id"], "system", "reminder_reconciled_sent", detail={"ref": rem["ref"]})
                out[rem["reminder_id"]] = "sent"
            elif found is False:
                _set(con, rem["reminder_id"], status="retry")
                audit(con, rem["ticket_id"], "system", "reminder_reconciled_retry", detail={"ref": rem["ref"]})
                out[rem["reminder_id"]] = "retry"
            else:
                out[rem["reminder_id"]] = "uncertain"
    return out


def send_due(con, settings, mailer, mailbox, at: datetime | None = None, worker: str | None = None) -> dict[int, str]:
    at = at or _utcnow()
    worker = worker or uuid.uuid4().hex[:8]
    results = reconcile(con, mailbox, at)
    while True:
        with con:
            con.execute("BEGIN IMMEDIATE")
            rem = con.execute("SELECT * FROM review_reminder WHERE status IN ('scheduled','retry') AND due_at <= ? "
                              "ORDER BY due_at, reminder_id LIMIT 1", (_iso(at),)).fetchone()
            if rem is None:
                break
            rid = rem["reminder_id"]
            if not _still_waiting(con, rem):  # approved, rejected or re-opened since: no reminder
                _set(con, rid, status="cancelled", last_error="ticket no longer awaiting review")
                audit(con, rem["ticket_id"], "system", "reminder_cancelled")
                results[rid] = "cancelled"
                continue
            to = recipients(con, rem["ticket_id"])
            if not to:
                _set(con, rid, status="failed", last_error="no reviewer or supervisor address")
                audit(con, rem["ticket_id"], "system", "reminder_failed", detail="no recipients")
                results[rid] = "failed"
                continue
            _set(con, rid, status="sending", attempts=rem["attempts"] + 1, lease_owner=worker,
                 lease_until=_iso(at + timedelta(seconds=LEASE_SECONDS)), recipients_json=json.dumps(to))
        waited = int((at - datetime.fromisoformat(rem["pending_since"])).total_seconds() // 60)
        text = body(rem["ticket_id"], waited, settings.review_reminder_minutes, settings.app_base_url, rem["ref"])
        try:
            mailer.send([p["email"] for p in to], SUBJECT, text)
            status, err = "sent", None
        except UncertainSMTPError as e:
            status, err = "uncertain", f"uncertain: {e}"
        except PreSendSMTPError as e:
            status, err = ("retry" if rem["attempts"] + 1 < MAX_ATTEMPTS else "failed"), str(e)
        with con:
            _set(con, rid, status=status, last_error=err, lease_owner=None, lease_until=None,
                 **({"sent_at": _iso(at)} if status == "sent" else {}))
            audit(con, rem["ticket_id"], "system", f"reminder_{status}",
                  detail={"to": [p["user"] for p in to], "ref": rem["ref"], "error": err})
        results[rid] = status
        if status in ("retry", "uncertain"):
            break  # leave further work to the next tick
    return results


def tick(con, settings, mailer=None, mailbox=None, at: datetime | None = None) -> dict:
    """One worker cycle: assign new review tickets, schedule overdue reminders, send them."""
    from app.tickets.review import assign_unassigned
    mailer = mailer or SMTPMailer(settings.smtp_host, settings.smtp_port, settings.reminder_from)
    mailbox = mailbox or SimulatorMailbox(settings.smtp_mailbox_url)
    assigned = assign_unassigned(con)
    scheduled = schedule_due(con, settings.review_reminder_minutes, at)
    sent = send_due(con, settings, mailer, mailbox, at)
    return {"assigned": assigned, "scheduled": scheduled, "sent": sent}
