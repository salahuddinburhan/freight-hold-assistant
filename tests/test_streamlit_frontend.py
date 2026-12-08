"""Optional Streamlit frontend: the review path it exposes and the actions it calls.

Fabricated data only: the demo fixtures (tests/demo_fixtures.py, customer P9001, job IM269001) are
written to a temporary folder and imported with the normal CLI. No course data is read. The
Streamlit script is driven in process with streamlit.testing.AppTest. Delivery goes to the local
Telegram simulator (http://127.0.0.1:8082); the delivery test is skipped when it is not running.

Staff names and the password below are fabricated test values.
"""
from __future__ import annotations

import os
import random
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

st_testing = pytest.importorskip("streamlit.testing.v1")
AppTest = st_testing.AppTest

ROOT = Path(__file__).resolve().parent.parent
PW = "fabricated-pass-1"
SIM = "http://127.0.0.1:8082"
CHAT = random.randint(799_000_000, 799_899_999)  # fabricated chat id, new each run


def _sim_up() -> bool:
    try:
        urllib.request.urlopen(SIM + "/", timeout=2)
        return True
    except OSError:
        return False


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    d = tmp_path_factory.mktemp("st-demo")
    env = {**os.environ, "DATA_DIR": str(d / "data"), "EXPORTS_DIR": str(d / "exports"),
           "COMPANY_DIR": str(d / "company_files"), "APP_BASE_URL": "http://127.0.0.1:8096",
           "KB_LINK_BASE": "http://127.0.0.1:8096", "TELEGRAM_API_BASE": SIM + "/bot{token}/",
           "TELEGRAM_BOT_TOKEN": "sim-test-token", "DRAFT_MODEL_ENABLED": "0", "SUMMARY_MODEL_ENABLED": "0"}
    run = lambda *a: subprocess.run([sys.executable, *a], cwd=ROOT, env=env, check=True, capture_output=True)
    run("tests/demo_fixtures.py", str(d))
    for cmd in ("import", "evidence", "kb-build"):
        run("-m", "app.cli", cmd)
    saved = {k: os.environ.get(k) for k in env if k.isupper() and env[k] != os.environ.get(k)}
    os.environ.update({k: env[k] for k in saved})

    from app.config import load_settings
    from app.db import connect_app, connect_restricted
    from app.privacy import PrivacyGateway
    from app.tickets import intake
    from app.tickets.common import add_staff, change_link, set_password
    from app.tickets.triage import triage_new
    s = load_settings()
    con, rcon = connect_app(s), connect_restricted(s)
    add_staff(con, "admin1", "admin", None)
    add_staff(con, "sup1", "supervisor", "admin1")
    add_staff(con, "ops1", "ops", "admin1", supervisor="sup1")
    for u in ("admin1", "sup1", "ops1"):
        set_password(con, "admin1", u, PW)
    change_link(con, rcon, "admin1", str(CHAT), "P9001")
    gw = PrivacyGateway.from_settings(s, rcon)
    intake.record_updates(rcon, "bot1", [{"update_id": 1, "message": {
        "message_id": 1, "date": 0, "chat": {"id": CHAT, "type": "private"},
        "text": "Why is my shipment IM269001 on hold? How much detention so far?"}}])
    intake.ingest_pending(con, rcon, gw)
    triage_new(con, rcon, gw, s.scenario_date, use_kb=True)
    tid = con.execute("SELECT ticket_id FROM ticket WHERE inbound_key='bot1:1'").fetchone()[0]
    assert con.execute("SELECT status FROM ticket WHERE ticket_id=?", (tid,)).fetchone()[0] == "PENDING_REVIEW"
    yield s, con, rcon, tid
    con.close(), rcon.close()
    for k, v in saved.items():
        os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)


def app_as(user: str | None) -> AppTest:
    at = AppTest.from_file(str(ROOT / "streamlit_app.py"), default_timeout=60)
    at.run()
    if user:
        at.text_input[0].input(user)
        at.text_input[1].input(PW)
        next(b for b in at.button if b.label == "Sign in").click()
        at.run()
    return at


def texts(at) -> str:
    parts = [e.value for k in ("title", "subheader", "markdown", "caption", "text", "success", "info", "warning",
                               "error", "metric") for e in getattr(at, k) if isinstance(getattr(e, "value", None), str)]
    return "\n".join(parts)


def button(at, label_start: str):
    return next((b for b in at.button if b.label.startswith(label_start)), None)


def counts(con, tid):
    return (con.execute("SELECT COUNT(*) FROM approval WHERE ticket_id=?", (tid,)).fetchone()[0],
            con.execute("SELECT COUNT(*) FROM outbox WHERE ticket_id=?", (tid,)).fetchone()[0])


def sim_bot_messages() -> int:
    """Bot messages in this test's chat. The simulator groups a chat's consecutive messages under
    one <h3>Chat N</h3> heading, so count inside every section that belongs to CHAT."""
    html = urllib.request.urlopen(SIM + "/chats", timeout=5).read().decode()
    return sum(sec.count('<pre class="bot">') for sec in html.split("<h3>Chat ")[1:]
               if sec.startswith(f"{CHAT}</h3>"))


# == 1. an admin can sign in but cannot open or approve tickets ===========================
def test_admin_cannot_open_or_approve(demo):
    s, con, rcon, tid = demo
    at = app_as("admin1")
    assert not at.exception
    assert "Admins cannot open or approve tickets" in texts(at)
    at.query_params["ticket"] = str(tid)
    at.run()
    assert "Not allowed for your role" in texts(at)
    assert button(at, "Approve") is None
    from app.streamlit_adapter import Desk
    from app.tickets.common import PermissionDenied
    desk = Desk()
    try:
        with pytest.raises(PermissionDenied):        # the server refuses even a direct call
            desk.approve("admin1", tid, 1)
    finally:
        desk.close()
    assert counts(con, tid) == (0, 0)
    assert con.execute("SELECT COUNT(*) FROM ticket_audit WHERE ticket_id=? AND actor='admin1' AND action='denied' "
                       "AND detail='approve'", (tid,)).fetchone()[0] == 1


# == 2. cited PDF opens at the cited page, only for the link's owner ======================
def test_cited_pdf_page(demo):
    s, con, rcon, tid = demo
    import pymupdf
    from app.streamlit_adapter import Desk
    desk = Desk()
    try:
        me = {"user": "ops1", "role": "ops"}
        t = desk.ticket("ops1", tid)
        link = t["links"]["SOP-IMP-04_v3#p4"]
        assert link.endswith("#page=4") and "page=4&" in link
        doc_id, page, png = desk.cited_page(me, link)
        assert (doc_id, page) == ("SOP-IMP-04_v3", 4)
        path = s.company_dir / con.execute("SELECT file FROM kb_document WHERE doc_id=?", (doc_id,)).fetchone()[0]
        with pymupdf.open(path) as pdf:
            assert png == pdf[3].get_pixmap(dpi=110).tobytes("png")       # the rendered page is page 4
            assert png != pdf[0].get_pixmap(dpi=110).tobytes("png")
            assert "What to tell the customer" in pdf[3].get_text()
        with pytest.raises(PermissionError):                               # someone else's link
            desk.cited_page({"user": "sup1", "role": "supervisor"}, link)
        with pytest.raises(PermissionError, match="invalid signature"):    # page changed in the link
            desk.cited_page(me, link.replace("page=4&", "page=2&"))
        log = [r[0] for r in con.execute("SELECT result FROM kb_access_log WHERE doc_id='SOP-IMP-04_v3' AND user_id='ops1'")]
        assert "200 ok" in log and "403 invalid signature" in log
    finally:
        desk.close()


# == 3. reviewer: open, read evidence, approve, delivery; refresh repeats nothing ==========
@pytest.mark.skipif(not _sim_up(), reason="Telegram simulator not running on 127.0.0.1:8082")
def test_reviewer_approves_and_sees_delivery_without_repeats(demo):
    s, con, rcon, tid = demo
    at = app_as("ops1")
    assert not at.exception
    assert "Inbox" in texts(at)
    assert tid in [r for r in at.dataframe[0].value["Ticket"]]

    # open the ticket from the inbox
    at.selectbox(key="open_ticket").set_value(tid)
    button(at, "Open ticket").click()
    at.run()
    page = texts(at)
    assert f"Ticket #{tid} · IM269001" in page
    assert "Why is my shipment IM269001 on hold?" in page                       # customer message
    assert "pending import permit or agency approval" in page                    # draft v1
    assert "Likely cause:** Import permit / agency approval pending" in page    # timeline
    assert "SIRIM approval PRM000001 applied" in page                            # timeline event
    assert "RM1600.00" in page                                                   # D&D total
    assert "SOP-IMP-04_v3**, page 4" in page                                     # evidence link

    # read the cited page inside Streamlit
    at.button(key=f"view-{tid}-SOP-IMP-04_v3#p4").click()
    at.run()
    assert not at.exception and "Page not released" not in texts(at)
    assert con.execute("SELECT COUNT(*) FROM kb_access_log WHERE user_id='ops1' AND doc_id='SOP-IMP-04_v3' AND page=4 "
                       "AND result='200 ok'").fetchone()[0] >= 1

    # approve exactly v1
    button(at, "Approve v1 and send").click()
    at.run()
    assert "Approved v1" in texts(at)
    assert counts(con, tid) == (1, 1)
    a = con.execute("SELECT version, sha256, reviewer, reviewer_role FROM approval WHERE ticket_id=?", (tid,)).fetchone()
    v1 = con.execute("SELECT sha256 FROM reply_version WHERE ticket_id=? AND version=1", (tid,)).fetchone()[0]
    assert tuple(a) == (1, v1, "ops1", "ops")
    assert con.execute("SELECT COUNT(*) FROM ticket_audit WHERE ticket_id=? AND action='approve' AND actor='ops1' "
                       "AND version=1 AND sha256=?", (tid, v1)).fetchone()[0] == 1
    assert button(at, "Approve") is None

    # reruns of the same session and a brand-new session (browser reload) repeat nothing
    at.run()
    at.run()
    again = app_as("ops1")
    again.query_params["ticket"] = str(tid)
    again.run()
    assert "Approved, queued to send" in texts(again) and button(again, "Approve") is None
    assert counts(con, tid) == (1, 1)

    # the existing dispatcher sends it to the simulator; Streamlit shows it delivered
    from app.telegram import TelegramClient
    from app.tickets import dispatch
    client = TelegramClient.from_settings(s)
    before = sim_bot_messages()
    assert dispatch.run(con, rcon, client, once=True) == ["sent"]
    button(at, "Refresh status").click()
    at.run()
    assert "v1: Delivered" in texts(at) and "Sent to customer" in texts(at)
    assert sim_bot_messages() == before + 1
    html = urllib.request.urlopen(SIM + "/chats", timeout=5).read().decode()
    assert "is on hold because of a pending import permit or agency approval" in html

    # more reruns and another dispatcher pass: still one approval, one outbox record, one message
    at.run()
    app_as("ops1").run()
    assert dispatch.run(con, rcon, client, once=True) == []
    assert counts(con, tid) == (1, 1)
    assert sim_bot_messages() == before + 1
