"""Phase 7: privacy leak scan, file permission and secret checks, and retention.

`leak_scan()` reads every text column of the main database (app.db) and the derived files under
DATA_DIR and runs the privacy gateway's detector on each value. It reports kinds, table/column
and row ids only - never the values - so the report itself can be shared. Personal data belongs
only in the restricted store (data/restricted/pii.db), which is not scanned for leaks but is
checked for file permissions.

`secret_scan()` looks for credential-shaped strings in files that could be published (source,
docs, tests); it skips .env, data, exports, company files and the virtual environment.

`retention()` applies the retention rules in RETENTION (dry run unless apply=True) and audits
the counts.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.config import ROOT
from app.privacy import PrivacyGateway

# Columns that may hold personal data by design. They are access-controlled, are masked on every
# path to a model, index, log or customer, and are reported separately instead of as leaks.
ALLOWED = {
    ("staff_user", "email"): "staff work e-mail (reminder recipients)",
    ("review_reminder", "recipients_json"): "staff work e-mail (reminder recipients)",
    ("job", "customer_name"): "sole-proprietor trading name (party.name_personal=1), needed for job lookup",
    ("party", "name"): "sole-proprietor trading name (party.name_personal=1), needed for job lookup",
}
# Hashes, keys and timestamps cannot carry personal data in a detectable form; skipping them keeps scans fast.
SKIP_COLUMNS = {"sha256", "token_sha", "csrf", "payload_sha", "inbound_key", "chat_ref", "ts", "created_at",
                "updated_at", "received_at", "approved_at", "expires_at"}


def _text_columns(con, table):
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")
            if (r[2] or "").upper() in ("TEXT", "") and r[1] not in SKIP_COLUMNS]


def leak_scan(con: sqlite3.Connection, gw: PrivacyGateway, data_dir: Path | None = None,
              tables: list[str] | None = None) -> dict:
    findings, scanned = [], 0
    names = tables or [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                                  "AND name NOT LIKE 'sqlite_%'")]
    for t in names:
        cols = _text_columns(con, t)
        if not cols:
            continue
        try:
            rows = con.execute(f"SELECT rowid AS _rid, {', '.join(cols)} FROM {t}").fetchall()
        except sqlite3.OperationalError:  # WITHOUT ROWID table
            rows = con.execute(f"SELECT NULL AS _rid, {', '.join(cols)} FROM {t}").fetchall()
        for row in rows:
            for c in cols:
                v = row[c]
                if not isinstance(v, str) or not v:
                    continue
                scanned += 1
                kinds = gw.find_pii(v)
                if kinds:
                    findings.append({"where": f"{t}.{c}", "rowid": row["_rid"], "kinds": kinds,
                                     "allowed": (t, c) in ALLOWED and kinds == ["known_name"] or
                                     (t, c) in ALLOWED and t in ("staff_user", "review_reminder")})
    files = []
    if data_dir is not None:
        for p in sorted(data_dir.rglob("*")):
            rel = p.relative_to(data_dir)
            if (not p.is_file() or rel.parts[0] in ("restricted", "uploads")
                    or p.suffix not in (".json", ".csv", ".txt", ".md", ".log", ".html", ".jsonl")):
                continue
            kinds = gw.find_pii(p.read_text("utf-8", "replace"))
            scanned += 1
            if kinds:
                files.append({"where": str(rel), "kinds": kinds})
    leaks = [f for f in findings if not f["allowed"]] + files
    by_where: dict[str, int] = {}
    for f in leaks:
        by_where[f["where"]] = by_where.get(f["where"], 0) + 1
    allowed: dict[str, int] = {}
    for f in findings:
        if f["allowed"]:
            allowed[f["where"]] = allowed.get(f["where"], 0) + 1
    return {"values_scanned": scanned, "leaks": len(leaks), "by_location": by_where,
            "by_design": allowed, "samples": leaks[:20]}


def permission_check(settings, root: Path = ROOT) -> list[str]:
    """Problems with who can read the restricted store and secrets (empty list = fine)."""
    problems = []
    rdir = Path(settings.restricted_db_path).parent
    if rdir.exists():
        if stat.S_IMODE(rdir.stat().st_mode) & 0o077:
            problems.append(f"{rdir.name}/ is readable by other users")
        for p in rdir.iterdir():
            if p.is_file() and stat.S_IMODE(p.stat().st_mode) & 0o077:
                problems.append(f"{rdir.name}/{p.name} is readable by other users")
    env = root / ".env"
    if env.exists() and stat.S_IMODE(env.stat().st_mode) & 0o077:
        problems.append(".env is readable by other users")
    return problems


SECRET_PATTERNS = {
    "telegram_bot_token": re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
    "anthropic_key": re.compile(r"sk-ant-[A-Za-z0-9_-]{16,}"),
    "aws_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "private_key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "assigned_secret": re.compile(r"(?i)\b(?:api_key|secret|token|password)\s*[:=]\s*['\"][A-Za-z0-9_\-]{20,}['\"]"),
}
_SKIP_DIRS = {".venv", "data", "exports", "company_files", "__pycache__", ".pytest_cache", ".git"}
_SKIP_SUFFIX = {".tar", ".db", ".pdf", ".png", ".jpg", ".jpeg", ".xlsx", ".pyc", ".key"}


def secret_scan(root: Path = ROOT) -> list[dict]:
    out = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if (not p.is_file() or any(part in _SKIP_DIRS for part in rel.parts) or p.name.startswith(".env")
                and p.name != ".env.example" or p.suffix.lower() in _SKIP_SUFFIX or p.stat().st_size > 2_000_000):
            continue
        for i, line in enumerate(p.read_text("utf-8", "replace").splitlines(), 1):
            for kind, rx in SECRET_PATTERNS.items():
                if rx.search(line):
                    out.append({"file": str(rel), "line": i, "kind": kind})
    return out


# -- retention ----------------------------------------------------------------------------------
RETENTION = {
    "raw_message_days": int(os.environ.get("RETAIN_RAW_MESSAGE_DAYS", "90")),  # after the ticket is finished
    "trace_days": int(os.environ.get("RETAIN_TRACE_DAYS", "30")),             # ai_trace, kb_trace
}
FINISHED = ("SENT", "CLOSED", "REJECTED")


def retention(con, rcon, actor: str, apply: bool = False, now: datetime | None = None) -> dict:
    from app.tickets.common import audit, require
    require(con, actor, "retention")
    now = now or datetime.now(timezone.utc)
    raw_cut = (now - timedelta(days=RETENTION["raw_message_days"])).isoformat(timespec="seconds")
    trace_cut = (now - timedelta(days=RETENTION["trace_days"])).isoformat(timespec="seconds")
    keys = [r[0] for r in con.execute(
        f"SELECT inbound_key FROM ticket WHERE status IN ({','.join('?' * len(FINISHED))}) AND updated_at<?",
        (*FINISHED, raw_cut))]
    raw = []
    for k in keys:
        bot, upd = k.split(":")
        r = rcon.execute("SELECT raw_json FROM tg_update WHERE bot_id=? AND update_id=?", (bot, int(upd))).fetchone()
        if r and '"redacted"' not in r[0]:
            raw.append((bot, int(upd)))
    cur_cat = (con.execute("SELECT value FROM kb_meta WHERE key='catalog_version'").fetchone() or [None])[0]
    plan = {
        "expired_sessions": con.execute("SELECT COUNT(*) FROM staff_session WHERE expires_at<?",
                                        (now.isoformat(timespec="seconds"),)).fetchone()[0],
        "raw_messages": len(raw),
        "ai_traces": con.execute("SELECT COUNT(*) FROM ai_trace WHERE ts<?", (trace_cut,)).fetchone()[0],
        "kb_traces": con.execute("SELECT COUNT(*) FROM kb_trace WHERE ts<?", (trace_cut[:19],)).fetchone()[0],
        "stale_kb_cache": con.execute("SELECT COUNT(*) FROM kb_result_cache WHERE catalog_version IS NOT ?",
                                      (cur_cat,)).fetchone()[0],
    }
    if apply:
        with rcon:
            for bot, upd in raw:
                rcon.execute("UPDATE tg_update SET raw_json=? WHERE bot_id=? AND update_id=?",
                             (json.dumps({"update_id": upd, "redacted": now.isoformat(timespec="seconds")}), bot, upd))
        with con:
            con.execute("DELETE FROM staff_session WHERE expires_at<?", (now.isoformat(timespec="seconds"),))
            con.execute("DELETE FROM ai_trace WHERE ts<?", (trace_cut,))
            con.execute("DELETE FROM kb_trace WHERE ts<?", (trace_cut[:19],))
            con.execute("DELETE FROM kb_result_cache WHERE catalog_version IS NOT ?", (cur_cat,))
            audit(con, None, actor, "retention", role="admin", detail={**plan, "rules": RETENTION})
    return {"applied": apply, **plan, "rules": RETENTION}
