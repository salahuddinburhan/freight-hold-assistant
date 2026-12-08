"""Authenticated document links that open at a page, checked again on the server.

A link is issued by the server for one staff user and role, one document and one page, with an
expiry, and is signed with a local secret (data/restricted/link.key). The document server
(`DocServer`, a small WSGI app) re-checks every request: signature, expiry, role policy for the
document kind, that the document is in the current catalog, that its file exists, and that the
page exists. It then returns the PDF; the link ends in '#page=N' so the viewer opens on that
page. Every request, allowed or not, is written to kb_access_log (staff id, role, doc, page,
result; no personal data).

Role policy (Phase 6 will bind roles to the staff directory; here the role is fixed by the
server when it signs the link and cannot be changed by the holder):
- procedures: ops, supervisor, admin, sales
- closed cases (originals can contain personal data): ops, supervisor, admin
- customer, bot or any other role: nothing
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlencode

POLICY = {"procedure": {"ops", "supervisor", "admin", "sales"}, "case": {"ops", "supervisor", "admin"}}
DEFAULT_TTL = 8 * 3600


def _key(settings) -> bytes:
    p = Path(settings.restricted_db_path).parent / "link.key"
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(secrets.token_bytes(32))
        os.chmod(p, 0o600)
    return p.read_bytes()


def _sig(key: bytes, user: str, role: str, doc_id: str, page: int, exp: int) -> str:
    msg = f"{user}|{role}|{doc_id}|{page}|{exp}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]


def can_read(role: str, kind: str) -> bool:
    return role in POLICY.get(kind, set())


def make_link(settings, con, user: str, role: str, doc_id: str, page: int, ttl: int = DEFAULT_TTL,
              now: float | None = None) -> str | None:
    """A signed page link, or None if this role may not open this document."""
    row = con.execute("SELECT kind FROM kb_document WHERE doc_id=?", (doc_id,)).fetchone()
    if not row or not can_read(role, row["kind"]):
        return None
    exp = int((now or time.time()) + ttl)
    q = urlencode({"page": page, "user": user, "role": role, "exp": exp,
                   "sig": _sig(_key(settings), user, role, doc_id, page, exp)})
    return f"{settings.kb_link_base.rstrip('/')}/kb/doc/{doc_id}?{q}#page={page}"


def check_access(settings, con, doc_id: str, params: dict, now: float | None = None) -> tuple[int, str, Path | None]:
    """(HTTP status, reason, file) for one request. Logged."""
    user, role = params.get("user", ""), params.get("role", "")
    try:
        page, exp = int(params.get("page", "")), int(params.get("exp", ""))
    except ValueError:
        return _log(con, user, role, doc_id, None, 400, "bad page or expiry")
    good = _sig(_key(settings), user, role, doc_id, page, exp)
    if not hmac.compare_digest(good, params.get("sig", "")):
        return _log(con, user, role, doc_id, page, 403, "invalid signature")
    if exp < (now or time.time()):
        return _log(con, user, role, doc_id, page, 403, "link expired")
    row = con.execute("SELECT kind, file, pages FROM kb_document WHERE doc_id=?", (doc_id,)).fetchone()
    if not row:
        return _log(con, user, role, doc_id, page, 404, "document not in catalog")
    if not can_read(role, row["kind"]):
        return _log(con, user, role, doc_id, page, 403, f"role {role!r} may not open {row['kind']} documents")
    path = settings.company_dir / row["file"]
    if not path.exists():
        return _log(con, user, role, doc_id, page, 404, "file missing")
    if not (1 <= page <= (row["pages"] or 0)):
        return _log(con, user, role, doc_id, page, 404, "page does not exist")
    return _log(con, user, role, doc_id, page, 200, "ok", path)


def _log(con, user, role, doc_id, page, status, reason, path=None):
    con.execute("INSERT INTO kb_access_log VALUES (?,?,?,?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), user, role, doc_id, page, f"{status} {reason}"))
    con.commit()
    return status, reason, path


class DocServer:
    """WSGI app: GET /kb/doc/<doc_id>?page=&user=&role=&exp=&sig= -> PDF (opened at #page=N)."""

    def __init__(self, settings, con):
        self.settings, self.con = settings, con

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if environ.get("REQUEST_METHOD") != "GET" or not path.startswith("/kb/doc/"):
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b"not found"]
        doc_id = path[len("/kb/doc/"):]
        params = {k: v[0] for k, v in parse_qs(environ.get("QUERY_STRING", "")).items()}
        status, reason, file = check_access(self.settings, self.con, doc_id, params)
        if status != 200:
            text = {400: "400 Bad Request", 403: "403 Forbidden", 404: "404 Not Found"}[status]
            start_response(text, [("Content-Type", "text/plain"), ("Cache-Control", "no-store")])
            return [reason.encode()]
        data = file.read_bytes()
        start_response("200 OK", [("Content-Type", "application/pdf"), ("Content-Length", str(len(data))),
                                  ("Content-Disposition", f'inline; filename="{file.name}"'),
                                  ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff")])
        return [data]


def serve(settings, con, host: str = "127.0.0.1", port: int = 8090):  # pragma: no cover - manual use
    from wsgiref.simple_server import make_server
    with make_server(host, port, DocServer(settings, con)) as httpd:
        print(f"document server on http://{host}:{port}/kb/doc/<doc_id> (signed links only)")
        httpd.serve_forever()
