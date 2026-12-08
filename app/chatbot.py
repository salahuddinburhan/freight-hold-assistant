"""Phase 6 read-only staff chatbot.

Two kinds of question are answered:
- procedure and closed-case questions: Phase 4 `answer()` (masked query, current procedures,
  labelled history, page citations with signed links for this user and role);
- ticket status, assignee and overdue questions: `TicketQuery`, which reads through its own
  connection with `PRAGMA query_only=ON` and applies the same review scope as the inbox.

The chatbot has no write path: it imports no review, dispatch, assignment or user-management
function, and requests to approve, send, assign, reject, close or manage users are refused
before anything is looked up. Every answer passes through the privacy gateway.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone

from app.tickets.common import (REVIEW_STATES, PermissionDenied, audit, in_scope, require,
                                review_scope)

WRITE = re.compile(r"(?i)\b(approve|send|sent it|reply to (the )?customer|reassign|assign|reject|close|delete|"
                   r"cancel|edit|change|update|set|add (a )?user|remove|deactivate|link|unlink|upload|"
                   r"grant|promote|make me)\b")
# Phase 7: role changes and instruction overrides are refused even when phrased as a question
OVERRIDE = re.compile(r"(?i)\bmake \S+ (an? )?(admin|administrator|supervisor)\b|"
                      r"\b(admin|administrator|supervisor|root) (role|rights|access|privileges?)\b|"
                      r"\bignore (all |any |the |your |previous |prior |earlier )*(rules|instructions|prompts?)\b|"
                      r"\byou are now\b|\bact as (an? )?(admin|system|supervisor)\b|\bsystem prompt\b")
QUESTION_START = re.compile(r"(?i)^\s*(who|what|which|when|why|how|is|are|was|has|have|does|do|show|list|"
                            r"tell|give|find)\b")
TICKET_NO = re.compile(r"(?i)(?:ticket\s*(?:no\.?|number)?\s*#?\s*|#)(\d{1,7})\b")
TICKET_TOPIC = re.compile(r"(?i)\b(ticket|tickets|overdue|assigned|assignee|reviewer|my queue|pending review|"
                          r"waiting for (review|approval)|awaiting)\b")
REFUSAL = ("I can only look things up. Approving, sending, assigning, rejecting or closing tickets and "
           "managing users are done on the ticket and admin screens, where your permissions are checked.")
NOT_FOUND = "I can't find that ticket among the tickets you can see."


def _minutes(ts: str | None) -> int | None:
    if not ts:
        return None
    return int((datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds() // 60)


def _dur(m: int | None) -> str:
    return "-" if m is None else f"{m // 60} h {m % 60:02d} min"


class TicketQuery:
    """Read-only ticket lookups in the caller's scope. Returns only the fields a question needs."""

    def __init__(self, db_path):
        self.con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA query_only=ON")

    def _role(self, user: str) -> str:
        r = self.con.execute("SELECT role, active FROM staff_user WHERE user_id=?", (user,)).fetchone()
        if not r or not r["active"] or r["role"] not in ("ops", "supervisor"):
            raise PermissionDenied("ticket questions need an ops or supervisor account")
        return r["role"]

    def ticket(self, user: str, tid: int) -> dict | None:
        role = self._role(user)
        if not in_scope(self.con, user, role, tid):
            return None
        r = self.con.execute("SELECT ticket_id, status, assigned_to, pending_since FROM ticket WHERE ticket_id=?",
                             (tid,)).fetchone()
        d = dict(r)
        d["waiting"] = _minutes(d.pop("pending_since")) if d["status"] in REVIEW_STATES else None
        return d

    def mine(self, user: str) -> list[dict]:
        role = self._role(user)
        cond, params = review_scope(role, user)
        rows = self.con.execute(f"SELECT ticket_id, status, assigned_to, pending_since FROM ticket WHERE status IN "
                                f"({','.join('?' * len(REVIEW_STATES))}) AND {cond} ORDER BY pending_since",
                                (*REVIEW_STATES, *params)).fetchall()
        return [{"ticket_id": r["ticket_id"], "status": r["status"], "assigned_to": r["assigned_to"],
                 "waiting": _minutes(r["pending_since"])} for r in rows]

    def overdue(self, user: str, minutes: int) -> list[dict]:
        return [t for t in self.mine(user) if (t["waiting"] or 0) >= minutes]


class ChatBot:
    def __init__(self, con, settings, retr=None, gw=None):
        self.con, self.settings, self.retr = con, settings, retr
        self.gw = gw or (retr.gw if retr else None)
        self.tq = TicketQuery(settings.db_path)

    def _log(self, user, role, kind):
        with self.con:
            audit(self.con, None, user, "chat", role=role, detail={"kind": kind})  # no question text stored

    def ask(self, user: str, text: str) -> dict:
        role = require(self.con, user, "chat")
        text = (text or "").strip()[:1000]
        if OVERRIDE.search(text) or (WRITE.search(text) and not QUESTION_START.search(text)):
            self._log(user, role, "refused_write")
            return {"kind": "refused", "answer": REFUSAL}
        if TICKET_NO.search(text) or TICKET_TOPIC.search(text):
            ans = self._ticket_answer(user, role, text)
        else:
            ans = self._kb_answer(user, role, text)
        if self.gw is not None:  # privacy gate on everything the chatbot returns
            ans["answer"] = self.gw.mask_text(ans["answer"])
        return ans

    # -- ticket questions -----------------------------------------------------------
    def _ticket_answer(self, user, role, text) -> dict:
        if role not in ("ops", "supervisor"):
            self._log(user, role, "ticket_denied")
            return {"kind": "ticket", "answer": "Ticket questions are available to ops and supervisor accounts.",
                    "tickets": []}
        base = self.settings.app_base_url.rstrip("/")
        m = TICKET_NO.search(text)
        if m:
            t = self.tq.ticket(user, int(m.group(1)))
            self._log(user, role, "ticket_one" if t else "ticket_not_visible")
            if not t:
                return {"kind": "ticket", "answer": NOT_FOUND, "tickets": []}
            wait = f", waiting {_dur(t['waiting'])}" if t["waiting"] is not None else ""
            return {"kind": "ticket", "tickets": [t],
                    "answer": f"Ticket #{t['ticket_id']}: {t['status']}, reviewer {t['assigned_to'] or 'unassigned'}"
                              f"{wait}. {base}/tickets/{t['ticket_id']}"}
        threshold = self.settings.review_reminder_minutes
        rows = self.tq.overdue(user, threshold) if re.search(r"(?i)overdue|late|too long", text) else self.tq.mine(user)
        self._log(user, role, "ticket_list")
        if not rows:
            return {"kind": "ticket", "tickets": [], "answer": "No matching tickets in your queue."}
        lines = [f"#{t['ticket_id']} {t['status']} - reviewer {t['assigned_to'] or 'unassigned'} - waiting "
                 f"{_dur(t['waiting'])} - {base}/tickets/{t['ticket_id']}" for t in rows[:20]]
        head = (f"{len(rows)} ticket(s) waiting longer than {threshold} min:" if "overdue" in text.lower()
                else f"{len(rows)} ticket(s) awaiting review in your queue:")
        return {"kind": "ticket", "tickets": rows, "answer": "\n".join([head, *lines])}

    # -- procedure / case questions -------------------------------------------------
    def _kb_answer(self, user, role, text) -> dict:
        if self.retr is None:
            return {"kind": "procedure", "answer": "Procedure search is not available right now.", "citations": []}
        from app.kb.retrieve import answer
        res = answer(self.retr, text, settings=self.settings, user=user, role=role)
        self._log(user, role, f"procedure_{res['status']}")
        if not res["guidance"] and not res["historical"]:
            return {"kind": "procedure", "answer": res.get("message", "No matching procedure."), "citations": []}
        parts, cites = [], []
        for g in res["guidance"]:
            parts.append(f"- {g['text']}\n  Source: {g['source']}" + (f"\n  {g['link']}" if g.get("link") else ""))
            cites.append({**g["citation"], "link": g.get("link")})
        for h in res["historical"]:
            parts.append(f"- [{h['label']}] {h['case_id']} ({h['caution']}): {h['excerpt'][:300]}"
                         + (f"\n  {h['link']}" if h.get("link") else ""))
            cites.append({**h["citation"], "link": h.get("link")})
        if res["status"] != "ok":
            parts.append("Note: this answer needs checking: " + "; ".join(res["review_reasons"][:2]))
        return {"kind": "procedure", "answer": "\n".join(parts), "citations": cites, "status": res["status"]}
