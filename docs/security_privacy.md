# Security, privacy and reliability (Phase 7)

This builds on `docs/personal_data_inventory.md` (Phases 1–2). It describes where personal data goes in the integrated workflow (Phases 1–6), who can see originals, the retention and incident rules, and the controls tested in Phase 7. No real values appear here.

## 1. Data flow and trust boundaries

Zone A is `data/restricted/` (folder 0700, files 0600, operating-system access only). Zone B is `data/app.db` (masked application data, reached only through the staff app and CLI with role checks). Zone C is outside the machine.

| Component | Receives | Stores | Zone | Who can read it |
| --- | --- | --- | --- | --- |
| Legacy exports, tracker, e-mails, PDFs and scans (`exports/`, `company_files/`) | Files from the permitted exports | Originals stay where they are and are never copied into the app | File system | OS users with folder access. The app has no endpoint for them. |
| Import and evidence (Phases 1–2) | Originals | Masked text in `evidence`/FTS. Contacts, IDs, raw text, OCR word boxes and unmasked field values go to `pii.db`. | A + B | Masked text: staff screens. Raw values: OS only. |
| OCR | Page images | Word boxes only, in `pii.db`. Images live in a 0700 temp folder and are deleted after each page. | A | OS only |
| KB index (Phase 4) | Procedure and closed-case PDFs | Masked passages and local vectors in `app.db`. Case header names go to `known_person`. | A + B | Search for all roles. Cited pages need a signed link plus the matching session (`kb_access_log`). |
| Telegram intake (Phase 5) | Customer updates from the Bot API | Raw update and chat ID in `pii.db` (`tg_update`, `tg_chat`). The ticket holds the masked text and an HMAC chat reference. The sender's profile name goes to `known_person` (new in Phase 7). | C → A + B | Masked ticket: reviewers in scope. Original text: the ticket's reviewer through `tickets show --reveal` (audited `reveal_message`). |
| Triage and drafting | Raw text, used only to classify and find references. Masked evidence. | Masked `evidence_json`, draft `reply_version`, `ai_trace` | B | Reviewers in scope |
| AI model (optional, off by default) | Masked payload from `PrivacyGateway.for_model()` only | Nothing is stored locally except the `ai_trace` row (hash and size, no text) | C | n/a |
| Embeddings | Masked passages and queries (`for_index()`) | Vectors in `app.db` | B, computed locally | n/a. Nothing leaves the machine. |
| Outgoing Telegram reply | The approved reply version (job and container references of that customer only) | `outbox` (status, message ID) | B → C | Reviewers in scope |
| Reminder e-mail (Phase 6) | Ticket number, waiting time and sign-in link | `review_reminder` (staff addresses) | B → C (SMTP) | Supervisors (overdue view) |
| Staff app logs | Method, path and status (query strings are dropped since Phase 7) | stderr only | B | Operator |
| Audit (`ticket_audit`, `kb_access_log`) | Actor, role, action, IDs | `app.db` | B | Supervisors (all), admin (non-ticket rows) |

**Re-identification.** The pseudonym key (`mask.key`), link-signing key (`link.key`), name list (`known_person`), chat IDs and raw messages exist only in zone A. The app offers no endpoint that turns a pseudonym back into a name. The only re-identifying read is `review.show(..., reveal=True)`. It needs the `reveal` permission and the ticket in the caller's queue, and every use is audited.

**External processing (transfer note).**
- **Telegram.** Customers start the conversation on Telegram. Their messages are processed by Telegram before we receive them, and approved replies are delivered through it. Replies contain only that customer's own shipment details, and every send is re-checked for ownership.
- **SMTP relay.** Reminder e-mails contain no customer data. This was verified for every reminder in tests and live.
- **AI model.** Only when `DRAFT_MODEL_ENABLED`/`SUMMARY_MODEL_ENABLED=1`, which is not set in this project. If it is enabled, masked text goes to the model provider, which is likely outside Malaysia. Before switching it on, the company should check the provider's data-processing terms and regions. It should also record a transfer assessment under the PDPA cross-border rule (s.129, as amended in 2024). *That legal reading is not verified here and needs the company's data-protection officer.* What the provider can receive is masked, re-checked text: no images, no IDs, no contact details, and pseudonymised names.

## 2. Retention and deletion (proposed defaults; no company rule was found in the procedures)

| Data | Rule | Mechanism |
| --- | --- | --- |
| Staff sessions | Delete after expiry (8 h) | `retention --apply` |
| Raw Telegram messages | Redact 90 days after the ticket is SENT, CLOSED or REJECTED (`RETAIN_RAW_MESSAGE_DAYS`). The masked ticket stays. | `retention --apply`, audited |
| `ai_trace`, `kb_trace` | 30 days (`RETAIN_TRACE_DAYS`) | `retention --apply` |
| KB result cache | Removed when the catalog version changes | `retention --apply` (also at `kb-build`) |
| Tickets, reply versions, approvals, outbox, audit | Kept as business records. The period is for the company to set. | Manual |
| Source copies (`exports/`, `company_files/`) and `pii.db` | Company records-retention schedule (not defined in the provided files) | Manual |
| Backups | Same rules as the source. Encrypt at rest and keep them in the restricted location. During Phase 7 they were kept in a session scratch folder, never in the repo. | Manual |

Run `python -m app.cli retention --user <admin>` to see what would be removed (dry run). Add `--apply` to remove it. Only admins may run it, and each run is audited.

## 3. Suspected leak: contain, investigate, escalate

1. **Contain.** Stop the outward path: `DRAFT_MODEL_ENABLED=0`, stop `tg-dispatch` (queued replies stay queued) and stop the web app if needed. Revoke sessions (`DELETE FROM staff_session`) and deactivate any implicated account (admin page). Rotate `link.key` so signed links stop working. Rotate `TELEGRAM_BOT_TOKEN` if it was exposed.
2. **Investigate.** Run `security-scan --samples`, which gives locations and row IDs, never values. Then check `ticket_audit` (`reveal_message`, `denied`, `sign_in_*`, `approve`, `send_*`), `kb_access_log`, `ai_trace` (which payload hash went where) and the `outbox` and reminder records.
3. **Escalate.** Tell the supervisor and the company's data-protection contact the same day. Notifying the regulator and the affected people is their decision. *Under the 2024 PDPA amendment, notification is expected without undue delay (the Commissioner's guideline uses 72 hours). Not verified here.*
4. **Fix and re-test.** Repair the mask or rule, add a regression test, and re-run the scan until it is clean. Phase 7 followed this loop for the three leaks it found (see below).

## 4. Controls verified in Phase 7

In summary:
- privacy leak scanner and seeded-data tests
- per-ticket role checks on admin, upload, retention and reveal paths
- prompt-injection regression tests for messages, evidence, model output and the assistant
- upload validation
- sign-in lockout
- security headers
- versioned prompts with a guarded model call (timeout, bounded retries, rate limit, masked trace, manual fallback)
- per-chat burst limit and triage batch limit
- concurrent approval and dispatch without duplicates
- restart recovery
