"""Phase 6 staff sign-in: password hashes and server-side sessions.

Passwords are stored as PBKDF2-SHA256 hashes with a per-user salt. A session is a random token
in an HttpOnly, SameSite=Strict cookie; only its SHA-256 is stored. Every request re-reads the
user's role and active flag from `staff_user`, so a role change or deactivation applies at once.
Each session carries a CSRF token that every POST must repeat.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

ITERATIONS = 200_000
SESSION_HOURS = 8


def hash_password(password: str) -> str:
    if len(password or "") < 8:
        raise ValueError("password must have at least 8 characters")
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    try:
        _, it, salt, dk = (stored or "").split("$")
        got = hashlib.pbkdf2_hmac("sha256", (password or "").encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(got.hex(), dk)
    except ValueError:
        hashlib.pbkdf2_hmac("sha256", b"x", b"y" * 16, ITERATIONS)  # same cost for unknown users
        return False


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


LOCK_FAILURES = 5          # Phase 7: failed attempts per account ...
LOCK_MINUTES = 15          # ... within this window lock the account for the rest of the window


def locked(con: sqlite3.Connection, user: str) -> bool:
    since = (_now() - timedelta(minutes=LOCK_MINUTES)).isoformat(timespec="seconds")
    # failures in the window since the last successful sign-in or password reset (by audit order)
    n = con.execute("SELECT COUNT(*) FROM ticket_audit WHERE actor=? AND action='sign_in_failed' AND ts>=? "
                    "AND audit_id > COALESCE((SELECT MAX(audit_id) FROM ticket_audit WHERE (actor=? AND action="
                    "'sign_in') OR (action='staff_password_set' AND detail=?)), 0)",
                    (user, since, user, json.dumps({"user": user}))).fetchone()[0]
    return n >= LOCK_FAILURES


def sign_in(con: sqlite3.Connection, user: str, password: str) -> tuple[str, str] | None:
    """(session token, csrf token) for a valid active user, else None. Attempts are audited.

    Phase 7: an unknown user name is audited as 'unknown' (a mistyped password in the user field
    must not end up in the audit log); after LOCK_FAILURES failures within LOCK_MINUTES the
    account is refused even with the right password, with the same answer as a wrong password."""
    from app.tickets.common import audit
    r = con.execute("SELECT role, active, password_hash FROM staff_user WHERE user_id=?", (user,)).fetchone()
    actor = user if r else "unknown"
    if r and locked(con, user):
        verify_password(password, None)  # same cost as a real check
        with con:
            audit(con, None, actor, "sign_in_locked")
        return None
    ok = bool(r and r["active"] and verify_password(password, r["password_hash"]))
    with con:
        audit(con, None, actor, "sign_in" if ok else "sign_in_failed", role=r["role"] if ok else None)
        if not ok:
            return None
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(16)
        con.execute("INSERT INTO staff_session(token_sha,user_id,csrf,created_at,expires_at) VALUES (?,?,?,?,?)",
                    (_sha(token), user, csrf, _now().isoformat(timespec="seconds"),
                     (_now() + timedelta(hours=SESSION_HOURS)).isoformat(timespec="seconds")))
    return token, csrf


def session_user(con: sqlite3.Connection, token: str | None) -> dict | None:
    """{user, role, csrf} for a live session of an active user; None otherwise."""
    if not token:
        return None
    r = con.execute("SELECT s.user_id, s.csrf, s.expires_at, u.role, u.active FROM staff_session s "
                    "JOIN staff_user u ON u.user_id=s.user_id WHERE s.token_sha=?", (_sha(token),)).fetchone()
    if not r or not r["active"] or r["expires_at"] < _now().isoformat(timespec="seconds"):
        return None
    return {"user": r["user_id"], "role": r["role"], "csrf": r["csrf"]}


def sign_out(con: sqlite3.Connection, token: str | None):
    if token:
        with con:
            con.execute("DELETE FROM staff_session WHERE token_sha=?", (_sha(token),))
