"""Telegram intake: one long-polling consumer, durable update log, one ticket per update.

1. `poll_once()` calls getUpdates from the stored checkpoint, writes every update to the
   restricted `tg_update` table (unique on bot id + update id) and advances the checkpoint
   in the same transaction. A crash before the commit means Telegram resends the updates;
   a replayed update is ignored by the unique key.
2. `ingest_pending()` turns recorded updates into tickets (status NEW). The ticket's
   `inbound_key` is unique, so a crash between the two databases' commits cannot create a
   second ticket for the same update.
3. `triage_new()` (app.tickets.triage) moves NEW tickets to Pending Review or Manual Reply Needed.
"""
from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import time
import uuid

from app.privacy import PrivacyGateway
from app.telegram import TelegramClient
from app.tickets.common import NEW, audit, now, remember_chat


class LeaseHeld(RuntimeError):
    pass


def acquire_lease(rcon: sqlite3.Connection, name: str, ttl: float = 90.0, owner: str | None = None) -> str:
    """Single consumer: refuse to start while another live process holds the lease."""
    owner = owner or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
    t = time.time()
    with rcon:
        rcon.execute("BEGIN IMMEDIATE")
        r = rcon.execute("SELECT owner, until FROM worker_lease WHERE name=?", (name,)).fetchone()
        if r and r["owner"] != owner and r["until"] > t:
            raise LeaseHeld(f"{name} is already running ({r['owner']})")
        rcon.execute("INSERT INTO worker_lease(name,owner,until) VALUES (?,?,?) "
                     "ON CONFLICT(name) DO UPDATE SET owner=excluded.owner, until=excluded.until", (name, owner, t + ttl))
    return owner


def release_lease(rcon, name: str, owner: str):
    with rcon:
        rcon.execute("DELETE FROM worker_lease WHERE name=? AND owner=?", (name, owner))


def bot_identity(client: TelegramClient) -> str:
    return str(client.get_me()["id"])


def record_updates(rcon: sqlite3.Connection, bot_id: str, updates: list[dict]) -> int:
    """Store updates and move the checkpoint past them, atomically. Returns how many were new."""
    if not updates:
        return 0
    new = 0
    with rcon:
        for u in updates:
            msg = u.get("message") or u.get("edited_message") or {}
            chat = (msg.get("chat") or {}).get("id")
            cur = rcon.execute(
                "INSERT OR IGNORE INTO tg_update(bot_id,update_id,chat_id,raw_json,received_at) VALUES (?,?,?,?,?)",
                (bot_id, int(u["update_id"]), str(chat) if chat is not None else None,
                 json.dumps(u, ensure_ascii=False), now()))
            new += cur.rowcount
        nxt = max(int(u["update_id"]) for u in updates) + 1
        rcon.execute("INSERT INTO tg_checkpoint(bot_id,next_offset,updated_at) VALUES (?,?,?) "
                     "ON CONFLICT(bot_id) DO UPDATE SET next_offset=MAX(next_offset, excluded.next_offset), "
                     "updated_at=excluded.updated_at", (bot_id, nxt, now()))
    return new


def checkpoint(rcon, bot_id: str) -> int | None:
    r = rcon.execute("SELECT next_offset FROM tg_checkpoint WHERE bot_id=?", (bot_id,)).fetchone()
    return r[0] if r else None


def poll_once(rcon, client: TelegramClient, bot_id: str, timeout: int = 0) -> int:
    updates = client.get_updates(checkpoint(rcon, bot_id), timeout=timeout)
    return record_updates(rcon, bot_id, updates)


# profile values that are placeholders or organisations, not a person's name (e.g. the simulator's "Customer")
_GENERIC = {"CUSTOMER", "CLIENT", "USER", "TELEGRAM", "GUEST", "UNKNOWN", "TEST", "BOT", "SUPPORT", "ADMIN",
            "OFFICE", "SALES", "ACCOUNT", "ACCOUNTS", "SHIPPING", "LOGISTICS", "IMPORT", "EXPORT"}


def _plausible_name(n: str) -> bool:
    from app.ingest.evidence import _ORG
    from app.privacy import _NOT_NAMES
    words = (n or "").split()
    return (len(n.strip()) >= 3 and 1 <= len(words) <= 5
            and all(re.fullmatch(r"[^\W\d_][^\W\d_'’.-]*(?:['’.-][^\W\d_]+)*\.?", w) for w in words)
            and not any(w.upper().strip(".") in _GENERIC | _NOT_NAMES for w in words) and not _ORG.search(n))


def remember_sender(rcon: sqlite3.Connection, gw: PrivacyGateway, msg: dict) -> None:
    """Phase 7: the sender's Telegram profile name joins the restricted name list, so a customer who
    signs a message with it is masked (and later leak scans can detect it). Stored in pii.db only."""
    frm = msg.get("from") or {}
    full = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x).strip()
    names = [n for n in {full, frm.get("first_name") or "", frm.get("last_name") or ""} if _plausible_name(n)]
    for n in names:
        rcon.execute("INSERT OR IGNORE INTO known_person(name_key,name,source) VALUES (?,?,?)",
                     (" ".join(n.upper().split()), n, "telegram:sender"))
    if names:
        gw.add_names(names)


def ingest_pending(con: sqlite3.Connection, rcon: sqlite3.Connection, gw: PrivacyGateway) -> list[int]:
    """Create one NEW ticket per recorded, unprocessed message update."""
    created = []
    rows = rcon.execute("SELECT bot_id, update_id, chat_id, raw_json FROM tg_update WHERE processed_at IS NULL "
                        "ORDER BY bot_id, update_id").fetchall()
    for r in rows:
        u = json.loads(r["raw_json"])
        key = f"{r['bot_id']}:{r['update_id']}"
        msg = u.get("message")
        if msg is None or r["chat_id"] is None:  # edits and other update kinds do not open tickets
            with rcon:
                rcon.execute("UPDATE tg_update SET processed_at=?, note=? WHERE bot_id=? AND update_id=?",
                             (now(), "ignored: not a new message", r["bot_id"], r["update_id"]))
            continue
        if (msg.get("chat") or {}).get("type", "private") != "private":
            note = "group chat"
        else:
            note = None
        with rcon:
            ref = remember_chat(rcon, gw.secret, r["chat_id"])
            remember_sender(rcon, gw, msg)
        text = msg.get("text") or msg.get("caption")
        masked = gw.mask_text(text) if text else "[non-text message]"
        ts = now()
        with con:
            cur = con.execute(
                "INSERT OR IGNORE INTO ticket(inbound_key,chat_ref,received_at,message_masked,status,reason,"
                "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (key, ref, ts, masked, NEW, note, ts, ts))
            tid = con.execute("SELECT ticket_id FROM ticket WHERE inbound_key=?", (key,)).fetchone()[0]
            if cur.rowcount:
                audit(con, tid, "telegram", "intake", to=NEW, detail={"update": key})
                created.append(tid)
        with rcon:
            rcon.execute("UPDATE tg_update SET processed_at=?, ticket_id=? WHERE bot_id=? AND update_id=?",
                         (now(), tid, r["bot_id"], r["update_id"]))
    return created


def raw_message(rcon, inbound_key: str) -> str | None:
    """Unmasked customer text, for authorised staff only (re-identification stays local)."""
    bot, upd = inbound_key.split(":")
    r = rcon.execute("SELECT raw_json FROM tg_update WHERE bot_id=? AND update_id=?", (bot, int(upd))).fetchone()
    return ((json.loads(r[0]).get("message") or {}).get("text")) if r else None
