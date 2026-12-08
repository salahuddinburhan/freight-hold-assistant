"""Phase 5 staff and worker commands (registered in app.cli).

    python -m app.cli staff-add ops1 ops --by admin1        # first user: no --by needed (bootstrap)
    python -m app.cli chat-link 700999001 P1002 --user admin1   # or --unlink
    python -m app.cli tg-poll [--once]                     # long-poll -> durable updates -> tickets -> triage
    python -m app.cli tickets queue --user ops1
    python -m app.cli tickets show 3 --user ops1 [--reveal]
    python -m app.cli tickets edit 3 --user ops1 --base 1 --text "..."
    python -m app.cli tickets template 3 --user ops1 --name unlinked [--base N]
    python -m app.cli tickets approve 3 --user ops1 --version 2
    python -m app.cli tickets reject 3 --user ops1 --reason "wrong cause"
    python -m app.cli tickets close 3 --user ops1
    python -m app.cli tickets audit [3] --user sup1
    python -m app.cli tg-dispatch [--once]
    python -m app.cli tg-reconcile 5 --user ops1 --delivered 1234   # or --resend
"""
from __future__ import annotations

import json
import time

from app.db import connect_app, connect_restricted
from app.privacy import PrivacyGateway
from app.telegram import PreSendError, TelegramClient
from app.tickets import dispatch, intake, review
from app.tickets.common import PermissionDenied, Conflict, add_staff, change_link
from app.tickets.triage import triage_new


def _ctx(s):
    con, rcon = connect_app(s), connect_restricted(s)
    return con, rcon, PrivacyGateway.from_settings(s, rcon)


def cmd_staff_add(s, a):
    import getpass
    con, _, _ = _ctx(s)
    pw = getpass.getpass(f"password for {a.user_id}: ") if a.password else None
    add_staff(con, a.user_id, a.role, a.by, email=a.email, supervisor=a.supervisor, password=pw)
    print(f"{a.user_id}: {a.role}")


def cmd_web(s, a):
    from app.web import serve
    serve(s, port=a.port, reminders=not a.no_reminders)


def cmd_reminders(s, a):
    from app.tickets.reminders import tick
    con, _, _ = _ctx(s)
    while True:
        r = tick(con, s)
        print(json.dumps(r))
        if a.once:
            return
        time.sleep(s.reminder_check_seconds)


def cmd_security_scan(s, a):
    """Phase 7: leak scan (kinds and locations only), restricted-file permissions, secrets in public files."""
    from app.security import leak_scan, permission_check, secret_scan
    con, _, gw = _ctx(s)
    r = leak_scan(con, gw, s.data_dir)
    if not a.samples:
        r.pop("samples")
    r["permission_problems"] = permission_check(s)
    r["secrets"] = secret_scan()
    print(json.dumps(r, indent=1))
    raise SystemExit(1 if r["leaks"] or r["permission_problems"] or r["secrets"] else 0)


def cmd_retention(s, a):
    from app.security import retention
    con, rcon, _ = _ctx(s)
    print(json.dumps(retention(con, rcon, a.user, apply=a.apply), indent=1))


def cmd_ai_traces(s, a):
    con, _, _ = _ctx(s)
    rows = con.execute("SELECT trace_id, ts, component, prompt_version, outcome, attempts, duration_ms, "
                       "ticket_id, fallback_reason FROM ai_trace ORDER BY ts DESC LIMIT ?", (a.limit,)).fetchall()
    for r in rows:
        print(json.dumps(dict(r)))


def cmd_overdue(s, a):
    con, _, _ = _ctx(s)
    for r in review.overdue(con, a.user, a.minutes or s.review_reminder_minutes):
        print(f"#{r['ticket_id']:<5} {r['status']:<20} {r['assigned_to'] or 'unassigned':<10} "
              f"{r['pending_minutes'] // 60} h {r['pending_minutes'] % 60:02d} min  reminder={r['reminder']}")


def cmd_reassign(s, a):
    con, _, _ = _ctx(s)
    review.reassign(con, a.user, a.ticket_id, a.to)
    print(f"ticket {a.ticket_id} -> {a.to}")


def cmd_chat_link(s, a):
    con, rcon, _ = _ctx(s)
    change_link(con, rcon, a.user, a.chat_id, None if a.unlink else a.party_id)
    print("unlinked" if a.unlink else f"linked to {a.party_id}")


def process(s, con, rcon, gw, use_kb=True) -> dict:
    made = intake.ingest_pending(con, rcon, gw)
    tri = triage_new(con, rcon, gw, s.scenario_date, settings=s, use_kb=use_kb)
    return {"tickets_created": made, "triaged": tri}


def cmd_tg_poll(s, a):
    con, rcon, gw = _ctx(s)
    client = TelegramClient(s.telegram_api_base, s.telegram_bot_token, timeout=s.dispatch_send_timeout)
    owner = intake.acquire_lease(rcon, "tg-poll")
    try:
        bot_id = intake.bot_identity(client)
        client.delete_webhook()  # long polling and a webhook cannot both be active
        print(f"polling as bot {bot_id} via {client!r}")
        while True:
            intake.acquire_lease(rcon, "tg-poll", owner=owner)
            try:
                n = intake.poll_once(rcon, client, bot_id, timeout=0 if a.once else s.telegram_poll_timeout)
            except PreSendError as e:
                print(f"poll error: {e}; retrying")
                if a.once:
                    return 1
                time.sleep(5)
                continue
            r = process(s, con, rcon, gw)
            if n or r["tickets_created"]:
                print(json.dumps({"new_updates": n, **r}))
            if a.once:
                return 0
    finally:
        intake.release_lease(rcon, "tg-poll", owner)


def cmd_tg_process(s, a):
    con, rcon, gw = _ctx(s)
    print(json.dumps(process(s, con, rcon, gw)))


def cmd_tg_dispatch(s, a):
    con, rcon, _ = _ctx(s)
    client = TelegramClient.from_settings(s)
    owner = intake.acquire_lease(rcon, "tg-dispatch")
    try:
        res = dispatch.run(con, rcon, client, s.dispatch_max_attempts, once=a.once)
        print(json.dumps(res))
    finally:
        intake.release_lease(rcon, "tg-dispatch", owner)


def cmd_tg_reconcile(s, a):
    con, _, _ = _ctx(s)
    dispatch.reconcile(con, a.user, a.outbox_id, delivered=a.delivered is not None, message_id=a.delivered)
    print("reconciled")


def _print_ticket(t):
    print(f"ticket {t['ticket_id']}  {t['status']}  intent={t['intent']}  job={t['job_no']}  v{t['current_version']}")
    if t["reason"]:
        print(f"  reason: {t['reason']}")
    print(f"  message (masked): {t['message_masked']}")
    if t.get("message_original"):
        print(f"  message (original, staff only): {t['message_original']}")
    ev = t["evidence"]
    if ev.get("suggested_template"):
        print(f"  suggested template: {ev['suggested_template']}")
    dg = ev.get("diagnosis")
    if dg:
        lc = dg.get("likely_cause") or {}
        print(f"  diagnosis: {dg['status']} {lc.get('code', '')} {lc.get('state', '')} cites {lc.get('citations', '')}")
        for g in dg.get("gaps", []):
            print(f"    gap: {g}")
        cited = {c for v in t["versions"] for p in json.loads(v["citations_json"] or "[]") for c in p.get("citations", [])}
        for cid in sorted(cited | set(lc.get("citations") or [])):
            src = dg.get("sources", {}).get(cid)
            if src:
                print(f"    source {cid}: {src.get('file', '')} {src.get('loc', '')} {src.get('kind', '')}")
    for g in (ev.get("kb") or {}).get("guidance", []):
        print(f"  CURRENT PROCEDURE: {g['text']} [{g['source']}]")
    for h in (ev.get("kb") or {}).get("historical", []):
        print(f"  {h['label']} {h['case_id']} ({h['quality']}): {h['caution']}")
    for v in t["versions"]:
        print(f"\n  --- v{v['version']} {v['author_kind']} by {v['author']} sha {v['sha256'][:12]}")
        print("  " + v["text"].replace("\n", "\n  "))
        for p in json.loads(v["citations_json"] or "[]"):
            if p.get("citations"):
                print(f"    [{p['kind']}] cites {', '.join(p['citations'])}")
    for k, link in (t.get("links") or {}).items():
        print(f"  link {k}: {link}")
    for x in t["approvals"]:
        print(f"  APPROVED v{x['version']} by {x['reviewer']} ({x['reviewer_role']}) at {x['approved_at']}")
    for o in t["outbox"]:
        print(f"  outbox {o['outbox_id']} v{o['version']} {o['status']} attempts={o['attempts']} "
              f"msg={o['tg_message_id']} {o['last_error'] or ''}")


def cmd_tickets(s, a):
    con, rcon, _ = _ctx(s)
    try:
        if a.action == "queue":
            for t in review.queue(con, a.user):
                print(f"{t['ticket_id']:>4} {t['status']:<20} {t['intent'] or '':<22} {t['job_no'] or '':<9} "
                      f"v{t['current_version'] or '-'} {t['reason'] or ''}")
        elif a.action == "show":
            _print_ticket(review.show(con, rcon, a.user, a.id, settings=s, reveal=a.reveal))
        elif a.action == "edit":
            text = open(a.file, encoding="utf-8").read() if a.file else a.text
            print(f"saved v{review.edit(con, a.user, a.id, text, a.base)}: needs approval")
        elif a.action == "template":
            print(f"saved v{review.reply_template(con, a.user, a.id, a.name, a.base)}: needs approval")
        elif a.action == "approve":
            print(f"approved v{a.version}; outbox {review.approve(con, a.user, a.id, a.version)}")
        elif a.action == "reject":
            review.reject(con, a.user, a.id, a.reason)
            print("rejected")
        elif a.action == "close":
            review.close(con, a.user, a.id, a.reason or "")
            print("closed")
        elif a.action == "export":
            review.require(con, a.user, "audit")
            rows = review.masked_audit_export(con)
            out = s.data_dir / "reports" / "ticket_audit_masked.md"
            out.parent.mkdir(parents=True, exist_ok=True)
            lines = ["# Ticket audit log (masked: no message text, chat ids or reply text)", "",
                     "| # | Ticket | Time (UTC) | Actor | Role | Action | From | To | Version | SHA-256 (12) |",
                     "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
            lines += [f"| {r['audit_id']} | {r['ticket_id'] or ''} | {r['ts']} | {r['actor']} | {r['role'] or ''} | "
                      f"{r['action']} | {r['from_status'] or ''} | {r['to_status'] or ''} | {r['version'] or ''} | "
                      f"{r['sha12'] or ''} |" for r in rows]
            out.write_text("\n".join(lines) + "\n")
            print(f"report: {out}")
        elif a.action == "audit":
            for r in review.audit_log(con, a.user, a.id):
                print(f"{r['ts']} t{r['ticket_id']} {r['actor']:<10} {r['role'] or '':<10} {r['action']:<18} "
                      f"{r['from_status'] or ''}->{r['to_status'] or ''} v{r['version'] or ''} "
                      f"{(r['sha256'] or '')[:12]} {r['detail'] or ''}")
    except (PermissionDenied, Conflict, KeyError, ValueError) as e:
        print(f"refused: {e}")
        return 2
    return 0


def register(sub) -> dict:
    sa = sub.add_parser("staff-add")
    sa.add_argument("user_id")
    sa.add_argument("role", choices=["ops", "supervisor", "admin"])
    sa.add_argument("--by")
    sa.add_argument("--email")
    sa.add_argument("--supervisor")
    sa.add_argument("--password", action="store_true", help="prompt for a sign-in password")
    wb = sub.add_parser("web")
    wb.add_argument("--port", type=int, default=8095)
    wb.add_argument("--no-reminders", action="store_true")
    rm = sub.add_parser("reminders")
    rm.add_argument("--once", action="store_true")
    od = sub.add_parser("overdue")
    od.add_argument("--user", required=True)
    od.add_argument("--minutes", type=int)
    ra = sub.add_parser("reassign")
    ra.add_argument("ticket_id", type=int)
    ra.add_argument("to")
    ra.add_argument("--user", required=True)
    cl = sub.add_parser("chat-link")
    cl.add_argument("chat_id")
    cl.add_argument("party_id", nargs="?")
    cl.add_argument("--unlink", action="store_true")
    cl.add_argument("--user", required=True)
    tp = sub.add_parser("tg-poll")
    tp.add_argument("--once", action="store_true")
    sub.add_parser("tg-process")
    td = sub.add_parser("tg-dispatch")
    td.add_argument("--once", action="store_true")
    tr = sub.add_parser("tg-reconcile")
    tr.add_argument("outbox_id", type=int)
    tr.add_argument("--user", required=True)
    g = tr.add_mutually_exclusive_group(required=True)
    g.add_argument("--delivered", type=int, metavar="TELEGRAM_MESSAGE_ID")
    g.add_argument("--resend", action="store_true")
    ss = sub.add_parser("security-scan")
    ss.add_argument("--samples", action="store_true", help="include up to 20 locations (row ids, never values)")
    rt = sub.add_parser("retention")
    rt.add_argument("--user", required=True)
    rt.add_argument("--apply", action="store_true", help="delete/redact; without it only counts are shown")
    at = sub.add_parser("ai-traces")
    at.add_argument("--limit", type=int, default=20)
    tk = sub.add_parser("tickets")
    tk.add_argument("action", choices=["queue", "show", "edit", "template", "approve", "reject", "close", "audit", "export"])
    tk.add_argument("id", type=int, nargs="?")
    tk.add_argument("--user", required=True)
    tk.add_argument("--reveal", action="store_true")
    tk.add_argument("--text")
    tk.add_argument("--file")
    tk.add_argument("--base", type=int, help="the version you edited (optimistic check)")
    tk.add_argument("--name", help="template: unlinked / not_found / clarify / staff_contact")
    tk.add_argument("--version", type=int)
    tk.add_argument("--reason")
    return {"web": cmd_web, "reminders": cmd_reminders, "overdue": cmd_overdue, "reassign": cmd_reassign,
            "staff-add": cmd_staff_add, "chat-link": cmd_chat_link, "tg-poll": cmd_tg_poll,
            "tg-process": cmd_tg_process, "tg-dispatch": cmd_tg_dispatch, "tg-reconcile": cmd_tg_reconcile,
            "tickets": cmd_tickets, "security-scan": cmd_security_scan, "retention": cmd_retention,
            "ai-traces": cmd_ai_traces}
