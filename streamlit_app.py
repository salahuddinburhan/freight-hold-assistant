"""Optional Streamlit frontend for the Selat Bestari Shipment Desk: inbox and ticket review.

Run:  .venv/bin/streamlit run streamlit_app.py      (same environment variables as `app web`)

The existing staff web app (`python -m app.cli web`) stays the full tool. This frontend covers the
review inbox and the ticket review screen only, and calls the same services through
`app.streamlit_adapter`; every role, queue and version check happens there, on the server.
Screens it does not cover are linked to the web app.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import streamlit as st  # noqa: E402

from app.streamlit_adapter import OUTBOX_LABELS, Desk, status_label  # noqa: E402
from app.tickets.common import Conflict, NotFound, PermissionDenied  # noqa: E402

st.set_page_config(page_title="Shipment Desk", page_icon="🚢", layout="wide")

BADGE = {"PENDING_REVIEW": "orange", "MANUAL_REPLY_NEEDED": "red", "APPROVED": "blue", "SENT": "green",
         "REJECTED": "gray", "CLOSED": "gray"}
# Static styling only; no customer text is ever passed through unsafe HTML.
st.markdown("""<style>
section[data-testid="stSidebar"] a {color:#7dd3c8 !important}
div[data-testid="stMetricValue"] {font-size:1.6rem}
.block-container {padding-top:2rem}
</style>""", unsafe_allow_html=True)


@st.cache_resource
def _prepare() -> bool:
    Desk.prepare()
    return True


def badge(status: str) -> None:
    st.badge(status_label(status), color=BADGE.get(status, "gray"))


def run_action(fn, ok_msg: str) -> None:
    """Call one service action; report refusals as the web app does. Rerun on success so the
    button click is consumed and a reload cannot replay it."""
    try:
        fn()
    except PermissionDenied:
        st.error("Not allowed for your role.")
        return
    except (NotFound, KeyError):
        st.error("Ticket not found in your queue.")
        return
    except Conflict as e:
        st.warning(f"Not done: {e}")
        return
    except ValueError as e:
        st.error(str(e))
        return
    st.session_state["flash"] = ok_msg
    st.rerun()


# -- sign-in ----------------------------------------------------------------------------
def sign_in_screen(desk: Desk) -> None:
    _, mid, _ = st.columns([1, 1.2, 1])
    with mid:
        st.title("Shipment Desk")
        st.caption("Selat Bestari staff review · sign in with your staff account")
        with st.form("signin"):
            user = st.text_input("User", autocomplete="username")
            pw = st.text_input("Password", type="password", autocomplete="current-password")
            if st.form_submit_button("Sign in", type="primary", width="stretch"):
                token = desk.sign_in(user.strip(), pw)
                if token:
                    st.session_state["token"] = token
                    st.rerun()
                st.error("Wrong user name or password.")


# -- sidebar ----------------------------------------------------------------------------
def sidebar(desk: Desk, me: dict) -> None:
    with st.sidebar:
        st.markdown("### Selat Bestari\n**Shipment Desk**")
        st.caption(f"Signed in as **{me['user']}** ({me['role']})")
        if me["role"] in ("ops", "supervisor"):
            st.metric("Awaiting your review", desk.pending_count(me["user"]))
            if st.button("Inbox", width="stretch", type="primary"):
                st.query_params.clear()
                st.rerun()
        st.divider()
        st.markdown("**In the staff web app**")
        links = []
        if me["role"] == "supervisor":
            links.append(("Overdue reviews", "/overdue"))
        if me["role"] == "admin":
            links += [("Users and roles", "/admin/users"), ("Telegram links", "/admin/links"),
                      ("Procedure uploads", "/admin/procedures"), ("Audit log", "/admin/audit")]
        links.append(("Assistant", "/chat"))
        for label, path in links:
            st.markdown(f"[{label} ↗]({desk.web_url(path)})")
        st.caption("These screens open in the existing web app and need a sign-in there.")
        st.divider()
        if st.button("Sign out", width="stretch"):
            desk.sign_out(st.session_state.pop("token", None))
            st.query_params.clear()
            st.rerun()


# -- inbox ------------------------------------------------------------------------------
def inbox(desk: Desk, me: dict) -> None:
    st.title("Inbox")
    show_all = st.toggle("Include approved, sent, rejected and closed tickets", value=False)
    rows = desk.queue(me["user"], include_closed=show_all)
    f1, f2, f3, f4 = st.columns([2, 2, 1.5, 1.5])
    labels = sorted({status_label(r["status"]) for r in rows})
    pick = f1.multiselect("Status", labels, default=labels)
    intents = sorted({i for r in rows for i in (r["intent"] or "").split(",") if i})
    want = f2.multiselect("Request type", intents)
    job = f3.text_input("Job no. contains").strip().upper()
    reviewers = sorted({r["assigned_to"] or "unassigned" for r in rows})
    who = f4.selectbox("Reviewer", ["Any"] + reviewers)
    shown = [r for r in rows
             if status_label(r["status"]) in pick
             and (not want or set((r["intent"] or "").split(",")) & set(want))
             and (not job or job in (r["job_no"] or ""))
             and (who == "Any" or (r["assigned_to"] or "unassigned") == who)]
    st.caption(f"{len(shown)} of {len(rows)} ticket(s)")
    table = [{"Ticket": r["ticket_id"], "Status": status_label(r["status"]), "Request": r["intent"] or "-",
              "Job": r["job_no"] or "-", "Reviewer": r["assigned_to"] or "unassigned",
              "Draft": f"v{r['current_version']}" if r["current_version"] else "none",
              "Waiting since": (r["pending_since"] or "")[:16].replace("T", " ")} for r in shown]
    ev = st.dataframe(table, hide_index=True, width="stretch", on_select="rerun",
                      selection_mode="single-row", key="inbox_table")
    sel = getattr(getattr(ev, "selection", None), "rows", None) if ev is not None else None
    if sel:
        st.query_params["ticket"] = str(shown[sel[0]]["ticket_id"])
        st.rerun()
    if shown:
        c1, c2 = st.columns([3, 1])
        tid = c1.selectbox("Open ticket", [r["ticket_id"] for r in shown],
                           format_func=lambda t: f"#{t}", label_visibility="collapsed", key="open_ticket")
        if c2.button("Open ticket", type="primary", width="stretch"):
            st.query_params["ticket"] = str(tid)
            st.rerun()


# -- ticket review ----------------------------------------------------------------------
def ticket_screen(desk: Desk, me: dict, tid: int) -> None:
    if st.button("← Back to inbox"):
        st.query_params.clear()
        st.rerun()
    try:
        t = desk.ticket(me["user"], tid)
    except PermissionDenied:
        st.error("Not allowed for your role: tickets are reviewed by ops and supervisor accounts.")
        return
    except (NotFound, KeyError):
        st.error("Ticket not found in your queue.")
        return
    cur = next((v for v in t["versions"] if v["version"] == t["current_version"]), None)
    h1, h2 = st.columns([3, 1])
    h1.title(f"Ticket #{t['ticket_id']} · {t['job_no'] or 'no job'}")
    with h2:
        badge(t["status"])
        st.caption(f"Reviewer: {t['assigned_to'] or 'unassigned'} · request: {t['intent'] or '-'}")
    if t["reason"]:
        st.info(t["reason"])
    left, right = st.columns([3, 2], gap="large")
    with left:
        review_column(desk, me, t, cur)
    with right:
        evidence_column(desk, me, t)


def review_column(desk: Desk, me: dict, t: dict, cur: dict | None) -> None:
    tid, u = t["ticket_id"], me["user"]
    st.subheader("Customer message (masked)")
    with st.container(border=True):
        st.text(t["message_masked"] or "")
    st.subheader(f"Draft reply v{cur['version']} ({cur['author_kind']})" if cur else "Draft reply")
    if cur:
        with st.container(border=True):
            st.text(cur["text"])
        cites = json.loads(cur["citations_json"] or "[]")
        if cites:
            with st.expander("What each sentence cites"):
                st.dataframe([{"Kind": p["kind"], "Sentence": p["text"], "Cites": ", ".join(p.get("citations", []))}
                              for p in cites], hide_index=True, width="stretch")
    else:
        st.caption("No draft. Write a reply or use a template.")
        if t["evidence"].get("suggested_template"):
            st.caption(f"Suggested template: **{t['evidence']['suggested_template']}**")

    if t["status"] in ("PENDING_REVIEW", "MANUAL_REPLY_NEEDED"):
        st.subheader("Review")
        v = t["current_version"]
        if cur and t["status"] == "PENDING_REVIEW":
            if st.button(f"Approve v{v} and send", type="primary", key=f"approve-{tid}-{v}"):
                run_action(lambda: desk.approve(u, tid, v), f"Approved v{v}. The dispatcher will send it.")
        tabs = ["Edit", "Template", "Reject"] + (["Reassign"] if me["role"] == "supervisor" else [])
        tab = st.tabs(tabs)
        with tab[0]:
            with st.form(f"edit-{tid}-{v}"):
                text = st.text_area("Reply text", value=cur["text"] if cur else "", height=220)
                if st.form_submit_button("Save as new version"):
                    run_action(lambda: desk.edit(u, tid, text, v), "Saved as a new version. It needs approval.")
        with tab[1]:
            tpl = st.selectbox("Template", desk.templates(), key=f"tpl-{tid}")
            if st.button("Use template", key=f"tplbtn-{tid}-{v}"):
                run_action(lambda: desk.use_template(u, tid, tpl, v), f"Template '{tpl}' saved as a new version.")
        with tab[2]:
            reason = st.text_input("Reason", key=f"reason-{tid}")
            if st.button("Reject", key=f"reject-{tid}-{v}"):
                run_action(lambda: desk.reject(u, tid, reason), "Rejected.")
        if me["role"] == "supervisor":
            with tab[3]:
                to = st.selectbox("Reviewer", desk.reviewers(), key=f"to-{tid}")
                if st.button("Reassign", key=f"reassign-{tid}"):
                    run_action(lambda: desk.reassign(u, tid, to), f"Reassigned to {to}.")

    st.subheader("Delivery")
    if not t["outbox"]:
        st.caption("Nothing approved yet.")
    for o in t["outbox"]:
        line = f"v{o['version']}: {OUTBOX_LABELS.get(o['status'], o['status'])}"
        if o["status"] == "sent":
            st.success(line)
        elif o["status"] in ("failed", "blocked", "uncertain"):
            st.error(f"{line}. {o['last_error'] or ''}")
        else:
            st.info(f"{line} · attempts {o['attempts']}")
    if any(o["status"] == "uncertain" for o in t["outbox"]):
        st.caption("Reconcile uncertain sends with `app tg-reconcile` (not in Streamlit).")
    if t["outbox"]:
        st.button("Refresh status", key=f"refresh-{tid}")  # a plain rerun: re-reads, changes nothing
    if me["role"] == "supervisor":
        with st.expander("Approval history"):
            st.dataframe([{"Time": a["ts"], "Who": a["actor"], "Action": a["action"], "Version": a["version"],
                           "Status": a["to_status"]} for a in t["history"]], hide_index=True, width="stretch")


def evidence_column(desk: Desk, me: dict, t: dict) -> None:
    ev = t["evidence"]
    diag = ev.get("diagnosis") or {}
    st.subheader("Timeline")
    if diag.get("likely_cause"):
        c = diag["likely_cause"]
        st.markdown(f"**Likely cause:** {c['label']} ({c['state']}) since {c.get('since') or '?'}  \n"
                    f"Cites {', '.join(c.get('citations', []))}")
    if diag.get("timeline"):
        with st.container(height=300):
            for e in diag["timeline"]:
                st.markdown(f"**{e['date'] or 'undated'}** · {e['kind']} · `{e['citation']}`")
                st.text(e["event"])  # plain text: masked evidence is never rendered as markdown
    else:
        st.caption("No shipment timeline (no linked job).")
    for g in diag.get("gaps", []):
        st.caption(f"Gap: {g}")

    st.subheader("D&D breakdown")
    dnd = ev.get("dnd")
    if not dnd:
        st.caption("No demurrage or detention question on this ticket.")
    else:
        st.metric("Total so far" + (" (provisional)" if dnd.get("provisional") else ""), f"RM{dnd['total']}")
        for c in dnd["containers"]:
            with st.expander(f"{c['cntr_no']} · {c['size']}′ · RM{c['total']}", expanded=False):
                st.caption(f"Free {c['free_days']} days to {c['last_free_date']}; chargeable "
                           f"{c['chargeable_days']} days from {c['first_chargeable_date']}")
                st.dataframe([{"Tier": x["tier"], "Days": x["days"], "Rate (RM)": x["rate"], "Amount (RM)": x["amount"],
                               "From": x["first_date"], "To": x["last_date"]} for x in c["tiers"]],
                             hide_index=True, width="stretch")
                for a in c.get("attribution", []):
                    st.caption(f"{a['days']} day(s), RM{a['amount']} attributed to {a['cause']} "
                               f"(payer {a['payer']}) · cites {', '.join(a['citations'])}")
                for n in c.get("notes", []):
                    st.caption(n)

    st.subheader("Evidence")
    links = {k: v for k, v in (t.get("links") or {}).items() if v}
    if not links:
        st.caption("No cited procedure or case pages.")
    for key, link in sorted(links.items()):
        doc, page = key.split("#p")
        c1, c2 = st.columns([2, 1])
        c1.markdown(f"**{doc}**, page {page}")
        if c2.button("View page", key=f"view-{t['ticket_id']}-{key}"):
            st.session_state["view_page"] = (t["ticket_id"], key)
        if st.session_state.get("view_page") == (t["ticket_id"], key):
            try:
                doc_id, pno, png = desk.cited_page(me, link)
                st.image(png, caption=f"{doc_id} · page {pno}")
            except PermissionError as e:
                st.error(f"Page not released: {e}")
            st.link_button(f"Open full PDF at page {page} (web app)", link)
    sources = diag.get("sources") or {}
    if sources:
        with st.expander("Source records cited in the timeline"):
            st.dataframe([{"Cite": k, "Kind": v.get("kind"), "File": v.get("file"), "Where": v.get("loc")}
                          for k, v in sources.items()], hide_index=True, width="stretch")
    for h in (ev.get("kb") or {}).get("historical", []):
        st.caption(f"{h.get('label', 'Historical case')} ({h.get('case_id')})")


# -- main -------------------------------------------------------------------------------
def main() -> None:
    _prepare()
    desk = Desk()
    try:
        me = desk.me(st.session_state.get("token"))
        if not me:
            st.session_state.pop("token", None)
            sign_in_screen(desk)
            return
        sidebar(desk, me)
        if flash := st.session_state.pop("flash", None):
            st.success(flash)
        tid = st.query_params.get("ticket")
        if tid and tid.isdigit():
            ticket_screen(desk, me, int(tid))
        elif me["role"] in ("ops", "supervisor"):
            inbox(desk, me)
        else:
            st.title("Shipment Desk")
            st.info("Admin accounts manage users, Telegram links and procedures. Those screens are in the "
                    "staff web app (links in the sidebar). Admins cannot open or approve tickets.")
    finally:
        desk.close()


main()
