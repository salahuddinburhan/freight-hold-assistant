# Security, load management and AI harness

Results below are recorded results from Phases 5–8 (8 December 2026) unless marked otherwise.

## 1. Security and roles

| Control | Implementation | Evidence |
| --- | --- | --- |
| Sign-in | PBKDF2-SHA256 (200,000 iterations, salt per user). Random session token in an HttpOnly, SameSite=Strict cookie; only its hash is stored. 8-hour sessions. Lockout after 5 failures in 15 minutes. | `test_sign_in_lockout_and_minimal_audit` |
| Server-side authority | `require()`, `require_ticket()` and `review_scope()` are called by every service function. Out-of-queue tickets return 404, the same as missing tickets. Admin cannot approve. | `test_role_matrix_on_direct_endpoints`; live probe: anonymous 401, admin approve 403, other ops 404, supervisor reaching admin pages 403 |
| CSRF | Every POST must carry the session's token | `test_post_without_csrf_token_is_refused` |
| Cited PDFs | HMAC-signed, expiring link **and** a session of the same user with the same current role | Live: anonymous 401, another user's link 403, owner 200 |
| Prompt injection | Customer text is data: unsafe or instruction-like messages go to manual before any lookup; model input wraps the text as `<customer_message>`; the validator rejects invented citations, amounts, dates and promises; the chatbot has no write path and refuses role-change and override phrasing | `test_injected_instructions_stay_source_text`, `test_injection_in_evidence_or_model_output_cannot_act`, `test_chatbot_refuses_writes` |
| Secrets | `.env` only (mode 600, git-ignored). The token is masked in `repr()` and in errors. `security-scan` searches publishable files for credential-shaped strings. | Phase 9 scan: 0 secrets, 0 permission problems |
| Unsafe files | Uploads: last path component only, `.pdf`, `%PDF-` header and `%%EOF` trailer, no `/JavaScript`, `/Launch` or `/EmbeddedFile`, 1 byte to 20 MB. OCR images go to a 0700 temp folder and are deleted. | `test_upload_format_path_and_size_validation` |
| Headers | Content-Security-Policy (`frame-ancestors 'none'`, `object-src 'none'`), `Secure` cookie on an https base URL; request logs drop query strings | `test_security_headers` |
| Audit | `ticket_audit` records who asked (intake), triage, assignment, every view that needs review, edits, approvals (version and hash), rejections, sends, reveals, denied attempts and admin changes. `kb_access_log` records every cited-page request. | Masked sample in [`logs/masked_run_log.md`](../logs/masked_run_log.md) |

## 2. Load management

| Concern | Design | Measured |
| --- | --- | --- |
| No message lost | Raw update and checkpoint are committed in one transaction before the ticket exists | Checkpoint not advanced when recording fails (test) |
| No message answered twice | `inbound_key UNIQUE`; approval bound to a version; `outbox UNIQUE(ticket, version)`; single-consumer lease; uncertain sends wait for staff | 60 updates delivered 4× by 7 concurrent pollers → 60 tickets. 4 reviewers × 12 tickets → 12 approvals; 3 dispatchers → 12 messages. Two supervisors approving together → 200 + 409, 1 outbox row. |
| Many customers | Per-chat burst limit (20 per 10 min): later messages still become tickets but skip lookup and model work. Triage batch limit 200, oldest first. | Burst limit test: exactly 12 manual at limit 12 |
| Many staff | SQLite in WAL mode, threaded server | 240 staff requests from 4 users: p50 2.9 ms, p95 8.1 ms |
| Caching | KB result cache keyed to the catalog version; local embeddings | 221 cached KB queries; KB build 0.86 s |
| Model rate | Durable limit `MODEL_CALLS_PER_MINUTE` (30), counted in `ai_trace`, so it holds across processes | Test |
| Timeouts and retries | Model: wall-clock timeout (30 s), at most 1 retry for transient errors only. Telegram: pre-send errors retried with backoff (max 5); uncertain sends never retried blindly. SMTP: same pattern, reconciled against the mailbox. | A 4 s model hang is cut at 1 s (test) |
| Degradation | Model slow or down → ticket goes to manual, keeping the diagnosis, D&D and sources. The manual path (edit, approve, send) does not need the model. | Live outage: 20 messages → 20 tickets in 1.32 s, all usable |
| Restart | Leases expire; reminders `UNIQUE(ticket, pending_since)` | `kill -9` of the web app during load: restart 0.21 s, 0 lost tickets, 0 duplicate reminders |

The simple load test above was run with a local script that is not published, because it uses course shipment references.

## 3. AI harness

| Element | Implementation |
| --- | --- |
| Prompts | Two prompts, also published in [`prompts/`](../prompts/): `diagnosis-summary` and `reply-wording`. Both are off by default. |
| Versioning | `prompt_version = name-<sha8 of system text + schema>` (current: `diagnosis-summary-8e2f36a4`, `reply-wording-c9618be8`). Retrieval version `cat:<catalog>/emb:<fingerprint>`. |
| Structured output | JSON schema in the request; parsed, then validated |
| Validation | Summary: every citation must be one supplied for this request; the cause must be a supported candidate (or `undetermined` when withheld); ISO dates. Draft: citations from this ticket's sources, procedures in force, identifiers of the resolved job, RM amounts equal to the calculated totals, no promise, waiver or refund wording, no personal data, ≤3,500 characters. KB answers: document, section and page must match the catalog, and ≥60% of the claim's words must be in the cited passage. |
| Guardrails | Privacy gate before the call; topic gate for "no matching procedure or case"; withheld diagnosis cannot be overridden; history labelled "not evidence about this shipment" |
| Fallback | Any failure → manual reply with the reason; the deterministic result stays on the ticket |
| Tracing | One `ai_trace` row per call: purpose, prompt version, retrieval version, payload hash and size, outcome, attempts, duration, provider tokens (input, output, cache read and write). No payload or model text is stored. `python -m app.cli ai-traces`. |
| Tool calls | None given to the model. Retrieval and lookups are done by code before the call, so the model cannot query other customers' data. |
