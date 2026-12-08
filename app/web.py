"""Phase 6 staff web app (stdlib WSGI): sign-in, inbox, ticket screens, overdue view, admin, chatbot.

Every route resolves the session on the server, then calls the same service functions as the CLI
(`app.tickets.review`, `common`, `chatbot`), which apply the role matrix and the per-ticket queue
check. Screens and JSON endpoints therefore share one set of rules; hiding a link is never the
only protection. Cited PDFs are served here too, and need both a valid signed link and a signed-in
session of the same user with the same current role.

Run: python -m app.cli web  (http://127.0.0.1:8095)
"""
from __future__ import annotations

import dataclasses
import hashlib
import hmac
import html
import json
import re
import threading
from email.parser import BytesParser
from email.policy import default as email_policy
from http.cookies import SimpleCookie
from urllib.parse import parse_qs

from app.auth import session_user, sign_in, sign_out
from app.kb.access import DocServer
from app.tickets import review
from app.tickets.common import (Conflict, NotFound, PermissionDenied, add_staff, audit, change_link,
                                deactivate_staff, now, require, set_password)
from app.tickets.triage import TEMPLATES

COOKIE = "staff_session"
MAX_UPLOAD = 20 * 1024 * 1024
E = html.escape

CSS = ("body{font-family:system-ui,sans-serif;max-width:1000px;margin:1em auto;padding:0 16px;color:#1d1d1f;"
       "background:#fff}nav a{margin-right:1em}table{border-collapse:collapse;width:100%}td,th{border:1px solid "
       "#ccc;padding:4px 8px;text-align:left;vertical-align:top}pre{white-space:pre-wrap;background:#f5f5f7;"
       "padding:8px}.badge{display:inline-block;background:#0a58ca;color:#fff;border-radius:10px;padding:1px 9px}"
       ".err{color:#b00020}.muted{color:#666}textarea{width:100%}form.inline{display:inline}")


def safe_filename(name: str) -> str:
    """Phase 7: keep only the last path component, printable characters, at most 120 characters."""
    base = re.split(r"[\\/]", name or "")[-1]
    base = "".join(ch for ch in base if ch.isprintable() and ch not in '<>:"|?*').strip(" .")
    return base[:120] or "upload.pdf"


def check_pdf(fname: str, data: bytes) -> None:
    """Accepted procedure uploads: .pdf name, PDF header and end marker, 1 byte .. MAX_UPLOAD."""
    if not fname.lower().endswith(".pdf"):
        raise HTTPError(400, "only .pdf files are accepted")
    if not data or len(data) > MAX_UPLOAD:
        raise HTTPError(413 if data else 400, "file is empty or too large")
    if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-2048:]:
        raise HTTPError(400, "upload a complete PDF file")
    if re.search(rb"/(JavaScript|JS|Launch|EmbeddedFile)\b", data):
        raise HTTPError(400, "PDFs with scripts, launch actions or embedded files are not accepted")


class HTTPError(Exception):
    def __init__(self, status: int, msg: str = ""):
        super().__init__(msg)
        self.status, self.msg = status, msg


STATUS_TEXT = {200: "200 OK", 303: "303 See Other", 400: "400 Bad Request", 401: "401 Unauthorized",
               403: "403 Forbidden", 404: "404 Not Found", 405: "405 Method Not Allowed", 409: "409 Conflict",
               413: "413 Payload Too Large"}


class App:
    def __init__(self, settings, con, rcon, gw=None, retr=None):
        self.s = dataclasses.replace(settings, kb_link_base=settings.app_base_url)  # PDFs are served by this app
        self.con, self.rcon, self.gw, self.retr = con, rcon, gw, retr
        self.lock = threading.RLock()  # one shared SQLite connection: serialise requests
        self._chat = None

    # -- plumbing --------------------------------------------------------------------
    def __call__(self, environ, start_response):
        with self.lock:
            try:
                status, headers, body = self.route(environ)
            except HTTPError as e:
                status, headers, body = e.status, [], self._error_body(environ, e.status, e.msg)
            except PermissionDenied:
                status, headers, body = 403, [], self._error_body(environ, 403, "not allowed for your role")
            except (NotFound, KeyError):
                status, headers, body = 404, [], self._error_body(environ, 404, "not found")
            except Conflict as e:
                status, headers, body = 409, [], self._error_body(environ, 409, str(e))
            except ValueError as e:
                status, headers, body = 400, [], self._error_body(environ, 400, str(e))
        if isinstance(body, str):
            body = body.encode()
        if not any(h[0] == "Content-Type" for h in headers):
            ctype = "application/json" if environ.get("PATH_INFO", "").startswith("/api/") else "text/html; charset=utf-8"
            headers.append(("Content-Type", ctype))
        headers += [("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                    ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer"),
                    ("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                     "style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; form-action 'self'; "
                     "frame-ancestors 'none'")]
        start_response(STATUS_TEXT.get(status, f"{status} Error"), headers)
        return [body] if isinstance(body, bytes) else body

    def _error_body(self, environ, status, msg):
        if environ.get("PATH_INFO", "").startswith("/api/"):
            return json.dumps({"error": msg or STATUS_TEXT[status]})
        return self.page("Error", f"<p class=err>{E(STATUS_TEXT.get(status, str(status)))}: {E(msg)}</p>", None)

    def _token(self, environ):
        c = SimpleCookie(environ.get("HTTP_COOKIE", ""))
        return c[COOKIE].value if COOKIE in c else None

    def _form(self, environ) -> dict:
        n = int(environ.get("CONTENT_LENGTH") or 0)
        if n > MAX_UPLOAD:
            raise HTTPError(413, "too large")
        raw = environ["wsgi.input"].read(n) if n else b""
        ctype = environ.get("CONTENT_TYPE", "")
        if ctype.startswith("multipart/form-data"):
            msg = BytesParser(policy=email_policy).parsebytes(
                f"Content-Type: {ctype}\r\n\r\n".encode() + raw)
            out = {}
            for part in msg.iter_parts():
                name = part.get_param("name", header="content-disposition")
                if part.get_filename():
                    out[name] = (part.get_filename(), part.get_payload(decode=True) or b"")
                else:
                    out[name] = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
            return out
        if ctype.startswith("application/json"):
            return json.loads(raw or b"{}")
        return {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}

    def who(self, environ) -> dict:
        me = session_user(self.con, self._token(environ))
        if not me:
            raise HTTPError(401, "sign in first")
        return me

    def _csrf(self, me, form):
        if not hmac.compare_digest(str(form.get("csrf", "")), me["csrf"]):
            raise HTTPError(403, "missing or wrong form token")

    def page(self, title, body, me) -> str:
        nav = ""
        if me:
            links = []
            if me["role"] in ("ops", "supervisor"):
                links += ["<a href='/queue'>My queue <span class=badge id=pending-count>"
                          f"{review.pending_count(self.con, me['user'])}</span></a>"]
            if me["role"] == "supervisor":
                links.append("<a href='/overdue'>Overdue</a>")
            if me["role"] == "admin":
                links += ["<a href='/admin/users'>Users</a>", "<a href='/admin/links'>Telegram links</a>",
                          "<a href='/admin/procedures'>Procedures</a>", "<a href='/admin/audit'>Audit</a>"]
            links.append("<a href='/chat'>Assistant</a>")
            nav = (f"<nav>{''.join(links)} <span class=muted>{E(me['user'])} ({E(me['role'])})</span> "
                   f"<form class=inline method=post action='/logout'><input type=hidden name=csrf "
                   f"value='{E(me['csrf'])}'><button>Sign out</button></form></nav><hr>")
            if me["role"] in ("ops", "supervisor"):  # keep the count live while staff work
                nav += ("<script>setInterval(()=>fetch('/api/count').then(r=>r.json()).then(d=>{"
                        "const e=document.getElementById('pending-count');if(e&&d.count!==undefined)e.textContent="
                        f"d.count}}).catch(()=>{{}}),{self.s.count_refresh_seconds * 1000})</script>")
        return (f"<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,"
                f"initial-scale=1'><title>{E(title)}</title><style>{CSS}</style><body>{nav}<h2>{E(title)}</h2>"
                f"{body}</body></html>")

    @staticmethod
    def redirect(to, headers=None):
        return 303, [("Location", to), *(headers or [])], b""

    @staticmethod
    def js(obj, status=200):
        return status, [("Content-Type", "application/json")], json.dumps(obj, default=str)

    def hidden(self, me):
        return f"<input type=hidden name=csrf value='{E(me['csrf'])}'>"

    # -- routing ---------------------------------------------------------------------
    def route(self, environ):
        path, method = environ.get("PATH_INFO", "/"), environ.get("REQUEST_METHOD", "GET")
        qs = {k: v[0] for k, v in parse_qs(environ.get("QUERY_STRING", "")).items()}
        if path == "/login":
            return self.login(environ, method)
        if path.startswith("/kb/doc/"):
            return self.document(environ)
        me = self.who(environ) if path != "/" else session_user(self.con, self._token(environ))
        if path == "/":
            return self.home(me) if me else self.redirect("/login")
        form = {}
        if method == "POST":
            form = self._form(environ)
            if not form.get("csrf"):
                form["csrf"] = environ.get("HTTP_X_CSRF_TOKEN", "")
            self._csrf(me, form)  # every state-changing request repeats the session's token
        if path == "/logout" and method == "POST":
            sign_out(self.con, self._token(environ))
            return self.redirect("/login", [("Set-Cookie", f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")])
        if path == "/api/count":
            return self.js({"count": review.pending_count(self.con, me["user"]), "queue_url": "/queue"})
        if path in ("/queue", "/api/queue"):
            rows = review.queue(self.con, me["user"])
            return self.js({"count": len(rows), "tickets": rows}) if path.startswith("/api/") else self.queue_page(me, rows)
        if path.startswith("/tickets/") or path.startswith("/api/tickets/"):
            return self.ticket_routes(me, path, method, form)
        if path in ("/overdue", "/api/overdue"):
            rows = review.overdue(self.con, me["user"], int(qs.get("minutes", self.s.review_reminder_minutes)))
            return self.js({"tickets": rows}) if path.startswith("/api/") else self.overdue_page(me, rows)
        if path == "/api/search":
            require(self.con, me["user"], "search")
            if self.retr is None:
                raise HTTPError(404, "search unavailable")
            hits = self.retr.search(qs.get("q", ""), "semantic", 5,
                                    ("procedure", "case") if me["role"] in ("ops", "supervisor", "admin") else ("procedure",))
            from app.kb.access import make_link
            return self.js({"results": [{"passage_id": h.passage_id, "doc": h.doc_code, "section": h.section,
                                         "page": h.page, "link": make_link(self.s, self.con, me["user"], me["role"],
                                                                           h.doc_id, h.page)} for h in hits]})
        if path == "/chat":
            require(self.con, me["user"], "chat")
            return 200, [], self.chat_page(me)
        if path == "/api/chat" and method == "POST":
            return self.js(self.chatbot().ask(me["user"], form.get("q", "")))
        if path.startswith("/admin/") or path.startswith("/api/admin/"):
            return self.admin_routes(me, path, method, form)
        raise HTTPError(404, "no such page")

    # -- sign-in -----------------------------------------------------------------------
    def login(self, environ, method):
        msg = ""
        if method == "POST":
            f = self._form(environ)
            got = sign_in(self.con, f.get("user", ""), f.get("password", ""))
            if got:
                secure = "; Secure" if self.s.app_base_url.startswith("https://") else ""
                return self.redirect("/", [("Set-Cookie", f"{COOKIE}={got[0]}; Path=/; HttpOnly; SameSite=Strict{secure}")])
            msg = "<p class=err>Wrong user name or password.</p>"
        body = (f"{msg}<form method=post action='/login'><p>User <input name=user autocomplete=username required></p>"
                "<p>Password <input name=password type=password autocomplete=current-password required></p>"
                "<button>Sign in</button></form>")
        return 200, [], self.page("Staff sign-in", body, None)

    def home(self, me):
        if me["role"] in ("ops", "supervisor"):
            n = review.pending_count(self.con, me["user"])
            body = (f"<p><a href='/queue'><b>{n}</b> ticket(s) awaiting your review</a></p>"
                    + ("<p><a href='/overdue'>Overdue tickets</a></p>" if me["role"] == "supervisor" else ""))
        else:
            body = "<p>Manage users, Telegram customer links and procedure uploads from the menu above.</p>"
        return 200, [], self.page("Home", body, me)

    # -- tickets ----------------------------------------------------------------------
    def queue_page(self, me, rows):
        tr = "".join(f"<tr><td><a href='/tickets/{r['ticket_id']}'>#{r['ticket_id']}</a></td><td>{E(r['status'])}</td>"
                     f"<td>{E(r['intent'] or '')}</td><td>{E(r['job_no'] or '')}</td><td>{E(r['assigned_to'] or 'unassigned')}"
                     f"</td><td>{E(r['pending_since'] or '')}</td></tr>" for r in rows)
        body = (f"<p>{len(rows)} ticket(s) awaiting review.</p><table><tr><th>Ticket</th><th>Status</th><th>Request</th>"
                f"<th>Job</th><th>Reviewer</th><th>Waiting since</th></tr>{tr}</table>")
        return 200, [], self.page("Review queue", body, me)

    def overdue_page(self, me, rows):
        tr = "".join(f"<tr><td><a href='/tickets/{r['ticket_id']}'>#{r['ticket_id']}</a></td><td>{E(r['status'])}</td>"
                     f"<td>{E(r['assigned_to'] or 'unassigned')}</td><td>{r['pending_minutes'] // 60} h "
                     f"{r['pending_minutes'] % 60:02d} min</td><td>{E(r['reminder'] or '-')}</td></tr>" for r in rows)
        body = (f"<p>Waiting longer than {self.s.review_reminder_minutes} min.</p><table><tr><th>Ticket</th><th>Status"
                f"</th><th>Reviewer</th><th>Pending for</th><th>Reminder</th></tr>{tr}</table>")
        return 200, [], self.page("Overdue reviews", body, me)

    def ticket_routes(self, me, path, method, form):
        api = path.startswith("/api/")
        parts = path.strip("/").split("/")[1 if api else 0:]
        try:
            tid = int(parts[1])
        except (IndexError, ValueError):
            raise HTTPError(404, "no such ticket")
        action = parts[2] if len(parts) > 2 else None
        u = me["user"]
        if method == "GET" and action is None:
            t = review.show(self.con, self.rcon, u, tid, settings=self.s)
            return self.js(t) if api else (200, [], self.ticket_page(me, t))
        if method != "POST":
            raise HTTPError(405, "use POST")
        ver = int(form["version"]) if str(form.get("version", "")).isdigit() else None
        if action == "approve":
            review.approve(self.con, u, tid, ver)
        elif action == "reject":
            review.reject(self.con, u, tid, form.get("reason", "") or "no reason given")
        elif action == "edit":
            review.edit(self.con, u, tid, form.get("text", ""), ver)
        elif action == "template":
            review.reply_template(self.con, u, tid, form.get("template", ""), ver)
        elif action == "reassign":
            review.reassign(self.con, u, tid, form.get("to", ""))
        elif action == "close":
            review.close(self.con, u, tid, form.get("note", ""))
        else:
            raise HTTPError(404, "unknown action")
        return self.js({"ok": True, "count": review.pending_count(self.con, u)}) if api else self.redirect(f"/tickets/{tid}")

    def ticket_page(self, me, t):
        h = self.hidden(me)
        cur = next((v for v in t["versions"] if v["version"] == t["current_version"]), None)
        out = [f"<p>Status <b>{E(t['status'])}</b> · reviewer {E(t['assigned_to'] or 'unassigned')} · request "
               f"{E(t['intent'] or '-')} · job {E(t['job_no'] or '-')}</p>",
               f"<p class=muted>{E(t['reason'] or '')}</p><h3>Customer message (masked)</h3><pre>{E(t['message_masked'])}</pre>"]
        if cur:
            out.append(f"<h3>Reply v{cur['version']} ({E(cur['author_kind'])})</h3><pre>{E(cur['text'])}</pre>")
        if t["links"]:
            out.append("<h3>Cited pages</h3><ul>" + "".join(
                f"<li><a href='{E(l)}' target=_blank rel=noopener>{E(k)}</a></li>" for k, l in t["links"].items() if l) + "</ul>")
        if t["status"] in ("PENDING_REVIEW", "MANUAL_REPLY_NEEDED"):
            v = t["current_version"] or ""
            if cur and t["status"] == "PENDING_REVIEW":
                out.append(f"<form method=post action='/tickets/{t['ticket_id']}/approve'>{h}<input type=hidden "
                           f"name=version value='{v}'><button>Approve v{v} and send</button></form>")
            out.append(f"<form method=post action='/tickets/{t['ticket_id']}/edit'>{h}<input type=hidden name=version "
                       f"value='{v}'><textarea name=text rows=8>{E(cur['text'] if cur else '')}</textarea>"
                       f"<button>Save as new version</button></form>")
            opts = "".join(f"<option>{E(k)}</option>" for k in sorted(TEMPLATES))
            out.append(f"<form method=post action='/tickets/{t['ticket_id']}/template'>{h}<input type=hidden "
                       f"name=version value='{v}'><select name=template>{opts}</select><button>Use template</button></form>")
            out.append(f"<form method=post action='/tickets/{t['ticket_id']}/reject'>{h}<input name=reason "
                       f"placeholder='reason'><button>Reject</button></form>")
            if me["role"] == "supervisor":
                staff = self.con.execute("SELECT user_id FROM staff_user WHERE active=1 AND role IN ('ops','supervisor') "
                                         "ORDER BY user_id").fetchall()
                opts = "".join(f"<option>{E(r[0])}</option>" for r in staff)
                out.append(f"<form method=post action='/tickets/{t['ticket_id']}/reassign'>{h}<select name=to>{opts}"
                           f"</select><button>Reassign</button></form>")
        if me["role"] == "supervisor":
            out.append("<h3>Approval history</h3><table><tr><th>Time</th><th>Who</th><th>Action</th><th>Version</th>"
                       "<th>Status</th></tr>" + "".join(
                           f"<tr><td>{E(a['ts'])}</td><td>{E(a['actor'])}</td><td>{E(a['action'])}</td><td>"
                           f"{a['version'] or ''}</td><td>{E(a['to_status'] or '')}</td></tr>" for a in t["history"])
                       + "</table>")
        return self.page(f"Ticket #{t['ticket_id']}", "".join(out), me)

    # -- documents ------------------------------------------------------------------
    def document(self, environ):
        me = self.who(environ)
        params = {k: v[0] for k, v in parse_qs(environ.get("QUERY_STRING", "")).items()}
        if params.get("user") != me["user"] or params.get("role") != me["role"]:
            with self.con:
                audit(self.con, None, me["user"], "denied", role=me["role"], detail="document link of another user")
            raise HTTPError(403, "this link was issued to another user or role")
        captured = {}
        def sr(status, headers):
            captured["status"], captured["headers"] = int(status.split()[0]), headers
        body = DocServer(self.s, self.con)(dict(environ), sr)
        return captured["status"], [h for h in captured["headers"] if h[0] != "Cache-Control"], b"".join(body)

    # -- admin -----------------------------------------------------------------------
    def admin_routes(self, me, path, method, form):
        u = me["user"]
        api = path.startswith("/api/")
        name = path.strip("/").split("/")[-1]
        if name == "users":
            require(self.con, u, "manage_users")
            if method == "POST":
                op = form.get("op", "save")
                if op == "deactivate":
                    deactivate_staff(self.con, u, form.get("user_id", ""))
                else:
                    add_staff(self.con, form.get("user_id", "").strip(), form.get("role", ""), u,
                              email=form.get("email") or None, supervisor=form.get("supervisor") or None)
                    if form.get("password"):
                        set_password(self.con, u, form["user_id"].strip(), form["password"])
                return self.js({"ok": True}) if api else self.redirect("/admin/users")
            rows = [dict(r) for r in self.con.execute("SELECT user_id, role, active, email, supervisor FROM staff_user "
                                                      "ORDER BY user_id")]
            if api:
                return self.js({"users": rows})
            h = self.hidden(me)
            tr = "".join(f"<tr><td>{E(r['user_id'])}</td><td>{E(r['role'])}</td><td>{'yes' if r['active'] else 'no'}</td>"
                         f"<td>{E(r['email'] or '')}</td><td>{E(r['supervisor'] or '')}</td><td><form class=inline method=post>"
                         f"{h}<input type=hidden name=op value=deactivate><input type=hidden name=user_id value='{E(r['user_id'])}'>"
                         f"<button>Deactivate</button></form></td></tr>" for r in rows)
            roles = "".join(f"<option>{x}</option>" for x in ("ops", "supervisor", "admin"))
            body = (f"<table><tr><th>User</th><th>Role</th><th>Active</th><th>E-mail</th><th>Supervisor</th><th></th></tr>"
                    f"{tr}</table><h3>Add or change a user</h3><form method=post>{h}<p>User <input name=user_id required> "
                    f"Role <select name=role>{roles}</select></p><p>E-mail <input name=email type=email> Supervisor "
                    f"<input name=supervisor></p><p>New password <input name=password type=password minlength=8></p>"
                    f"<button>Save</button></form>")
            return 200, [], self.page("Users and roles", body, me)
        if name == "links":
            require(self.con, u, "link_chat")
            if method == "POST":
                change_link(self.con, self.rcon, u, form.get("chat_id", "").strip(),
                            None if form.get("op") == "unlink" else form.get("party_id", "").strip())
                return self.js({"ok": True}) if api else self.redirect("/admin/links")
            n = self.rcon.execute("SELECT COUNT(*) FROM chat_link_change").fetchone()[0]
            h = self.hidden(me)
            body = (f"<p>{n} link change(s) recorded. Chat ids are kept in the restricted store and are not listed here."
                    f"</p><form method=post>{h}<p>Chat id <input name=chat_id required pattern='-?[0-9]+'> Customer "
                    f"(party id) <input name=party_id></p><p><label><input type=radio name=op value=link checked> link"
                    f"</label> <label><input type=radio name=op value=unlink> unlink</label></p><button>Save</button></form>")
            return 200, [], self.page("Telegram customer links", body, me)
        if name == "procedures":
            require(self.con, u, "upload_procedure")
            if method == "POST":
                f = form.get("file")
                if not isinstance(f, tuple):
                    raise HTTPError(400, "upload a PDF file")
                fname, data = safe_filename(f[0]), f[1]
                check_pdf(fname, data)
                digest = hashlib.sha256(data).hexdigest()
                dest = self.s.data_dir / "uploads" / "procedures" / f"{digest[:16]}.pdf"
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                with self.con:
                    self.con.execute("INSERT OR IGNORE INTO procedure_upload(filename,sha256,stored_as,size,uploaded_by,"
                                     "uploaded_at,status) VALUES (?,?,?,?,?,?,'received')",
                                     (fname[:200], digest, str(dest.relative_to(self.s.data_dir)), len(data), u, now()))
                    audit(self.con, None, u, "procedure_upload", role=me["role"],
                          detail={"file": fname[:200], "sha256": digest[:12], "size": len(data)})
                return self.js({"ok": True, "sha256": digest}) if api else self.redirect("/admin/procedures")
            rows = self.con.execute("SELECT filename, substr(sha256,1,12) sha, size, uploaded_by, uploaded_at, status "
                                    "FROM procedure_upload ORDER BY upload_id DESC").fetchall()
            tr = "".join(f"<tr><td>{E(r['filename'])}</td><td>{r['sha']}</td><td>{r['size']}</td><td>{E(r['uploaded_by'])}"
                         f"</td><td>{E(r['uploaded_at'])}</td><td>{E(r['status'])}</td></tr>" for r in rows)
            body = (f"<p>Uploaded procedures wait for the catalog review and re-index (Phase 4 kb-build) before "
                    f"answers use them.</p><form method=post enctype=multipart/form-data>{self.hidden(me)}<input "
                    f"type=file name=file accept=application/pdf required> <button>Upload</button></form><table><tr>"
                    f"<th>File</th><th>SHA</th><th>Bytes</th><th>By</th><th>When</th><th>Status</th></tr>{tr}</table>")
            return 200, [], self.page("Procedure uploads", body, me)
        if name == "audit":
            rows = review.audit_log(self.con, u)
            if api:
                return self.js({"audit": rows})
            tr = "".join(f"<tr><td>{E(r['ts'])}</td><td>{E(r['actor'])}</td><td>{E(r['action'])}</td><td>"
                         f"{E(r['detail'] or '')}</td></tr>" for r in rows[-200:])
            return 200, [], self.page("Audit", f"<table><tr><th>Time</th><th>Who</th><th>Action</th><th>Detail</th></tr>"
                                               f"{tr}</table>", me)
        raise HTTPError(404, "no such page")

    # -- chatbot ----------------------------------------------------------------------
    def chatbot(self):
        if self._chat is None:
            from app.chatbot import ChatBot
            self._chat = ChatBot(self.con, self.s, self.retr, self.gw)
        return self._chat

    def chat_page(self, me):
        body = (f"<p class=muted>Read-only assistant: procedures, closed cases and the status of tickets you can see. "
                f"It cannot approve, send, assign or change anything.</p><form id=f><input name=q id=q style='width:80%' "
                f"placeholder='e.g. What documents are needed for a permit hold? / Which of my tickets are overdue?'>"
                f"<button>Ask</button></form><pre id=out></pre><script>document.getElementById('f').onsubmit=e=>{{"
                f"e.preventDefault();fetch('/api/chat',{{method:'POST',headers:{{'Content-Type':'application/json',"
                f"'X-CSRF-Token':'{E(me['csrf'])}'}},body:JSON.stringify({{q:document.getElementById('q').value}})}})"
                f".then(r=>r.json()).then(d=>{{document.getElementById('out').textContent=d.answer||d.error}})}}</script>")
        return self.page("Assistant", body, me)


def background(app: App, stop: threading.Event):  # pragma: no cover - exercised by the CLI
    from app.tickets.reminders import tick
    while not stop.is_set():
        try:
            with app.lock:
                tick(app.con, app.s)
        except Exception as e:  # keep the worker alive; the next tick retries
            print(f"reminder tick failed: {type(e).__name__}")
        stop.wait(app.s.reminder_check_seconds)


def serve(settings, host="127.0.0.1", port=8095, reminders=True):  # pragma: no cover - manual use
    from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server
    from socketserver import ThreadingMixIn
    from app.db import connect_app, connect_restricted
    from app.kb.retrieve import Retriever
    from app.privacy import PrivacyGateway

    con, rcon = connect_app(settings), connect_restricted(settings)
    con.close(), rcon.close()
    import sqlite3
    con = sqlite3.connect(settings.db_path, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    rcon = sqlite3.connect(settings.restricted_db_path, timeout=30, check_same_thread=False)
    rcon.row_factory = sqlite3.Row
    gw = PrivacyGateway.from_settings(settings, rcon)
    app = App(settings, con, rcon, gw, Retriever(con, gw))

    class TServer(ThreadingMixIn, WSGIServer):
        daemon_threads = True

    class QuietHandler(WSGIRequestHandler):
        """Phase 7: request log lines keep method, path and status only - never the query string
        (staff search text may contain a customer's name)."""
        def log_request(self, code="-", size="-"):
            method, _, rest = (self.requestline or "").partition(" ")
            self.log_message('"%s %s" %s', method, rest.split("?", 1)[0].split(" ", 1)[0], code)

    stop = threading.Event()
    if reminders:
        threading.Thread(target=background, args=(app, stop), daemon=True).start()
    with make_server(host, port, app, server_class=TServer, handler_class=QuietHandler) as httpd:
        print(f"staff app on http://{host}:{port}  (reminders {'on' if reminders else 'off'}, "
              f"threshold {settings.review_reminder_minutes} min)")
        try:
            httpd.serve_forever()
        finally:
            stop.set()
