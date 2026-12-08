# Privacy Design Note, DPIA and breach response

This is a teaching exercise, not legal advice. The company's data protection officer (DPO) must confirm the legal readings before the system goes live. All data in this project is fictional but is handled as real personal data. No real values appear in this note.

Related documents: field-level inventory in [personal_data_inventory.md](personal_data_inventory.md); zones, retention mechanics and incident commands in [security_privacy.md](security_privacy.md).

## 1. Legal sources (checked 8 December 2026)

| Source | What we rely on it for | Status when checked |
| --- | --- | --- |
| Personal Data Protection Act 2010 (Act 709) | The seven principles: General, Notice and Choice, Disclosure, Security, Retention, Data Integrity, Access | In force |
| Personal Data Protection (Amendment) Act 2024 (Act A1727) | Breach notification (new s.12B), DPO appointment, data portability, processors' security duty, the cross-border rule in s.129 (whitelist removed, subsection (4) deleted) | Gazetted; in force in stages on 1 January, 1 April and 1 June 2025 (s.129 change: 1 April 2025) |
| PDP Commissioner, Guideline on Data Breach Notification (issued 25 February 2025) | Notify the Commissioner as soon as practicable and within 72 hours; notify affected people without unnecessary delay where the breach is likely to cause significant harm (secondary summaries say within 7 days of notifying the Commissioner) | In force from 1 June 2025. The 7-day figure was read in a law-firm summary only. |
| PDP Commissioner, Guideline on Data Protection Officer (25 February 2025) | When a DPO is required, and their duties | In force from 1 June 2025 |
| PDP Commissioner, Personal Data Protection Guidelines No. 3/2025: Cross Border Personal Data Transfer (29 April 2025) | Transfer conditions under s.129, the transfer impact assessment (TIA), informing data subjects, suspending a transfer if the receiver breaches its terms | Published on pdp.gov.my |

Links: [CBPDT guideline (PDF)](https://www.pdp.gov.my/wp-content/uploads/2025/08/GP_CBPDT_EN-1.pdf), [CBPDT page](https://www.pdp.gov.my/ppdpv1/en/akta/personal-data-protection-guidelines-on-cross-border-transfer-of-personal-data-cbpdt/), [Act A1727 text](https://christopherleeong.com/wp-content/uploads/2024/12/PDPA-Amendment-Act-A1727.pdf), [summary of the 2025 guidelines (Mayer Brown)](https://www.mayerbrown.com/en/insights/publications/2025/07/from-legislative-reform-to-practical-guidance-key-amendments-to-malaysias-pdpa-and-the-launch-of-cross-border-transfer-guidelines), [breach notification summary (DLA Piper)](https://privacymatters.dlapiper.com/2025/03/malaysia-guidelines-issued-on-data-breach-notification-and-data-protection-officer-appointment/).

The breach and DPO guideline texts were read through law-firm summaries, not the pdp.gov.my PDFs. Re-check them, and look for newer Commissioner circulars, before relying on them.

## 2. Personal data map

| Where | Personal data | Handling |
| --- | --- | --- |
| `SE16_PTYMST.txt` party master | NRIC of sole proprietors, contact name, phone, e-mail, address; trading names that contain a person's name | Contacts and IDs go only to `pii.db`. Trading names stay in `app.db`, flagged `name_personal`, and are masked on every display and outbound path. |
| `LEGACY_JOB_LIST.txt` | Truncated customer name (can be a person) | As above |
| `Ops_Tracker.xlsx` | Staff names (PIC), customer contact names and phones, names and IC numbers inside remarks | Names go to the restricted name list. Remark text is masked before storage. |
| `emails/*.eml` | Sender and recipient names and addresses, signatures, phones, IC numbers in bodies | Only the sender *domain* is kept in `app.db`. Bodies are masked. Raw text goes to `pii.db`. |
| Text PDFs | Contact and signatory names, phones, bank accounts, driver name, IC and vehicle on D/Os, importer ID | Masked page text. Unmasked field values (for comparison) go to `pii.db`. |
| **Scanned PDFs (inside images)** | ID card copies, signatures, handwriting ("pls call <name> <phone>"), stamps | OCR runs locally. Images exist only in a 0700 temp folder and are deleted after each page. Only masked OCR text is stored. `PrivacyGateway.image()` always refuses. |
| `company_files/closed_cases/` | Customer and handler names in the header, names, phones and e-mails in the body | Header names go to the name list and are never indexed. Bodies are masked before indexing. |
| `company_files/telegram_contacts.csv` | Chat IDs, contact names, phones | `pii.db` only |
| Procedures | None found (generic roles only) | Indexed after masking anyway |
| Telegram messages (new) | Chat ID, profile name, whatever the customer types (names, IC, phone) | Raw update in `pii.db`. The ticket holds masked text and an HMAC chat reference. The profile name joins the name list. |
| Staff accounts (new) | Staff e-mail addresses | `app.db`; used only for reminders |

## 3. Privacy gateway (`app/privacy.py`)

| Input | What happens |
| --- | --- |
| Structured fields | Personal columns are routed to `pii.db` at import. They never enter `app.db`. |
| Free text (e-mails, remarks, cases, customer messages) | E-mail addresses, phones (also when partly written), MyKad/NRIC, passport and labelled IDs, bank accounts and vehicle plates are replaced by `[EMAIL]`, `[PHONE]`, `[ID]` and similar tokens. Names become keyed pseudonyms `[PERSON:xxxxxx]`, found from the restricted name list and from patterns: bin/binti, a/l, a/p, s/o, d/o; Attn, Dear, Hi, "pls call"; self-introductions ("I am", "nama saya"); and sign-off lines. |
| OCR output | The same masking as free text, after local OCR |
| Images | Refused. They are never stored outside the temp folder and never sent anywhere. |
| Customer messages | Masked before they are stored. The raw text is used in memory only, to classify the message and find references. |

`for_index()` and `for_model()` mask the text, **re-check** it, and raise `PrivacyViolation` if anything personal is still detected (fail closed). Text that cannot be masked reliably is stored as `[WITHHELD]`.

**What the AI must never see:** images; identity numbers; phones; e-mail addresses; real names; chat IDs; the party master; addresses; bank accounts. **How we prove it:** seeded-data tests (`tests/test_phase2.py`, plus local tests that use the course data and are not published) plant fabricated values and search every table, the model payload, traces, replies and reminder e-mails for them. `security-scan` checks every text value in `app.db` and the reports.

**Data minimisation.** The model payload contains the job number, direction, carrier, status, timeline lines with citation IDs, cause candidates and short masked excerpts (≤300 characters) of the cause evidence only. It contains no customer name and no D&D amounts for the summary. The reply-wording payload contains only the validated draft paragraphs and the masked customer text, wrapped as data.

## 4. Search index and chatbot

Passages are masked through `for_index()` before they are embedded or written to the FTS index. Embeddings are computed **locally** (TF-IDF + LSA), so no text goes to an embedding service. Closed-case headers are never indexed, and other customers' job numbers are replaced by `[OTHER JOB]` in historical excerpts. `kb-build` runs a privacy audit over passages, FTS rows, titles, traces and the cache: 2,701 texts, **0 findings** (Phase 4). Queries are masked before they are searched, cached or traced. Chatbot ticket answers return only ticket ID, status, reviewer and waiting time.

## 5. Cross-border transfer and Telegram

| Path | What leaves | Why it is allowed | Safeguards | Remaining risk |
| --- | --- | --- | --- | --- |
| **Telegram** (overseas service) | The customer's own message (they chose Telegram). Approved replies, which contain only that customer's own shipment status, cause, dates, amounts and procedure guidance. | The customer starts the conversation and asks for the information. The reply is needed to perform the service they requested. | Admin-verified chat link; ownership re-checked at send time; no personal data in replies (validator `find_pii`); unlinked chats get a neutral answer with no hint that a job exists; replies are approved by a person. The privacy notice must tell customers that Telegram is an overseas service. | Telegram stores both messages abroad. Customers may type their own ID or phone; we mask it but cannot stop it reaching Telegram. |
| **Cloud model** (optional, **off** by default) | Masked, re-checked text only: pseudonymised names, no IDs, no contacts, no images | If enabled, s.129 as amended: the receiving country or provider must offer substantially similar protection, or another s.129(3) condition must apply. The company records a TIA (below). | `for_model()` fail-closed gate; minimal payload; no training on customer data in the provider terms; a durable rate limit; traces store a hash, never the text. | A name the detector does not know ("please ask Kamal") could pass in masked text. This is reduced by the name list and patterns, not removed. |
| SMTP reminders | Ticket number, waiting time, sign-in link | No personal data | Tested: 0 job numbers, party IDs, chat IDs or personal data in all reminders | None known |

**Transfer impact assessment (short form, for the cloud model if it is ever enabled).**
1. *Data*: masked shipment facts and masked customer text. No special categories, IDs or images.
2. *Recipient and country*: the model provider and its processing region, to be confirmed from its data-processing terms.
3. *Legal basis*: s.129 as amended (substantially similar law or an equivalent level of protection), supported by contract terms: no training on inputs, limited retention, and the security measures in the terms.
4. *Risk*: low, because the data is pseudonymised and the key stays in Malaysia. The residual risk is an unknown name in free text.
5. *Measures*: the gateway, minimisation, an off switch (`DRAFT_MODEL_ENABLED=0`), and suspending the transfer if the provider breaches its terms (CBPDT guideline).
6. *Review*: yearly, or when the provider or model changes. **Status: not done.** No provider is configured; the DPO must complete it before enabling.

The safest design is the default: **no personal data leaves except through Telegram, at the customer's own request.**

## 6. Re-identification

The pseudonym key (`mask.key`), name list, chat IDs and raw messages exist only in `data/restricted/` (folder 0700, files 0600). The app has no endpoint that turns a `[PERSON:…]` token back into a name. The only re-identifying read is "reveal original message" on a ticket. It needs the `reveal` permission and the ticket in the caller's queue, and every use writes a `reveal_message` audit row. The model never sees the key or the original.

## 7. Retention and deletion

| Data | Proposed period | Mechanism |
| --- | --- | --- |
| Staff sessions | 8 hours | `retention --apply` |
| Raw Telegram messages | 90 days after the ticket is SENT, CLOSED or REJECTED (`RETAIN_RAW_MESSAGE_DAYS`); the masked ticket stays | `retention --apply`, admin only, audited |
| `ai_trace`, `kb_trace` | 30 days (`RETAIN_TRACE_DAYS`) | `retention --apply` |
| KB result cache | Until the catalog version changes | `kb-build` |
| Tickets, approvals, audit | Business records; the company sets the period | Manual |
| Exports, company files, `pii.db`, backups | The company's records schedule; backups encrypted and kept in the restricted location | Manual |

No retention rule was found in the company procedures, so these periods are proposals for the DPO.

## 8. Access control and human review

Staff sign in (PBKDF2 password hashes, HttpOnly SameSite=Strict session cookie, CSRF token on every POST, lockout after 5 failures in 15 minutes). The role is re-read on every request. The role matrix is below. Every AI-assisted draft is reviewed and approved by a person; the approval is bound to the exact text (SHA-256) that is sent.

| Action | ops | supervisor | admin |
| --- | --- | --- | --- |
| Pending count and queue | own queue: assigned to them or unassigned | all tickets | no access (403) |
| View a ticket, cited PDF links, reveal original message | own queue only | all tickets | no access |
| Edit, template or manual reply, approve, reject, close, reconcile send | own queue only | all tickets | **denied** |
| Reassign | no | yes | no |
| Overdue view (reviewer and pending duration) | no | yes | no |
| Ticket approval history | on the ticket screen (JSON) | yes, as a table on the ticket screen | no |
| Audit log | no | all records | only account, link and procedure records |
| Manage users and roles, set passwords, deactivate | no | no | yes |
| Telegram customer links | no | no | yes |
| Procedure upload | no | no | yes |
| KB search and assistant (procedures) | yes | yes | yes (procedures only, no ticket answers) |
| Assistant ticket questions | own queue only | all tickets | refused |

## 9. Breach response (short plan)

1. **Contain (first hour).** Set `DRAFT_MODEL_ENABLED=0`; stop `tg-dispatch` (queued replies stay queued); stop the web app if needed; revoke sessions; deactivate implicated accounts; rotate `link.key`, the bot token and any API key that was exposed.
2. **Assess.** Run `python -m app.cli security-scan --samples` (it reports locations and row IDs, never values). Check `ticket_audit` (reveal, denied, sign-in, approve, send), `kb_access_log`, `ai_trace` payload hashes and the outbox. Decide what data, how many people, and whether significant harm is likely.
3. **Notify.** Tell the supervisor and the DPO the same day. The DPO notifies the Commissioner as soon as practicable and **within 72 hours**, and the affected people without unnecessary delay if significant harm is likely (Breach Notification Guideline 2025).
4. **Fix and learn.** Repair the rule, add a regression test, re-scan until clean, and record the incident. Phase 7 followed this loop for the leaks it found.
5. **If the leak is in the public repository:** make the repository private, delete it, publish a clean one without the history, and report it under step 3.

## 10. DPIA (short)

| Item | Assessment |
| --- | --- |
| Purpose | Answer customers' hold and D&D questions faster and more accurately, with a person approving every reply |
| Necessity and proportionality | Shipment facts are needed. Personal data is not needed to find a cause, so it is masked before analysis. |
| Data subjects | Customers' contact persons, sole proprietors, drivers, carrier and agency staff, our staff |
| Main risks | (1) A reply goes to the wrong customer. (2) Personal data reaches a cloud model or the index. (3) A prompt injection changes behaviour. (4) Raw data leaks through the repository or logs. (5) A wrong or invented cause reaches a customer. (6) Excessive retention. |
| Controls | (1) Admin-verified links; ownership checked at triage and again at send; neutral answers for unlinked chats. (2) Gateway with fail-closed re-check, model off by default, local embeddings. (3) Customer text treated as data; unsafe requests go to manual; validator; chatbot has no write path. (4) `.gitignore`, secret and leak scans, masked logs only. (5) Deterministic causes and amounts, citation validation, human approval. (6) Retention job. |
| Residual risk | **Medium-low.** Unknown names in free text and OCR errors can escape masking. Telegram is an overseas service. Accepted with monitoring (periodic `security-scan`), and the DPO is to re-assess before the cloud model is enabled. |
| Evidence | Phase 7: `security-scan` over 59,451 values, 0 leaks. Phase 8: 0 leaks in every evaluation run. Re-run for Phase 9: 60,052 values, 0 leaks, 0 permission problems, 0 secrets. |
| Sign-off | DPO and management: **pending** (outside the student's control) |

## 11. Leak test result

| Check | Result |
| --- | --- |
| Seeded name, IC, passport, phone and e-mail through intake, triage, model payload, tables, traces, reply and reminder (Phase 7 tests) | 0 found |
| Live simulator exercise, 40 messages including seeded personal data (Phase 7) | 0 seeded strings in sent replies or the mailbox |
| Evaluation runs 1–4, final_v2 (Phase 8) | 0 leaks in tables, payloads and replies |
| `security-scan` on live data, 8 December 2026 (Phase 9) | 60,052 values, **0 leaks**. By design: 11 + 3 sole-proprietor trading names (`job`, `party`), 5 staff e-mail addresses, 128 reminder recipient values. |

A clean scan only shows that the detectors found nothing. It does not prove that no unknown name remains.
