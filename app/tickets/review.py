"""Staff review: queue, edits, approval of an exact reply version, rejection, closing.

Every function checks the caller's current role in `staff_user` (server side) before acting.
Approval binds to (ticket, version, sha256 of the text). Approval and the outgoing record are
written in one transaction, and the outbox allows one record per approved version. Any edit
creates a new version and needs a fresh approval; an approval not yet picked up by the worker
is cancelled by the edit.
"""
from __future__ import annotations

import json

from datetime import datetime, timezone

from app.tickets.common import (APPROVED, CLOSED, MANUAL, PENDING, REJECTED, REVIEW_STATES, SENT, Conflict,
                                NotFound, audit, now, require, require_ticket, review_scope,
                                sha)  # noqa: F401 (require re-exported)
from app.tickets.triage import REF, TEMPLATES

ACTIVE_OUTBOX = ("sending", "uncertain", "sent")


def _ticket(con, tid):
    t = con.execute("SELECT * FROM ticket WHERE ticket_id=?", (tid,)).fetchone()
    if t is None:
        raise KeyError(f"ticket {tid} not found")
    return t


def queue(con, user: str, statuses=REVIEW_STATES) -> list[dict]:
    """Tickets in the caller's review scope. The inbox count uses the same scope and states."""
    role = require(con, user, "view")
    cond, params = review_scope(role, user)
    q = (f"SELECT ticket_id, status, intent, job_no, reason, current_version, assigned_to, received_at, pending_since "
         f"FROM ticket WHERE status IN ({','.join('?' * len(statuses))}) AND {cond} ORDER BY received_at, ticket_id")
    return [dict(r) for r in con.execute(q, (*statuses, *params))]


def pending_count(con, user: str) -> int:
    role = require(con, user, "view")
    cond, params = review_scope(role, user)
    q = f"SELECT COUNT(*) FROM ticket WHERE status IN ({','.join('?' * len(REVIEW_STATES))}) AND {cond}"
    return con.execute(q, (*REVIEW_STATES, *params)).fetchone()[0]


def _minutes_since(ts: str | None, at: datetime | None = None) -> int | None:
    if not ts:
        return None
    return int(((at or datetime.now(timezone.utc)) - datetime.fromisoformat(ts)).total_seconds() // 60)


def overdue(con, user: str, minutes: int, at: datetime | None = None) -> list[dict]:
    """Supervisor view: tickets waiting in review longer than `minutes`, with reviewer and duration."""
    require(con, user, "overdue")
    out = []
    for r in con.execute(f"SELECT ticket_id, status, assigned_to, pending_since FROM ticket WHERE status IN "
                         f"({','.join('?' * len(REVIEW_STATES))}) AND pending_since IS NOT NULL "
                         f"ORDER BY pending_since", REVIEW_STATES):
        waited = _minutes_since(r["pending_since"], at)
        if waited is not None and waited >= minutes:
            rem = con.execute("SELECT status FROM review_reminder WHERE ticket_id=? AND pending_since=?",
                              (r["ticket_id"], r["pending_since"])).fetchone()
            out.append({**dict(r), "pending_minutes": waited, "reminder": rem[0] if rem else None})
    return out


def reassign(con, user: str, tid: int, to_user: str) -> None:
    role = require_ticket(con, user, "reassign", tid)
    target = con.execute("SELECT role, active FROM staff_user WHERE user_id=?", (to_user,)).fetchone()
    if not target or not target["active"] or target["role"] not in ("ops", "supervisor"):
        raise ValueError("tickets can be assigned only to an active ops or supervisor account")
    with con:
        con.execute("BEGIN IMMEDIATE")
        t = _ticket(con, tid)
        if t["status"] not in REVIEW_STATES:
            raise Conflict(f"ticket is {t['status']}: nothing to review")
        con.execute("UPDATE ticket SET assigned_to=?, updated_at=? WHERE ticket_id=?", (to_user, now(), tid))
        audit(con, tid, user, "assign", role=role, detail={"from": t["assigned_to"], "to": to_user})


def assign_unassigned(con) -> list[tuple[int, str]]:
    """System step: give each unassigned review ticket to the active ops user with the fewest open ones."""
    done = []
    with con:
        con.execute("BEGIN IMMEDIATE")
        staff = [r[0] for r in con.execute("SELECT user_id FROM staff_user WHERE role='ops' AND active=1 "
                                           "ORDER BY user_id")]
        if not staff:
            return done
        ph = ",".join("?" * len(REVIEW_STATES))
        load = {u: 0 for u in staff}
        for u, n in con.execute(f"SELECT assigned_to, COUNT(*) FROM ticket WHERE status IN ({ph}) "
                                f"AND assigned_to IS NOT NULL GROUP BY assigned_to", REVIEW_STATES):
            if u in load:
                load[u] = n
        for (tid,) in con.execute(f"SELECT ticket_id FROM ticket WHERE status IN ({ph}) AND assigned_to IS NULL "
                                  f"ORDER BY received_at, ticket_id", REVIEW_STATES).fetchall():
            u = min(staff, key=lambda x: (load[x], x))
            load[u] += 1
            con.execute("UPDATE ticket SET assigned_to=?, updated_at=? WHERE ticket_id=? AND assigned_to IS NULL",
                        (u, now(), tid))
            audit(con, tid, "system", "assign", detail={"from": None, "to": u, "rule": "least open tickets"})
            done.append((tid, u))
    return done


def show(con, rcon, user: str, tid: int, settings=None, reveal: bool = False) -> dict:
    role = require_ticket(con, user, "reveal" if reveal else "view", tid)
    t = dict(_ticket(con, tid))
    t["evidence"] = json.loads(t.pop("evidence_json") or "{}")
    t["versions"] = [dict(r) for r in con.execute(
        "SELECT version, author_kind, author, created_at, sha256, text, citations_json FROM reply_version "
        "WHERE ticket_id=? ORDER BY version", (tid,))]
    t["approvals"] = [dict(r) for r in con.execute("SELECT * FROM approval WHERE ticket_id=? ORDER BY approval_id",
                                                   (tid,))]
    t["outbox"] = [dict(r) for r in con.execute(
        "SELECT outbox_id, version, status, attempts, tg_message_id, last_error, updated_at FROM outbox "
        "WHERE ticket_id=? ORDER BY outbox_id", (tid,))]
    t["history"] = [dict(r) for r in con.execute(
        "SELECT ts, actor, role, action, from_status, to_status, version, detail FROM ticket_audit WHERE ticket_id=? "
        "ORDER BY audit_id", (tid,))]
    if settings is not None:  # signed page links for this reviewer (Phase 4 document server)
        from app.kb.access import make_link
        links = {}
        kb = t["evidence"].get("kb") or {}
        cites = [g["citation"] for g in kb.get("guidance", [])] + [h["citation"] for h in kb.get("historical", [])]
        for v in t["versions"]:
            for p in json.loads(v["citations_json"] or "[]"):
                for c in p.get("citations", []):
                    r = con.execute("SELECT doc_id, page FROM kb_passage WHERE passage_id=?", (c,)).fetchone()
                    if r:
                        cites.append({"doc_id": r[0], "page": r[1]})
        for c in cites:
            links[f"{c['doc_id']}#p{c['page']}"] = make_link(settings, con, user, role, c["doc_id"], c["page"])
        t["links"] = links
    if t["status"] in REVIEW_STATES and not con.execute(  # Phase 8: first open per reviewer, for review timing
            "SELECT 1 FROM ticket_audit WHERE ticket_id=? AND actor=? AND action='review_open'", (tid, user)).fetchone():
        with con:
            audit(con, tid, user, "review_open", role=role)
    if reveal:
        from app.tickets.intake import raw_message
        t["message_original"] = raw_message(rcon, t["inbound_key"])
        with con:
            audit(con, tid, user, "reveal_message", role=role)
    return t


def _new_version(con, tid, user, role, text, kind, base_version):
    t = _ticket(con, tid)
    if t["status"] in (SENT, CLOSED):
        raise Conflict(f"ticket is {t['status']}")
    if base_version != t["current_version"]:
        raise Conflict(f"reply changed: current version is {t['current_version']}, not {base_version}")
    busy = con.execute(f"SELECT status FROM outbox WHERE ticket_id=? AND status IN ({','.join('?' * len(ACTIVE_OUTBOX))})",
                       (tid, *ACTIVE_OUTBOX)).fetchone()
    if busy:
        raise Conflict(f"a reply is already {busy[0]}: it cannot be edited")
    text = (text or "").strip()
    if not text:
        raise ValueError("empty reply")
    if len(text) > 4000:
        raise ValueError("reply longer than one Telegram message")
    v = (t["current_version"] or 0) + 1
    cancelled = con.execute("UPDATE outbox SET status='cancelled', updated_at=? WHERE ticket_id=? "
                            "AND status IN ('queued','retry')", (now(), tid)).rowcount
    con.execute("INSERT INTO reply_version(ticket_id,version,text,sha256,author_kind,author,based_on,created_at) "
                "VALUES (?,?,?,?,?,?,?,?)", (tid, v, text, sha(text), kind, user, base_version, now()))
    # a new review episode starts only when the ticket was not already waiting for review
    con.execute("UPDATE ticket SET status=?, current_version=?, updated_at=?, pending_since=CASE WHEN ? THEN "
                "pending_since ELSE ? END WHERE ticket_id=?",
                (PENDING, v, now(), t["status"] in REVIEW_STATES and t["pending_since"] is not None, now(), tid))
    audit(con, tid, user, kind, role=role, frm=t["status"], to=PENDING, version=v, sha256=sha(text),
          detail={"based_on": base_version, "cancelled_approval": bool(cancelled)})
    return v


def edit(con, user: str, tid: int, text: str, base_version: int | None) -> int:
    """Edit the current draft (or write one for a manual ticket). Always needs a fresh approval."""
    role = require_ticket(con, user, "edit", tid)
    with con:
        con.execute("BEGIN IMMEDIATE")
        kind = "staff_edit" if base_version else "staff_manual"
        return _new_version(con, tid, user, role, text, kind, base_version)


def reply_template(con, user: str, tid: int, template: str, base_version: int | None) -> int:
    role = require_ticket(con, user, "reply", tid)
    if template not in TEMPLATES:
        raise ValueError(f"template must be one of {sorted(TEMPLATES)}")
    with con:
        con.execute("BEGIN IMMEDIATE")
        return _new_version(con, tid, user, role, TEMPLATES[template], "template", base_version)


def approve(con, user: str, tid: int, version: int) -> int:
    """Approve exactly `version`; writes approval + outbox together. Returns the outbox id."""
    role = require_ticket(con, user, "approve", tid)
    with con:
        con.execute("BEGIN IMMEDIATE")  # serialises concurrent approvals
        t = _ticket(con, tid)
        if t["status"] != PENDING:
            raise Conflict(f"ticket is {t['status']}, not {PENDING}")
        if version != t["current_version"]:
            raise Conflict(f"version {version} is not the current reply (v{t['current_version']})")
        rv = con.execute("SELECT text, sha256 FROM reply_version WHERE ticket_id=? AND version=?",
                         (tid, version)).fetchone()
        if rv is None or sha(rv["text"]) != rv["sha256"]:
            raise Conflict("reply text does not match its recorded hash")
        if t["party_id"] is None and REF.search(rv["text"]):
            raise Conflict("unlinked chat: the reply may not contain shipment references")
        ts = now()
        aid = con.execute("INSERT INTO approval(ticket_id,version,sha256,reviewer,reviewer_role,approved_at) "
                          "VALUES (?,?,?,?,?,?)", (tid, version, rv["sha256"], user, role, ts)).lastrowid
        oid = con.execute("INSERT INTO outbox(ticket_id,version,sha256,approval_id,chat_ref,status,next_attempt_at,"
                          "created_at,updated_at) VALUES (?,?,?,?,?,'queued',?,?,?)",
                          (tid, version, rv["sha256"], aid, t["chat_ref"], ts, ts, ts)).lastrowid
        con.execute("UPDATE ticket SET status=?, updated_at=? WHERE ticket_id=?", (APPROVED, ts, tid))
        audit(con, tid, user, "approve", role=role, frm=PENDING, to=APPROVED, version=version, sha256=rv["sha256"],
              detail={"outbox_id": oid})
    return oid


def reject(con, user: str, tid: int, reason: str) -> None:
    role = require_ticket(con, user, "reject", tid)
    with con:
        con.execute("BEGIN IMMEDIATE")
        t = _ticket(con, tid)
        if t["status"] == APPROVED:
            if con.execute("SELECT 1 FROM outbox WHERE ticket_id=? AND status NOT IN ('queued','retry','cancelled',"
                           "'blocked','failed')", (tid,)).fetchone():
                raise Conflict("the approved reply is already being sent")
            con.execute("UPDATE outbox SET status='cancelled', updated_at=? WHERE ticket_id=? "
                        "AND status IN ('queued','retry')", (now(), tid))
        elif t["status"] != PENDING:
            raise Conflict(f"ticket is {t['status']}: nothing to reject")
        con.execute("UPDATE ticket SET status=?, reason=?, updated_at=? WHERE ticket_id=?",
                    (REJECTED, f"rejected: {reason}", now(), tid))
        audit(con, tid, user, "reject", role=role, frm=t["status"], to=REJECTED, version=t["current_version"],
              detail=reason)


def close(con, user: str, tid: int, note: str = "") -> None:
    role = require_ticket(con, user, "close", tid)
    with con:
        con.execute("BEGIN IMMEDIATE")
        t = _ticket(con, tid)
        if t["status"] not in (SENT, REJECTED, MANUAL, PENDING):
            raise Conflict(f"ticket is {t['status']}: resolve the reply first")
        con.execute("UPDATE ticket SET status=?, updated_at=? WHERE ticket_id=?", (CLOSED, now(), tid))
        audit(con, tid, user, "close", role=role, frm=t["status"], to=CLOSED, detail=note)


def audit_log(con, user: str, tid: int | None = None) -> list[dict]:
    """Supervisors read every record; admins read only account, link and procedure records."""
    role = require(con, user, "audit", tid) if tid is None else require_ticket(con, user, "audit", tid)
    q = "SELECT * FROM ticket_audit" + (" WHERE ticket_id=?" if tid else "")
    if role == "admin":
        q += " WHERE ticket_id IS NULL"
    return [dict(r) for r in con.execute(q + " ORDER BY audit_id", (tid,) if tid else ())]


def masked_audit_export(con) -> list[dict]:
    """Audit rows for submission material: no message text, no chat ids, details trimmed of identifiers."""
    rows = []
    for r in con.execute("SELECT a.audit_id, a.ticket_id, a.ts, a.actor, a.role, a.action, a.from_status, a.to_status,"
                         " a.version, substr(a.sha256,1,12) AS sha12 FROM ticket_audit a ORDER BY audit_id"):
        rows.append(dict(r))
    return rows
