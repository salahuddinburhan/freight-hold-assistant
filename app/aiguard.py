"""Phase 7: one guarded path for every model call, with a masked trace per attempt.

- Prompt versions are derived from the system text and output schema (`name-<sha8>`), so any
  wording change gives a new version id. Retrieval settings carry their own version
  (catalog version + embedding fingerprint).
- `guarded_call()` applies, in order: a durable rate limit (calls per minute, counted in
  `ai_trace` so it holds across processes), a bounded wall-clock timeout per attempt, a bounded
  number of retries for transient failures, JSON parsing and the caller's validator.
- Every call writes one `ai_trace` row (table in app/db.py): opaque trace id, component, prompt and retrieval
  versions, model name, ticket/job reference, payload size and hash, attempts, duration,
  outcome, validation errors and fallback reason. Payload and model output text are never
  stored.
- Any failure returns (None, trace): callers route the work to manual handling while the
  deterministic evidence and D&D stay available.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable



class ModelTimeout(RuntimeError):
    pass


def prompt_version(name: str, system: str, schema: dict | None = None) -> str:
    h = hashlib.sha256((system + json.dumps(schema or {}, sort_keys=True)).encode()).hexdigest()[:8]
    return f"{name}-{h}"


def retrieval_version(con) -> str | None:
    try:
        from app.kb.embed import fingerprint
        r = con.execute("SELECT value FROM kb_meta WHERE key='catalog_version'").fetchone()
        return f"cat:{r[0] if r else 'none'}/emb:{fingerprint()[:8]}"
    except Exception:  # pragma: no cover - KB not built
        return None


def policy() -> dict:
    """Bounded limits; out-of-range settings are clamped rather than trusted."""
    def num(name, default, lo, hi, cast=float):
        try:
            v = cast(os.environ.get(name, default))
        except ValueError:
            v = cast(default)
        return max(lo, min(hi, v))
    return {"timeout": num("MODEL_TIMEOUT_SECONDS", 30, 1, 120),
            "retries": num("MODEL_MAX_RETRIES", 1, 0, 3, int),
            "per_minute": num("MODEL_CALLS_PER_MINUTE", 30, 1, 600, int)}


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds")


def _bounded(fn: Callable[[], str], timeout: float) -> str:
    out: dict = {}

    def run():
        try:
            out["v"] = fn()
        except BaseException as e:  # noqa: BLE001 - passed to the caller
            out["e"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise ModelTimeout(f"no answer within {timeout:g} s")
    if "e" in out:
        raise out["e"]
    return out["v"]


def _scrub(err: str) -> str:
    """Validation messages may quote model text; the trace keeps the reason, never the quoted text."""
    err = re.sub(r"'[^']*'|\"[^\"]*\"|‘[^’]*’|“[^”]*”", "'…'", str(err))
    return err[:200]


_TRANSIENT = ("Timeout", "Connection", "Overloaded", "RateLimit", "InternalServer", "APIStatus", "ModelTimeout")


def _write(con, row: dict):
    if con is None:
        return
    cols = ",".join(row)
    with con:
        con.execute(f"INSERT INTO ai_trace({cols}) VALUES ({','.join('?' * len(row))})", list(row.values()))


def record_blocked(con, component: str, version: str, reason: str, *, ticket_id=None, job_no=None) -> dict:
    """The privacy gateway refused the payload: nothing was sent."""
    row = {"trace_id": uuid.uuid4().hex[:12], "ts": _iso(datetime.now(timezone.utc)), "component": component,
           "prompt_version": version, "ticket_id": ticket_id, "job_no": job_no, "attempts": 0,
           "outcome": "blocked", "fallback_reason": reason[:200]}
    _write(con, row)
    return row


def guarded_call(con, component: str, client, system: str, payload: str, schema: dict, *,
                 version: str, validate: Callable[[dict], list[str]] | None = None,
                 ticket_id=None, job_no=None, retrieval: str | None = None,
                 limits: dict | None = None) -> tuple[dict | None, dict]:
    lim = limits or policy()
    start = time.monotonic()
    row = {"trace_id": uuid.uuid4().hex[:12], "ts": _iso(datetime.now(timezone.utc)), "component": component,
           "prompt_version": version, "retrieval_version": retrieval,
           "model": getattr(client, "model", type(client).__name__), "ticket_id": ticket_id, "job_no": job_no,
           "payload_chars": len(payload), "payload_sha": hashlib.sha256(payload.encode()).hexdigest()[:16],
           "attempts": 0}
    data, errs = None, []
    if con is not None:
        since = _iso(datetime.now(timezone.utc) - timedelta(seconds=60))
        n = con.execute("SELECT COUNT(*) FROM ai_trace WHERE ts>=? AND attempts>0", (since,)).fetchone()[0]
        if n >= lim["per_minute"]:
            row.update(outcome="rate_limited", fallback_reason=f"model rate limit ({lim['per_minute']}/min) reached")
            row["duration_ms"] = int((time.monotonic() - start) * 1000)
            _write(con, row)
            return None, row
    raw, last = None, None
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
    seen_usage = False
    for attempt in range(1, lim["retries"] + 2):
        row["attempts"] = attempt
        if hasattr(client, "last_usage"):
            client.last_usage = None
        try:
            raw = _bounded(lambda: client.summarise(system, payload, schema), lim["timeout"])
        except Exception as e:  # noqa: BLE001
            last = e
        u = getattr(client, "last_usage", None)  # Phase 8: sum provider-reported usage, retries included
        if isinstance(u, dict):
            seen_usage = True
            for k in usage:
                usage[k] += int(u.get(k) or 0)
        if raw is not None:
            break
        if not any(k in type(last).__name__ for k in _TRANSIENT) or attempt > lim["retries"]:
            break
        time.sleep(min(0.2 * attempt, 1.0))
    if raw is None:
        row.update(outcome="timeout" if isinstance(last, ModelTimeout) else "failed",
                   fallback_reason=f"model call failed: {type(last).__name__}")
    else:
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError
        except (TypeError, ValueError):
            data, errs = None, ["model output is not valid JSON"]
        if data is not None and validate:
            errs = validate(data)
        if errs:
            data = None
            row.update(outcome="invalid", fallback_reason="model output failed validation")
        else:
            row["outcome"] = "validated"
    row["validation_json"] = json.dumps([_scrub(e) for e in errs[:10]], ensure_ascii=False) if errs else None
    if seen_usage:
        row.update(usage)
    row["duration_ms"] = int((time.monotonic() - start) * 1000)
    _write(con, row)
    return data, row
