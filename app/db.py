"""SQLite storage owned by this application (separate from the legacy database).

Two files:
- app.db: shipments, movements, charges, customs, permits, reference data, review items.
  Holds no direct personal identifiers (NRIC, phone, email, address, contact names).
- restricted/pii.db: party contact details and the Telegram chat mapping.
  File permissions are set to owner-only.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

APP_SCHEMA = """
CREATE TABLE IF NOT EXISTS import_run (
    run_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    summary     TEXT
);
CREATE TABLE IF NOT EXISTS source_file (
    file        TEXT PRIMARY KEY,
    sha256      TEXT NOT NULL,
    last_run_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS job (
    job_no        TEXT PRIMARY KEY,
    direction     TEXT NOT NULL,           -- IMPORT / EXPORT
    customer_name TEXT,                    -- as printed (truncated) in the job list
    party_id      TEXT,                    -- resolved party, NULL if unresolved
    carrier_code  TEXT,                    -- from the B/L prefix, matched to REF tariff
    bl_raw        TEXT,
    bl_no         TEXT,
    vessel        TEXT,
    eta_etd       TEXT,                    -- ISO date
    status        TEXT,
    src_file      TEXT NOT NULL,
    src_line      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_job_bl ON job(bl_no);
CREATE TABLE IF NOT EXISTS container_move (
    move_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    job_no     TEXT NOT NULL,
    cntr_raw   TEXT NOT NULL,
    cntr_no    TEXT NOT NULL,
    check_ok   INTEGER NOT NULL,
    size       TEXT, type TEXT, seal TEXT,
    discharge  TEXT, gate_out TEXT, gate_in TEXT, empty_return TEXT,
    src_file   TEXT NOT NULL,
    src_line   INTEGER NOT NULL,
    UNIQUE (job_no, cntr_no)
);
CREATE INDEX IF NOT EXISTS ix_move_cntr ON container_move(cntr_no);
CREATE TABLE IF NOT EXISTS charge (
    job_no      TEXT NOT NULL,
    line_no     INTEGER NOT NULL,
    code        TEXT, description TEXT, currency TEXT,
    amount      TEXT,                      -- Decimal as text
    rate        TEXT,                      -- exchange rate to MYR (1 for MYR)
    amount_myr  TEXT,                      -- amount * rate, 2 dp
    invoice TEXT, posted TEXT,
    src_file    TEXT NOT NULL,
    src_line    INTEGER NOT NULL,
    PRIMARY KEY (job_no, line_no)
);
CREATE TABLE IF NOT EXISTS charge_total (
    job_no         TEXT PRIMARY KEY,
    reported_total TEXT,                   -- MYR, as printed on the TOTAL line
    src_file       TEXT NOT NULL,
    src_line       INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS customs_decl (
    form_no    TEXT PRIMARY KEY,
    job_no     TEXT NOT NULL,
    form_type  TEXT, submit_date TEXT, status TEXT, approval_date TEXT,
    hs_code    TEXT, cif_myr TEXT, duty_myr TEXT,
    src_file   TEXT NOT NULL,
    src_line   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_customs_job ON customs_decl(job_no);
CREATE TABLE IF NOT EXISTS permit (
    permit_no  TEXT PRIMARY KEY,
    job_no     TEXT NOT NULL,
    permit_type TEXT, applied_date TEXT, approval_date TEXT, status TEXT,
    src_file   TEXT NOT NULL,
    src_line   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_permit_job ON permit(job_no);
CREATE TABLE IF NOT EXISTS party (
    party_id       TEXT PRIMARY KEY,
    name           TEXT,
    party_type     TEXT,
    country        TEXT,
    name_personal  INTEGER NOT NULL,       -- 1 if the name looks like a person / sole proprietor
    src_file       TEXT NOT NULL,
    src_line       INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ref_tariff (
    carrier_code TEXT, carrier TEXT, import_free_days INTEGER, export_free_days INTEGER,
    tier_days TEXT, rate_20 TEXT, rate_40 TEXT, valid_from TEXT,
    src_file TEXT NOT NULL, src_line INTEGER NOT NULL,
    PRIMARY KEY (carrier_code, tier_days, valid_from)
);
CREATE TABLE IF NOT EXISTS ref_hs_code (
    hs_code TEXT, direction TEXT, description TEXT, permit_needed TEXT,
    src_file TEXT NOT NULL, src_line INTEGER NOT NULL,
    PRIMARY KEY (hs_code, direction)
);
CREATE TABLE IF NOT EXISTS ref_terminal (
    code TEXT PRIMARY KEY, terminal TEXT,
    src_file TEXT NOT NULL, src_line INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ref_note (
    src_file TEXT NOT NULL, src_line INTEGER NOT NULL, text TEXT NOT NULL,
    PRIMARY KEY (src_file, src_line)
);
CREATE TABLE IF NOT EXISTS review_item (
    item_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    kind      TEXT NOT NULL,       -- malformed_row / unresolved_link / ambiguous_match / check_failed
    severity  TEXT NOT NULL,       -- error / warning / info
    src_file  TEXT,
    src_line  INTEGER,
    ref       TEXT,                -- job / container / form id the item is about
    detail    TEXT NOT NULL,       -- never contains personal data
    UNIQUE (kind, src_file, src_line, ref, detail)
);

-- Phase 2: evidence from the tracker, emails and PDFs. Text here is masked by the
-- privacy gateway (app/privacy.py); originals stay in exports/ and the restricted store.
CREATE TABLE IF NOT EXISTS evidence (
    evidence_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL,             -- tracker_row / email / document
    src_file    TEXT NOT NULL,
    src_loc     TEXT NOT NULL,             -- 'sheet=AUG 26;row=5' / 'message' / 'pages=1-2'
    doc_type    TEXT,                      -- BL / INV / PL / K1 / K2 / DO / PERMIT / UNKNOWN
    doc_no      TEXT,                      -- B/L, invoice, form or permit number
    doc_date    TEXT,                      -- ISO date (email date, document date)
    title       TEXT,                      -- masked subject / document heading
    text_masked TEXT NOT NULL,
    tags        TEXT,                      -- remark tags (English) from mixed English/Malay text
    extraction  TEXT NOT NULL,             -- native / ocr / cells / email
    confidence  REAL,                      -- OCR mean word confidence, NULL for native text
    needs_review INTEGER NOT NULL DEFAULT 0,
    UNIQUE (src_file, src_loc)
);
CREATE VIRTUAL TABLE IF NOT EXISTS evidence_fts USING fts5(title, body);  -- search index (masked text only)
CREATE TABLE IF NOT EXISTS evidence_page (
    evidence_id INTEGER NOT NULL,
    page        INTEGER NOT NULL,          -- 1-based page in the original PDF
    extraction  TEXT NOT NULL,             -- native / ocr
    rotation    INTEGER NOT NULL DEFAULT 0,
    confidence  REAL,
    PRIMARY KEY (evidence_id, page)
);
CREATE TABLE IF NOT EXISTS evidence_link (
    evidence_id INTEGER NOT NULL,
    job_no      TEXT NOT NULL,
    method      TEXT NOT NULL,             -- job / bl / container / invoice
    status      TEXT NOT NULL,             -- linked / review
    detail      TEXT,
    PRIMARY KEY (evidence_id, job_no)
);
CREATE INDEX IF NOT EXISTS ix_evlink_job ON evidence_link(job_no);
CREATE TABLE IF NOT EXISTS doc_field (
    evidence_id INTEGER NOT NULL,
    field       TEXT NOT NULL,             -- consignee / gross_weight_kg / packages / goods_qty
    raw_value   TEXT,                      -- as printed (masked if it carries a person's name)
    norm_value  TEXT,
    unit        TEXT,
    page        INTEGER,                   -- PDF page the value was read from
    certain     INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (evidence_id, field)
);
CREATE TABLE IF NOT EXISTS doc_comparison (
    job_no     TEXT NOT NULL,
    field      TEXT NOT NULL,
    ev_a       INTEGER NOT NULL,
    ev_b       INTEGER NOT NULL,
    value_a    TEXT, value_b TEXT,
    result     TEXT NOT NULL,              -- match / cosmetic / mismatch / uncertain / not_comparable
    detail     TEXT,
    PRIMARY KEY (job_no, field, ev_a, ev_b)
);

-- Phase 4: procedure and closed-case catalog and search index (masked text only).
CREATE TABLE IF NOT EXISTS kb_document (
    doc_id        TEXT PRIMARY KEY,        -- 'SOP-IMP-04_v3' / 'CC-2025-001'
    kind          TEXT NOT NULL,           -- procedure / case
    doc_code      TEXT NOT NULL,           -- 'SOP-IMP-04' / 'CC-2025-001'
    version       INTEGER,
    title         TEXT,
    effective_date TEXT,                   -- ISO; closed date for cases
    status        TEXT,                    -- register status (Current / Superseded) or 'Historical'
    file          TEXT NOT NULL,           -- path relative to company_files/
    sha256        TEXT,
    pages         INTEGER,
    eligible      INTEGER NOT NULL DEFAULT 0, -- procedure version in force on the scenario date
    direction     TEXT,                    -- IMPORT / EXPORT / NULL (both)
    job_no        TEXT, carrier TEXT,
    cause_code    TEXT,                    -- cases: related procedure code from 'Cause found'
    quality       TEXT,                    -- cases: complete / incomplete / questionable
    quality_notes TEXT,
    src_file      TEXT NOT NULL,           -- register / case index the row came from
    src_line      INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_passage (
    passage_id    TEXT PRIMARY KEY,        -- '<doc_id>_p<page>_s<section>', stable across rebuilds
    doc_id        TEXT NOT NULL,
    page          INTEGER NOT NULL,        -- physical PDF page, 1-based
    section       TEXT NOT NULL,           -- printed section number ('3')
    section_title TEXT,
    text_masked   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_kb_passage_doc ON kb_passage(doc_id);
CREATE VIRTUAL TABLE IF NOT EXISTS kb_passage_fts USING fts5(passage_id UNINDEXED, title, body,
    tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS kb_flag (
    kind     TEXT NOT NULL,                -- missing_pdf / contradictory_register / pdf_register_mismatch / ...
    doc_id   TEXT,
    detail   TEXT NOT NULL,
    UNIQUE (kind, doc_id, detail)
);
CREATE TABLE IF NOT EXISTS kb_meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS kb_result_cache (
    catalog_version TEXT NOT NULL, method TEXT NOT NULL, query_key TEXT NOT NULL, result_json TEXT NOT NULL,
    PRIMARY KEY (catalog_version, method, query_key)
);
CREATE TABLE IF NOT EXISTS kb_trace (          -- retrieval trace: masked query and returned passage ids
    trace_id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, method TEXT NOT NULL,
    catalog_version TEXT, query_masked TEXT NOT NULL, result_ids TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_access_log (
    ts TEXT NOT NULL, user_id TEXT, role TEXT, doc_id TEXT, page INTEGER, result TEXT NOT NULL
);
-- Phase 5: staff, tickets, reply versions, approvals, outbox, audit (no chat ids or raw messages here)
CREATE TABLE IF NOT EXISTS staff_user (
    user_id TEXT PRIMARY KEY, role TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL, created_by TEXT
);
CREATE TABLE IF NOT EXISTS ticket (
    ticket_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    inbound_key    TEXT NOT NULL UNIQUE,     -- '<bot_id>:<update_id>': one ticket per Telegram update
    chat_ref       TEXT NOT NULL,            -- pseudonymous chat key; the chat id stays in the restricted store
    party_id       TEXT,                     -- customer linked to the chat at intake (NULL = unlinked)
    received_at    TEXT NOT NULL,
    message_masked TEXT NOT NULL,
    intent         TEXT,
    job_no         TEXT,
    refs_json      TEXT,
    status         TEXT NOT NULL,            -- NEW / PENDING_REVIEW / MANUAL_REPLY_NEEDED / APPROVED / SENT / REJECTED / CLOSED
    reason         TEXT,                     -- why manual / blocked / uncertain
    evidence_json  TEXT,                     -- masked evidence snapshot for the reviewer
    current_version INTEGER,
    assigned_to    TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ticket_status ON ticket(status);
CREATE TABLE IF NOT EXISTS reply_version (
    ticket_id   INTEGER NOT NULL REFERENCES ticket(ticket_id),
    version     INTEGER NOT NULL,
    text        TEXT NOT NULL,
    sha256      TEXT NOT NULL,
    author_kind TEXT NOT NULL,               -- draft / staff_edit / staff_manual / template
    author      TEXT,                        -- staff user, or 'system' for drafts
    citations_json TEXT,
    based_on    INTEGER,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (ticket_id, version)
);
CREATE TABLE IF NOT EXISTS approval (
    approval_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id     INTEGER NOT NULL, version INTEGER NOT NULL, sha256 TEXT NOT NULL,
    reviewer      TEXT NOT NULL, reviewer_role TEXT NOT NULL, approved_at TEXT NOT NULL,
    UNIQUE (ticket_id, version)
);
CREATE TABLE IF NOT EXISTS outbox (
    outbox_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id   INTEGER NOT NULL, version INTEGER NOT NULL, sha256 TEXT NOT NULL,
    approval_id INTEGER NOT NULL REFERENCES approval(approval_id),
    chat_ref    TEXT NOT NULL,
    status      TEXT NOT NULL,               -- queued / sending / retry / sent / failed / uncertain / blocked / cancelled
    attempts    INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT, lease_owner TEXT, lease_until TEXT,
    tg_message_id INTEGER, last_error TEXT,
    created_at  TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE (ticket_id, version)              -- one outgoing record per approved reply version
);
CREATE TABLE IF NOT EXISTS ticket_audit (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER, ts TEXT NOT NULL, actor TEXT NOT NULL, role TEXT, action TEXT NOT NULL,
    from_status TEXT, to_status TEXT, version INTEGER, sha256 TEXT, detail TEXT
);
-- Phase 6: sign-in sessions, durable review reminders, procedure uploads
CREATE TABLE IF NOT EXISTS staff_session (
    token_sha TEXT PRIMARY KEY,               -- only a hash of the cookie value is stored
    user_id TEXT NOT NULL, csrf TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_reminder (
    reminder_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id     INTEGER NOT NULL,
    pending_since TEXT NOT NULL,              -- the review episode this reminder belongs to
    due_at        TEXT NOT NULL,
    ref           TEXT NOT NULL UNIQUE,       -- opaque reference printed in the email, used to reconcile
    status        TEXT NOT NULL,              -- scheduled / sending / uncertain / retry / sent / cancelled / failed
    recipients_json TEXT, attempts INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT, lease_until TEXT, last_error TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, sent_at TEXT,
    UNIQUE (ticket_id, pending_since)         -- one reminder per ticket per review episode
);
CREATE TABLE IF NOT EXISTS procedure_upload (
    upload_id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT NOT NULL, sha256 TEXT NOT NULL UNIQUE,
    stored_as TEXT NOT NULL, size INTEGER NOT NULL, uploaded_by TEXT NOT NULL, uploaded_at TEXT NOT NULL,
    status TEXT NOT NULL                       -- received: waits for the catalog review (Phase 4 kb-index)
);
-- Phase 7: one masked trace per model call (no payload or output text), retention runs
CREATE TABLE IF NOT EXISTS ai_trace (
    trace_id TEXT PRIMARY KEY, ts TEXT NOT NULL, component TEXT NOT NULL,
    prompt_version TEXT, retrieval_version TEXT, model TEXT,
    ticket_id INTEGER, job_no TEXT,
    payload_chars INTEGER, payload_sha TEXT,
    attempts INTEGER NOT NULL DEFAULT 0, duration_ms INTEGER,
    outcome TEXT NOT NULL,          -- validated / invalid / failed / timeout / rate_limited / blocked
    validation_json TEXT, fallback_reason TEXT
);
CREATE INDEX IF NOT EXISTS ai_trace_ts ON ai_trace(ts);
"""

# Phase 6 columns added to existing Phase 5 tables (SQLite has no ADD COLUMN IF NOT EXISTS)
APP_COLUMNS = {
    "staff_user": [("email", "TEXT"), ("supervisor", "TEXT"), ("password_hash", "TEXT")],
    "ticket": [("pending_since", "TEXT")],
    # Phase 8: provider-reported token usage per model call (NULL when the client reports none)
    "ai_trace": [("input_tokens", "INTEGER"), ("output_tokens", "INTEGER"), ("cache_read_tokens", "INTEGER"),
                 ("cache_write_tokens", "INTEGER")],
}

RESTRICTED_SCHEMA = """
CREATE TABLE IF NOT EXISTS party_contact (
    party_id TEXT PRIMARY KEY,
    address TEXT, reg_no TEXT, nric TEXT, contact_name TEXT, phone TEXT, email TEXT,
    src_file TEXT NOT NULL, src_line INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_link (
    chat_id TEXT PRIMARY KEY,
    party_id TEXT NOT NULL,
    company TEXT, contact_name TEXT, phone TEXT,
    src_file TEXT NOT NULL, src_line INTEGER NOT NULL
);
-- Phase 2
CREATE TABLE IF NOT EXISTS known_person (
    name_key TEXT PRIMARY KEY,             -- upper-cased, single-spaced
    name     TEXT NOT NULL,
    source   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ocr_page (          -- local OCR results (word boxes), keyed by file hash
    sha256 TEXT NOT NULL, page INTEGER NOT NULL,
    words_json TEXT NOT NULL, confidence REAL, rotation INTEGER,
    PRIMARY KEY (sha256, page)
);
CREATE TABLE IF NOT EXISTS field_raw (       -- unmasked document field values (names may be personal)
    evidence_id INTEGER NOT NULL, field TEXT NOT NULL, raw_value TEXT, norm_value TEXT,
    PRIMARY KEY (evidence_id, field)
);
CREATE TABLE IF NOT EXISTS raw_text (       -- unmasked extracted text, for staff verification only
    src_file TEXT NOT NULL, src_loc TEXT NOT NULL, text TEXT NOT NULL,
    PRIMARY KEY (src_file, src_loc)
);
CREATE TABLE IF NOT EXISTS tracker_person (  -- PIC and customer contact columns
    src_file TEXT NOT NULL, src_loc TEXT NOT NULL, pic TEXT, contact TEXT,
    PRIMARY KEY (src_file, src_loc)
);
-- Phase 5: Telegram intake (raw updates and chat ids are personal data: restricted store only)
CREATE TABLE IF NOT EXISTS tg_update (
    bot_id TEXT NOT NULL, update_id INTEGER NOT NULL,
    chat_id TEXT, raw_json TEXT NOT NULL, received_at TEXT NOT NULL,
    processed_at TEXT, ticket_id INTEGER, note TEXT,
    PRIMARY KEY (bot_id, update_id)
);
CREATE TABLE IF NOT EXISTS tg_checkpoint (
    bot_id TEXT PRIMARY KEY, next_offset INTEGER NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tg_chat (chat_ref TEXT PRIMARY KEY, chat_id TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS chat_link_change (     -- admin changes; the latest one overrides the CSV seed
    change_id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL, party_id TEXT, action TEXT NOT NULL, admin TEXT NOT NULL, ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS worker_lease (name TEXT PRIMARY KEY, owner TEXT NOT NULL, until REAL NOT NULL);
"""


def connect(path: Path, schema: str, restricted: bool = False) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    if restricted:
        os.chmod(path.parent, 0o700)
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")  # Phase 7: readers do not block the single writer under load
    con.executescript(schema)
    if restricted:
        os.chmod(path, 0o600)
    return con


def _add_columns(con: sqlite3.Connection, columns: dict):
    for table, cols in columns.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, typ in cols:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
    con.commit()


def connect_app(settings) -> sqlite3.Connection:
    con = connect(settings.db_path, APP_SCHEMA)
    _add_columns(con, APP_COLUMNS)
    # tickets that entered review before Phase 6 had no pending_since: start their clock at the last update
    con.execute("UPDATE ticket SET pending_since=updated_at WHERE pending_since IS NULL "
                "AND status IN ('PENDING_REVIEW','MANUAL_REPLY_NEEDED')")
    con.commit()
    return con


def connect_restricted(settings) -> sqlite3.Connection:
    return connect(settings.restricted_db_path, RESTRICTED_SCHEMA, restricted=True)
