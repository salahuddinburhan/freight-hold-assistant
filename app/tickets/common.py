"""Shared pieces for Phase 5: statuses, staff permissions (server side), audit, chat links."""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from datetime import datetime, timezone

NEW, PENDING, MANUAL, APPROVED, SENT, REJECTED, CLOSED = (
    "NEW", "PENDING_REVIEW", "MANUAL_REPLY_NEEDED", "APPROVED", "SENT", "REJECTED", "CLOSED")
OPEN_FOR_REVIEW = (PENDING, MANUAL)

# Role -> allowed actions (Phase 6 matrix). Enforced in the service functions, so every caller
# (CLI, web screens, JSON endpoints, chatbot) is checked on the server. Ticket actions are also
# checked per ticket with `require_ticket()`: ops act only inside their own queue (tickets assigned
# to them, or not yet assigned); supervisors see every ticket. Admin manages users, chat links and
# procedure uploads and can never approve or open tickets.
_REVIEW = {"view", "edit", "reply", "approve", "reject", "close", "reconcile", "reveal"}
_READ = {"search", "chat"}
ROLE_ACTIONS: dict[str, set[str]] = {
    "ops": _REVIEW | _READ,
    "supervisor": _REVIEW | _READ | {"view_all", "reassign", "overdue", "audit"},
    "admin": _READ | {"link_chat", "manage_users", "upload_procedure", "audit", "retention"},
}
ROLES = tuple(ROLE_ACTIONS)


class PermissionDenied(PermissionError):
    pass


class Conflict(RuntimeError):
    """The ticket changed under the caller (another approval, an edit, a send)."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def audit(con: sqlite3.Connection, ticket_id, actor: str, action: str, *, role=None, frm=None, to=None,
          version=None, sha256=None, detail=None):
    con.execute(
        "INSERT INTO ticket_audit(ticket_id,ts,actor,role,action,from_status,to_status,version,sha256,detail)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (ticket_id, now(), actor, role, action, frm, to, version, sha256,
         json.dumps(detail, ensure_ascii=False) if isinstance(detail, (dict, list)) else detail))


def require(con: sqlite3.Connection, user: str, action: str, ticket_id=None) -> str:
    """Return the user's current role if allowed; otherwise record the refusal and raise."""
    r = con.execute("SELECT role, active FROM staff_user WHERE user_id=?", (user,)).fetchone()
    role = r["role"] if r else None
    if not r or not r["active"] or action not in ROLE_ACTIONS.get(role, set()):
        with con:
            audit(con, ticket_id, user or "?", "denied", role=role, detail=action)
        raise PermissionDenied(f"{user!r} ({role or 'unknown'}) may not {action}")
    return role


REVIEW_STATES = (PENDING, MANUAL)  # "awaiting review": a draft to approve, or a reply to write


def review_scope(role: str, user: str) -> tuple[str, list]:
    """SQL condition for the tickets this user reviews. Used by the count AND the list."""
    if role == "supervisor":
        return "1=1", []
    if role == "ops":
        return "(assigned_to=? OR assigned_to IS NULL)", [user]
    return "0=1", []


def in_scope(con: sqlite3.Connection, user: str, role: str, ticket_id) -> bool:
    cond, params = review_scope(role, user)
    return con.execute(f"SELECT 1 FROM ticket WHERE ticket_id=? AND {cond}", (ticket_id, *params)).fetchone() is not None


class NotFound(KeyError):
    """A ticket that does not exist or is outside the caller's queue (same answer for both)."""


def require_ticket(con: sqlite3.Connection, user: str, action: str, ticket_id) -> str:
    """Role check plus resource check. Out-of-queue and missing tickets look the same to the caller."""
    role = require(con, user, action, ticket_id)
    if not in_scope(con, user, role, ticket_id):
        with con:
            audit(con, ticket_id, user, "denied", role=role, detail=f"{action}: outside queue")
        raise NotFound(f"ticket {ticket_id} not found")
    return role


def add_staff(con: sqlite3.Connection, user: str, role: str, by: str | None, *, email: str | None = None,
              supervisor: str | None = None, password: str | None = None):
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    empty = con.execute("SELECT COUNT(*) FROM staff_user").fetchone()[0] == 0
    if not empty:  # bootstrap: the very first user may be created without an admin
        require(con, by or "", "manage_users")
    if supervisor and not con.execute("SELECT 1 FROM staff_user WHERE user_id=? AND role='supervisor'",
                                      (supervisor,)).fetchone():
        raise ValueError("supervisor must be an existing supervisor account")
    old = con.execute("SELECT role, active FROM staff_user WHERE user_id=?", (user,)).fetchone()
    with con:
        con.execute("INSERT INTO staff_user(user_id,role,active,created_at,created_by,email,supervisor) "
                    "VALUES (?,?,1,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET role=excluded.role, active=1, "
                    "email=COALESCE(excluded.email, email), supervisor=COALESCE(excluded.supervisor, supervisor)",
                    (user, role, now(), by, email, supervisor))
        if password:
            from app.auth import hash_password
            con.execute("UPDATE staff_user SET password_hash=? WHERE user_id=?", (hash_password(password), user))
        detail = {"user": user, "role": role}
        if old and old["role"] != role:
            detail["from_role"] = old["role"]
        audit(con, None, by or "bootstrap", "staff_role_change" if old else "staff_add", detail=detail)
    if old and old["role"] != role:  # a role change ends the user's open sessions
        with con:
            con.execute("DELETE FROM staff_session WHERE user_id=?", (user,))


def deactivate_staff(con: sqlite3.Connection, admin: str, user: str):
    require(con, admin, "manage_users")
    if user == admin:
        raise ValueError("you cannot deactivate your own account")
    with con:
        n = con.execute("UPDATE staff_user SET active=0 WHERE user_id=?", (user,)).rowcount
        if not n:
            raise KeyError("unknown user")
        con.execute("DELETE FROM staff_session WHERE user_id=?", (user,))
        audit(con, None, admin, "staff_deactivate", role="admin", detail={"user": user})


def set_password(con: sqlite3.Connection, admin: str | None, user: str, password: str):
    """Admin sets a password; with admin=None only during bootstrap of a user that has none."""
    from app.auth import hash_password
    r = con.execute("SELECT password_hash FROM staff_user WHERE user_id=?", (user,)).fetchone()
    if r is None:
        raise KeyError("unknown user")
    if admin is not None:
        require(con, admin, "manage_users")
    elif r["password_hash"]:
        raise PermissionDenied("password already set: an admin must reset it")
    with con:
        con.execute("UPDATE staff_user SET password_hash=? WHERE user_id=?", (hash_password(password), user))
        con.execute("DELETE FROM staff_session WHERE user_id=?", (user,))
        audit(con, None, admin or "bootstrap", "staff_password_set", detail={"user": user})


# -- chats --------------------------------------------------------------------------
def chat_ref(secret: bytes, chat_id) -> str:
    return "C" + hmac.new(secret, f"tg:{chat_id}".encode(), hashlib.sha256).hexdigest()[:12]


def remember_chat(rcon: sqlite3.Connection, secret: bytes, chat_id) -> str:
    ref = chat_ref(secret, chat_id)
    rcon.execute("INSERT OR IGNORE INTO tg_chat(chat_ref, chat_id) VALUES (?,?)", (ref, str(chat_id)))
    return ref


def chat_id_for(rcon: sqlite3.Connection, ref: str) -> str | None:
    r = rcon.execute("SELECT chat_id FROM tg_chat WHERE chat_ref=?", (ref,)).fetchone()
    return r[0] if r else None


def effective_link(rcon: sqlite3.Connection, chat_id) -> str | None:
    """Party linked to a chat now: the latest admin change wins over the imported CSV seed."""
    c = rcon.execute("SELECT action, party_id FROM chat_link_change WHERE chat_id=? ORDER BY change_id DESC LIMIT 1",
                     (str(chat_id),)).fetchone()
    if c:
        return c["party_id"] if c["action"] == "link" else None
    r = rcon.execute("SELECT party_id FROM telegram_link WHERE chat_id=?", (str(chat_id),)).fetchone()
    return r["party_id"] if r else None


def change_link(con, rcon, admin: str, chat_id: str, party_id: str | None):
    require(con, admin, "link_chat")
    if party_id and not con.execute("SELECT 1 FROM party WHERE party_id=?", (party_id,)).fetchone():
        raise ValueError("unknown party")
    with rcon:
        rcon.execute("INSERT INTO chat_link_change(chat_id,party_id,action,admin,ts) VALUES (?,?,?,?,?)",
                     (str(chat_id), party_id, "link" if party_id else "unlink", admin, now()))
    with con:  # audit without the chat id itself
        audit(con, None, admin, "chat_link" if party_id else "chat_unlink", role="admin",
              detail={"party_id": party_id})
