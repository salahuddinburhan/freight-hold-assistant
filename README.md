# Freight Hold Assistant

An AI-assisted tool for a Port Klang freight forwarder. It explains why a sea-freight container is held or charged demurrage and detention (D&D), with evidence, and drafts a cited Telegram reply that a staff member approves before it is sent.

- Author: Salahuddin Burhan
- Capstone 2, "Why is my container held?" Scenario company: Selat Bestari Logistics Sdn Bhd (fictional). Scenario date: 20 November 2026.

> All companies, people and numbers in this project are fictional. No project data, personal data or keys are in this repository. You need your own copy of the course data to run it.

## Problem

Customers ask on chat: *"Why is my container held?"* and *"Why was I charged D&D, and whose fault is it?"* Sales staff ask the same questions. Today an operations executive answers each one by hand. The legacy job system stores only a status code (`HLD`, `QRY`), never the reason. The reason is spread across carrier, customs and customer e-mails, an Excel tracker with mixed English and Malay remarks, text and scanned PDFs, the tariff sheet and procedure PDFs. One answer takes about 32 minutes (estimated), and e-mails are often filed under the wrong job number, so answers are slow and often wrong.

## What it does

**Built and working**
- Imports all exports (job, container and charge reports, SE16 tables, tariffs), cleans the messy formats and links records by job, B/L and container number, with a source file and line for every row.
- Reads e-mails, the Excel tracker, text PDFs and scans (local OCR, rotated pages, bundles), links them to jobs and flags document mismatches.
- Finds the most likely cause, a timeline with citations, conflicts and gaps, and says "not enough evidence" when that is true.
- Calculates D&D in code: days over free time, tiers, amounts, and the split by cause and payer.
- Searches current procedures and closed cases by meaning (English and Malay), with document, section and page citations and links that open the page. Superseded versions are never used.
- Telegram intake → ticket → cited draft or manual hand-over → staff approval → send. Only to the linked customer who owns the shipment.
- Staff web app with sign-in and server-side roles (operations, supervisor, admin), pending-count notifications, one reminder e-mail after 2 hours (configurable, survives restart), and a read-only staff chatbot.
- Privacy gateway, restricted store, leak scanner, audit log, prompt-injection defences, rate limits, retries and graceful degradation.
- Evaluation harness, cost and time-saved measurement.

**Designed only, or not verified**
- Live cloud model calls. The code path is built and tested with fakes, but it is **off by default**: no API key was used and no data has left the machine.
- A real BotFather bot run (the student's own account).
- Production hardening: HTTPS, a multi-process server, a database other than SQLite.
- The company process changes in the improvement plan below.

## Architecture

```mermaid
flowchart LR
  SRC["Exports, tracker, e-mails, PDFs and scans, procedures, closed cases"] --> ING["Import, link, local OCR"]
  ING -- raw personal data --> A[("Zone A: restricted store, keys")]
  ING --> GW{{"Privacy gateway (mask, re-check, refuse images)"}}
  GW -- masked only --> B[("Zone B: app.db")]
  B --> CODE["Diagnosis, D&D, mismatches (plain code)"]
  B --> RAG["Procedure and case retrieval (local embeddings)"]
  TG["Telegram / simulator"] --> TRI["Triage and cited draft + validator"]
  CODE --> TRI
  RAG --> TRI
  TRI -. "masked payload, optional, OFF by default" .-> LLM["Cloud model"]
  TRI --> STAFF["Staff app: review, approve, chatbot"]
  STAFF -- approved version --> OUT["Outbox"] --> TG
  STAFF -- ticket no. + link --> MAIL["Reminder e-mail"]
```

The full diagram, data flow, roles and the reasoning for AI versus plain code are in [docs/design.md](docs/design.md). Everything except the sources, Telegram, SMTP and the model is new in this project.

## How to run

1. **Prerequisites:** Python 3.12 or newer (developed on 3.14); Tesseract OCR (`brew install tesseract`, or `apt-get install tesseract-ocr`); Docker Desktop for the course's legacy system and Telegram/SMTP simulator.
2. **Install:**
   ```bash
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   ```
3. **Settings:** copy `.env.example` to `.env` and set your own values. Keep `.env` private (`chmod 600 .env`). The simulator accepts any bot token.
4. **Data (supplied separately, never committed):** put the course's `exports/` folder (job, container and charge lists, `SE16_*.txt`, `Ops_Tracker.xlsx`, `REF_*.csv`, `emails/`, `documents/`) and `company_files/` folder (`procedures/`, `closed_cases/`, `telegram_contacts.csv`, `sample_messages.csv`) in the project root, or point `EXPORTS_DIR` and `COMPANY_DIR` to them. Start the course simulator with `docker compose up` in the course folder (http://localhost:8082).
5. **Build the local data** (creates `data/`, which is git-ignored):
   ```bash
   .venv/bin/python -m app.cli import
   .venv/bin/python -m app.cli evidence
   .venv/bin/python -m app.cli kb-build
   ```
6. **Users** (no default passwords; each command asks for one):
   ```bash
   .venv/bin/python -m app.cli staff-add admin1 admin --email admin1@staff.test --password
   .venv/bin/python -m app.cli staff-add sup1 supervisor --by admin1 --email sup1@staff.test --password
   .venv/bin/python -m app.cli staff-add ops1 ops --by admin1 --email ops1@staff.test --supervisor sup1 --password
   ```
   The first account needs no `--by` (bootstrap). Later accounts must be created by an admin.
7. **Start:**
   ```bash
   .venv/bin/python -m app.cli web --port 8095
   ```
   Open http://127.0.0.1:8095. In separate terminals run `python -m app.cli tg-poll` (intake) and `python -m app.cli tg-dispatch` (sends approved replies). Each also has a `--once` option.
8. **Checks:** `.venv/bin/python -m pytest -q` (164 tests; the data-dependent ones are skipped until step 5 has run) and `.venv/bin/python -m app.cli security-scan`.

Useful staff commands: `diagnose <job|B/L|container>`, `dnd <job>`, `kb-ask "<question>"`, `tickets queue --user ops1`, `retention --user admin1` (dry run).

## Example

Fabricated shipment (not in the data): customer on Telegram, *"Why was IM269901 held? How much D&D do we pay?"*, 2 × 40' containers.

| Date | Citation | Event |
| --- | --- | --- |
| 03/03 | EV (customs e-mail) | Physical examination required |
| 07/03 | R:SE16_CUSREF (record) | Released |

Draft for approval: *"Our records show that shipment IM269901 was held for a customs physical examination from 03/03 until release on 07/03. [EV…, R:…] D&D: 3 free days, then 4 days at RM50 = RM200 per container, **RM400 total** for the shipment. [T:…] [SOP-IMP-03 v…, 'What to tell the customer', page link]"*. The cause, dates and amounts come from code; the validator checks every citation and amount; a person approves before it is sent.

## Roles

| | Operations executive | Supervisor | Admin |
| --- | --- | --- | --- |
| Pending count, queue, tickets | Own queue and unassigned | All, including overdue | No access |
| Edit, approve, reject, reply | Own queue | All | **Denied** |
| Reassign, approval history, audit | No | Yes | Non-ticket audit only |
| Users, Telegram links, procedure uploads, retention | No | No | Yes |
| Chatbot | Procedures + own tickets | Procedures + all tickets | Procedures only |

Checked on the server for every request: see [docs/security_load_harness.md](docs/security_load_harness.md).

## Procedures, cases and citations

`PROCEDURE_REGISTER.csv` decides which version is in force on the scenario date; superseded versions are filtered out (they ranked first for 3 of 4 trap questions without the filter). Each PDF is split into page × section passages, masked, then indexed with a local bilingual embedding (TF-IDF + LSA) and SQLite FTS5. Answers quote the current procedure's clauses with document, version, section and page, plus a signed link that opens the PDF at that page. Closed cases are shown separately as **history, not rules or evidence**, with incomplete or questionable cases flagged "do not follow as an example".

| Retrieval (own 23 questions) | Semantic | Keyword |
| --- | --- | --- |
| hit@1 / hit@5 | 20/23 / 23/23 | 18/23 / 22/23 |
| Malay-only hit@5 | 4/4 | 2/4 |

## Privacy and PDPA

Personal data (party contacts, IDs, raw messages, chat IDs, OCR word boxes, the name list and the pseudonym key) lives only in a restricted store. Everything the app works with is masked by the privacy gateway, which re-checks and refuses if anything personal remains. Scans and ID card images are read by local OCR and never leave the machine. Embeddings are computed locally. The optional cloud model would receive only masked, minimal text, and it is **off**. Telegram is an overseas service: replies carry only the linked customer's own shipment details. **Leak test:** seeded fabricated IDs, names, phones and e-mails were found in 0 tables, payloads, traces, replies or reminder e-mails; `security-scan` on 60,052 stored values found 0 leaks.
See the [Privacy Design Note, DPIA and breach plan](docs/privacy.md) and the [personal data inventory](docs/personal_data_inventory.md).

## Security, load and AI harness

Sign-in with lockout, server-side roles, CSRF, signed page links, upload checks, an audit log; durable intake with no lost or duplicate messages, burst and rate limits, timeouts, retries and manual fallback; versioned prompts, JSON schema, citation validation and masked traces. Details: [docs/security_load_harness.md](docs/security_load_harness.md). Prompts: [prompts/](prompts/). Masked run log: [logs/masked_run_log.md](logs/masked_run_log.md).

## Time saved

| Step | Before (minutes) | After (minutes) |
| --- | --- | --- |
| Read message, identify customer and job | 3 | 0.01 (measured) |
| Search e-mails, tracker, records | 8 | 0 |
| Compare B/L, invoice, packing list | 5 | 0 |
| Calculate D&D | 6 | 0 |
| Find current procedure and wording | 3 | 0 |
| Write the reply | 4 | 0 (draft) |
| Review and approve | 2 | 3.0–5.0 |
| Send | 1 | 0 |
| **Total** | **32** | **3.0–5.0** |

Time saved: about 27–29 minutes per drafted question (84–91%); 84.9% across 12 measured tickets, including manual ones. Assumptions: "before" is an estimate for an experienced staff member (no time study exists); "after" was measured on the prototype by an agent-operated review (n = 12), with a human reading time of 3 minutes plus 2 per edit added. See [docs/evaluation.md](docs/evaluation.md) §5.

## Cost estimate

Model: `claude-opus-5-5` (optional). Price from https://platform.claude.com/docs/en/about-claude/pricing, fetched 2026-12-08: $4.00 per million input tokens and $20.00 per million output tokens. Measured prompt sizes give about 1,800 input + 250 output tokens per staff question (**$0.012**) and 600 + 310 per reply draft; the model is used for 64% of customer messages, so **$0.0055 per message**. Embeddings and retrieval are local ($0). At an assumed 20 messages and 40 staff questions a day: **about $0.60 per day**. Tokens are estimated from characters, because no API key was used. See [docs/evaluation.md](docs/evaluation.md) §4.

## Evaluation

Final unseen set (16 jobs, 12 messages): cause 16/16, D&D equal to the carrier invoice 8/8, messages handled correctly 12/12, 0 privacy leaks, 0 unsupported claims, 0 fabricated citations. Errors found on the first set (missing SOP citations, haulier wording, depot e-mail weight, tie-breaks, D/O end dates, Malay intent) were fixed and re-tested. Full report: [docs/evaluation.md](docs/evaluation.md).

## Assumptions, risks and limits

- The D&D day count, (end − start) − free days, was taken from the posted charges, which it reproduces 96/97. Hold dates come from evidence; staff confirm them before billing.
- Retention periods are proposals. No company rule exists.
- Cause rules are patterns; a new phrasing gives "withheld" rather than a wrong cause. The test sets are small and have a single annotator.
- Name masking uses lists and patterns; an unknown name in free text can slip through. A clean scan is not proof.
- SQLite, a single-process server and no HTTPS: a demo setup.
- The legal readings are not verified legal advice.

**Do not trust the answer when:** the cause is shown as withheld or conflicting; evidence is under "unverified links"; the D&D is marked provisional or `needs_input` (export storage needs a loading date); the shipment is an export that looks still "on hold" (export resolution dates are not in the exports); a document mismatch rests on a low-confidence scan; or the customer disputes a charge (always manual).

## Improvement plan

**Prototype (what comes next)**

| Priority | Change | Why | Effort and cost | Owner | Risk |
| --- | --- | --- | --- | --- | --- |
| 1 | Live model test on masked data, after the DPO signs the transfer assessment; compare Opus with a cheaper model | Wording quality and the measured token cost are still unknown | 2–3 days; under $20 of API use | Developer + DPO | Transfer compliance; a model that rewrites facts (caught by the validator) |
| 2 | Human-timed review with 2+ staff on 20+ tickets | The time-saved figure is agent-operated | 1 day of staff time | Ops supervisor | Staff learning curve skews the first sessions |
| 3 | Fix the known errors: export resolution (needs a loading date), D/O end date for document mismatch, show computed D&D on manual tickets | These are the errors staff see most | 3–5 days | Developer | Regression; re-run the held-out sets |
| 4 | Better scan comparison and a local NER model for names | Scan mismatches were missed; unknown names can slip through | 1–2 weeks; local only | Developer | OCR quality on poor scans |
| 5 | Production hardening: HTTPS, PostgreSQL, process manager, backups, MFA | Needed before real use | 2–3 weeks; small server cost | IT | Migration errors |

**The company's way of working.** The tool can only find causes that someone wrote down. The bigger, cheaper gain is to record them properly:

| Priority | Change | Effort and cost | Who changes | Risk |
| --- | --- | --- | --- | --- |
| 1 | Add a **hold reason code**, start date and end date field to the job record or tracker (the same codes as the cause list), filled when status becomes `HLD`/`QRY` | Low: a tracker column and a dropdown; about a week to agree the codes | Ops executives, team lead | Staff skip it; make it required when the status changes |
| 2 | File every e-mail under the job number in the subject (the audit found many filed by B/L only or under the wrong job) | Low: a rule plus a mailbox template | Ops, customer service, carriers' contacts | Habit; the tool still searches by B/L and container |
| 3 | Stop writing customer names, phones and IC numbers into tracker remarks; use the party ID, with contacts kept only in the party master | Low; reduces personal data everywhere | All ops staff | Convenience pushback |
| 4 | Record the loading or departure date for exports, and the D/O issue date | Medium: needs a carrier feed or a manual field | Export desk | Data entry burden |
| 5 | Keep the procedure register current: one owner, effective dates, and the superseded flag | Low | Quality / compliance owner | Version drift |
| 6 | Agree a retention schedule and name a DPO and a breach contact | Low cost, management time | Management, DPO | Legal review time |

Order: first the hold reason code and e-mail filing (cheap, and they fix the root cause), then the live model test and the human timing study, then hardening.

## AI assistance

Claude Code (Anthropic) was used to plan, write and test the code and documents, phase by phase, following written project instructions and phase plans that are kept outside this repository. It worked inside the project folder. The instructions tell it to use only small masked samples and to keep raw data, scans, personal data and secrets out of model requests. That is an instruction, not a technical control, so it remains a residual risk. The prototype's own model calls are off by default. Design decisions and test results are summarised in [docs/](docs/). The student is responsible for reviewing the work and must be able to explain them in the live demo.

## License

MIT. See [LICENSE](LICENSE).
