"""Durable dispatch of approved replies.

- A worker claims one outbox row at a time (status 'sending' with a lease, attempt counted).
- Before sending it rechecks: the ticket is still Approved for exactly this version and hash,
  the chat is still linked to the same customer, and that customer still owns the shipment.
  Any failure blocks the send and returns the ticket to Manual Reply Needed.
- Success records the Telegram message id; ticket -> Sent.
- A clear pre-send failure is retried with backoff up to DISPATCH_MAX_ATTEMPTS.
- An uncertain send (request written, answer lost) is never retried automatically: the row
  goes to 'uncertain' for staff reconciliation.
- On start-up (and each cycle) a 'sending' row whose lease expired means a worker died
  mid-send; it may have reached Telegram, so it is also marked 'uncertain'.
"""
from __future__ import annotations

import time
import uuid

from app.telegram import PreSendError, TelegramClient, UncertainSendError
from app.tickets.common import APPROVED, MANUAL, SENT, Conflict, audit, chat_id_for, effective_link, now, require, sha
from app.tickets.triage import REF

LEASE_SECONDS = 120


def _iso(t: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


def recover_stale(con, at: float | None = None) -> int:
    with con:
        rows = con.execute("SELECT outbox_id, ticket_id, version FROM outbox WHERE status='sending' AND lease_until<?",
                           (_iso(at or time.time()),)).fetchall()
        for r in rows:
            con.execute("UPDATE outbox SET status='uncertain', last_error=?, lease_owner=NULL, updated_at=? "
                        "WHERE outbox_id=?", ("worker stopped during send: delivery unknown", now(), r["outbox_id"]))
            con.execute("UPDATE ticket SET reason=?, updated_at=? WHERE ticket_id=?",
                        ("delivery uncertain: reconcile before resending", now(), r["ticket_id"]))
            audit(con, r["ticket_id"], "dispatcher", "send_uncertain", version=r["version"],
                  detail={"outbox_id": r["outbox_id"], "why": "stale lease after restart"})
    return len(rows)


def claim(con, owner: str, at: float | None = None):
    t = at or time.time()
    with con:
        con.execute("BEGIN IMMEDIATE")
        r = con.execute("SELECT * FROM outbox WHERE status IN ('queued','retry') AND next_attempt_at<=? "
                        "ORDER BY outbox_id LIMIT 1", (_iso(t),)).fetchone()
        if r is None:
            return None
        con.execute("UPDATE outbox SET status='sending', attempts=attempts+1, lease_owner=?, lease_until=?, "
                    "updated_at=? WHERE outbox_id=?", (owner, _iso(t + LEASE_SECONDS), now(), r["outbox_id"]))
        return con.execute("SELECT * FROM outbox WHERE outbox_id=?", (r["outbox_id"],)).fetchone()


def precheck(con, rcon, o) -> tuple[str | None, str | None, str | None]:
    """Returns (chat_id, text, problem)."""
    t = con.execute("SELECT * FROM ticket WHERE ticket_id=?", (o["ticket_id"],)).fetchone()
    if t["status"] != APPROVED or t["current_version"] != o["version"]:
        return None, None, f"ticket is {t['status']} v{t['current_version']}, outbox is for v{o['version']}"
    a = con.execute("SELECT sha256 FROM approval WHERE approval_id=?", (o["approval_id"],)).fetchone()
    rv = con.execute("SELECT text, sha256 FROM reply_version WHERE ticket_id=? AND version=?",
                     (o["ticket_id"], o["version"])).fetchone()
    if not a or not rv or not (a["sha256"] == rv["sha256"] == o["sha256"] == sha(rv["text"])):
        return None, None, "reply text differs from the approved version"
    chat_id = chat_id_for(rcon, o["chat_ref"])
    if chat_id is None:
        return None, None, "chat unknown"
    party = effective_link(rcon, chat_id)
    if t["party_id"] is not None:
        if party != t["party_id"]:
            return None, None, "chat is no longer linked to the customer of this ticket"
        if t["job_no"]:
            owner = con.execute("SELECT party_id FROM job WHERE job_no=?", (t["job_no"],)).fetchone()
            if not owner or owner[0] != t["party_id"]:
                return None, None, "shipment no longer belongs to the linked customer"
    elif REF.search(rv["text"]):
        return None, None, "unlinked chat: reply contains a shipment reference"
    return chat_id, rv["text"], None


def _finish(con, o, status, *, ticket_status=None, reason=None, msg_id=None, err=None, next_at=None, action=None,
            detail=None):
    with con:
        con.execute("UPDATE outbox SET status=?, tg_message_id=COALESCE(?, tg_message_id), last_error=?, "
                    "next_attempt_at=COALESCE(?, next_attempt_at), lease_owner=NULL, lease_until=NULL, updated_at=? "
                    "WHERE outbox_id=?", (status, msg_id, err, next_at, now(), o["outbox_id"]))
        if ticket_status or reason is not None:
            prev = con.execute("SELECT status FROM ticket WHERE ticket_id=?", (o["ticket_id"],)).fetchone()[0]
            con.execute("UPDATE ticket SET status=COALESCE(?, status), reason=?, updated_at=? WHERE ticket_id=?",
                        (ticket_status, reason, now(), o["ticket_id"]))
        else:
            prev = None
        audit(con, o["ticket_id"], "dispatcher", action or f"send_{status}", frm=prev if ticket_status else None,
              to=ticket_status, version=o["version"], sha256=o["sha256"],
              detail={"outbox_id": o["outbox_id"], "attempt": o["attempts"], **(detail or {}),
                      **({"error": err} if err else {}), **({"telegram_message_id": msg_id} if msg_id else {})})


def dispatch_one(con, rcon, client: TelegramClient, owner: str, max_attempts: int = 5, at: float | None = None):
    o = claim(con, owner, at)
    if o is None:
        return None
    chat_id, text, problem = precheck(con, rcon, o)
    if problem:
        _finish(con, o, "blocked", ticket_status=MANUAL if "ticket is" not in problem else None,
                reason=f"not sent: {problem}", err=problem)
        return "blocked"
    try:
        res = client.send_message(chat_id, text)
    except UncertainSendError as e:
        _finish(con, o, "uncertain", reason="delivery uncertain: reconcile before resending", err=str(e))
        return "uncertain"
    except PreSendError as e:
        if e.retriable and o["attempts"] < max_attempts:
            delay = min(300, 5 * 2 ** (o["attempts"] - 1))
            _finish(con, o, "retry", err=str(e), next_at=_iso((at or time.time()) + delay))
            return "retry"
        _finish(con, o, "failed", reason=f"send failed: {e}", err=str(e))
        return "failed"
    _finish(con, o, "sent", ticket_status=SENT, reason=None, msg_id=res.get("message_id"))
    return "sent"


def run(con, rcon, client, max_attempts=5, once=False, idle=2.0, stop=None):
    owner = f"dispatch:{uuid.uuid4().hex[:8]}"
    recover_stale(con)
    results = []
    while True:
        r = dispatch_one(con, rcon, client, owner, max_attempts)
        if r:
            results.append(r)
            continue
        if once or (stop and stop()):
            return results
        time.sleep(idle)
        recover_stale(con)


def reconcile(con, user: str, outbox_id: int, delivered: bool, message_id: int | None = None) -> None:
    """Staff decision for an uncertain send, after checking the chat itself."""
    o = con.execute("SELECT ticket_id FROM outbox WHERE outbox_id=?", (outbox_id,)).fetchone()
    if o is None:
        raise Conflict("only an uncertain send can be reconciled")
    from app.tickets.common import require_ticket
    role = require_ticket(con, user, "reconcile", o["ticket_id"])
    with con:
        con.execute("BEGIN IMMEDIATE")
        o = con.execute("SELECT * FROM outbox WHERE outbox_id=?", (outbox_id,)).fetchone()
        if o is None or o["status"] != "uncertain":
            raise Conflict("only an uncertain send can be reconciled")
        if delivered:
            con.execute("UPDATE outbox SET status='sent', tg_message_id=?, updated_at=? WHERE outbox_id=?",
                        (message_id, now(), outbox_id))
            con.execute("UPDATE ticket SET status=?, reason=NULL, updated_at=? WHERE ticket_id=?",
                        (SENT, now(), o["ticket_id"]))
        else:
            con.execute("UPDATE outbox SET status='retry', next_attempt_at=?, updated_at=? WHERE outbox_id=?",
                        (now(), now(), outbox_id))
            con.execute("UPDATE ticket SET reason=NULL, updated_at=? WHERE ticket_id=?", (now(), o["ticket_id"]))
        audit(con, o["ticket_id"], user, "reconcile_delivered" if delivered else "reconcile_resend", role=role,
              to=SENT if delivered else None, version=o["version"], sha256=o["sha256"],
              detail={"outbox_id": outbox_id, "telegram_message_id": message_id})
