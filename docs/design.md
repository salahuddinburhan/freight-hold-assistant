# Design document: Freight Hold Assistant

Scenario: Selat Bestari Logistics Sdn Bhd (fictional), sea freight imports and exports at Port Klang. Scenario date 20 November 2026. All companies, people and numbers in this project are fictional, and the examples below are fabricated.

## 1. Problem

Customers and sales staff ask two questions over and over:

- *Why is my container held, delayed or not shipped?*
- *Why was I charged demurrage and detention (D&D), and whose fault is it?*

Today an operations executive answers each one by hand. They open the legacy job screen (which holds only a status code such as `HLD`, never the reason), the e-mail archive, the Excel tracker, scanned PDFs, the tariff sheet and the procedure PDFs, then write a reply from memory. The Phase 8 baseline estimate is about **32 minutes** for each hold or D&D question. The ground-truth audit in Phase 8 showed that the right e-mail is often filed under a different job number, so answers are slow and often wrong.

## 2. Users and roles

| Who | Asks or answers | Role in the system |
| --- | --- | --- |
| Customer (importer or exporter) | Asks on Telegram | No account. Their chat must be **linked** to their party by an admin before they get any shipment detail. |
| Operations executive (`ops`) | Answers | Sees their own review queue and unassigned tickets. Opens evidence and citations, then edits, approves, rejects or replies. Can reveal the original message of a ticket in their queue (audited). |
| Supervisor (`supervisor`) | Oversees | Sees all tickets and the overdue view. Approves, reassigns, and reads the approval history and audit log. |
| Admin (`admin`) | Runs the system | Manages users and roles, links Telegram chats to customers, uploads procedures and runs retention. **Cannot approve or see the ticket queue.** |

Every rule is enforced in the service functions (`app/tickets/common.py: require`, `require_ticket`, `review_scope`). The web pages, JSON API, CLI and chatbot all call the same functions, so a direct request cannot do what a screen hides. A ticket outside the caller's queue returns the same 404 as a missing ticket.

## 3. End-to-end flow

1. **Intake.** `tg-poll` reads Telegram updates (simulator or a real BotFather bot, set by `TELEGRAM_API_BASE`). It stores each raw update in the restricted store and moves the checkpoint in the same transaction. It then creates one ticket per update (`inbound_key UNIQUE`), holding masked text and an HMAC chat reference.
2. **Triage** (plain code), in this order: is the chat linked? Is the message unsafe (instructions to the system, a request for personal data, a dispute or legal threat)? What is asked (hold reason, next steps, status, D&D)? Which shipment, *within this customer's jobs only*?
3. **Evidence** (plain code): Phase 3 diagnosis (timeline, likely cause, conflicts, gaps) and the D&D calculation. Phase 4 retrieval adds the current procedure passages and labelled historical cases.
4. **Draft**: built from fixed phrases per cause, with citation IDs on every factual paragraph. `validate_draft` checks citations, procedure versions, identifiers, amounts, promise wording and personal data. If the optional model wording is on, its output must pass the same validator. Any failure means **Manual reply needed**, with a reason and no draft.
5. **Human review**: a reviewer approves the exact version (stored with its SHA-256), edits it (which makes a new version and cancels any earlier approval), or rejects it. Nothing is sent without an approval row.
6. **Dispatch**: an outbox worker re-checks the version hash, the chat link and the job ownership, then sends. An uncertain send is never retried blindly; it waits for staff to reconcile it.
7. **Notifications**: the pending count is shown after sign-in and refreshes. One reminder e-mail per ticket and review episode goes to the reviewer and their supervisor after `REVIEW_REMINDER_MINUTES` (default 120). It survives a restart.
8. **Staff chatbot**: a read-only assistant. It answers procedure and case questions with page links, and ticket questions within the user's role.

Ticket statuses: `NEW → PENDING_REVIEW | MANUAL_REPLY_NEEDED → APPROVED → SENT`, plus `REJECTED` and `CLOSED`.

## 4. Architecture and data-flow diagram

```mermaid
flowchart LR
  subgraph SRC["Permitted sources (never published, never sent to a model)"]
    EXP["exports/: job, container, charge lists, SE16 tables, REF tariffs"]
    TRK["Ops_Tracker.xlsx"]
    EML["emails/*.eml"]
    PDF["documents/*.pdf (text, scans, bundles, ID copies)"]
    CF["company_files/: procedures, closed cases, telegram_contacts"]
  end

  subgraph LOCAL["Our machine: new components"]
    ING["Import and evidence: parse, normalise, link, local OCR (Tesseract)"]
    GW{{"Privacy gateway: mask, re-check, refuse images"}}
    subgraph ZA["Zone A: data/restricted (0700/0600)"]
      PII[("pii.db: contacts, IDs, raw text, OCR boxes, chat ids, raw messages, name list")]
      KEYS["mask.key, link.key"]
    end
    subgraph ZB["Zone B: data/app.db (masked only)"]
      APPDB[("jobs, masked evidence, FTS, KB passages and vectors, tickets, audit, ai_trace")]
    end
    DIAG["Diagnosis and D&D (plain code)"]
    KB["Procedure and case retrieval (local embeddings, version filter)"]
    TRI["Triage, draft and validator"]
    WEB["Staff web app: sign-in, roles, queue, chatbot, admin"]
    OUT["Outbox and reminder workers"]
  end

  subgraph EXT["Outside the machine (Zone C)"]
    TG["Telegram (overseas) or the local simulator"]
    LLM["Cloud model: optional, OFF by default"]
    SMTP["SMTP relay (test mailbox)"]
  end

  EXP & TRK & EML & PDF & CF --> ING
  ING -- "raw values" --> PII
  ING --> GW -- "masked text" --> APPDB
  APPDB --> DIAG & KB
  TG -- "customer message" --> TRI
  TRI -- "raw update" --> PII
  DIAG & KB --> TRI
  TRI -- "masked payload via for_model()" --> LLM
  LLM -- "JSON, validated" --> TRI
  TRI --> APPDB
  APPDB <--> WEB
  WEB -- "approve exact version" --> OUT
  OUT -- "approved reply, own shipment only" --> TG
  OUT -- "ticket no. and link only" --> SMTP
```

The privacy boundary is the gateway. Everything right of it in `app.db` is masked. Only masked, re-checked text can reach the optional model. Images never leave the machine. If the diagram does not render, read it as: sources → import (raw values to zone A, masked text to zone B) → plain-code diagnosis, D&D and retrieval → draft → human approval → Telegram.

**New** (built in this project): everything inside "Our machine". **Existing**: the legacy job system (display only, never read directly), the exports, the company files, Telegram and the SMTP relay.

## 5. Why plain code, AI or a person

| Task | Done by | Why |
| --- | --- | --- |
| Parse exports, normalise numbers, link job, B/L and container | Code | Must be exact and repeatable. Every row keeps its source file and line. |
| Read scans | Local OCR (Tesseract) | Scans contain ID cards and signatures, so they must not leave the machine. |
| Cause of hold, timeline, conflicts | Code (rules with source weights) | Must cite real evidence and say "not enough evidence" rather than guess. A model may only re-word the result, and it cannot change the cause. |
| D&D days, tiers, amounts, attribution | Code (`Decimal`) | POL-01 says D&D is "never estimated by hand or by an assistant". Code reproduced 96 of 97 posted charge lines. |
| Document mismatches | Code | Requires unit and format normalisation, and tolerances from SOP-IMP-07. |
| Find procedures and similar cases | Local semantic retrieval | Meaning-based search across English and Malay. The version filter guarantees that a superseded procedure is never used. |
| Draft wording | Fixed phrases by default; optional cloud model, validated | Gives a friendlier tone and Malay replies, but every fact, citation and amount is checked before staff see it. |
| Approve, edit, reject, send | **Person** | The company is accountable for what the customer is told. Nothing is sent without approval. |
| Link a Telegram chat to a customer | **Admin** | An identity decision; a wrong link would disclose another customer's shipment. |
| Disputes, waivers, refunds, legal threats | **Person** (manual reply) | POL-02 §5.1: these are not for an assistant. |

## 6. Data linking and assumptions

- Job numbers are normalised to `IM`/`EX` + 6 digits. Container numbers are normalised (`CSQU 305438 3` → `CSQU3054383`) and their ISO 6346 check digit is verified. B/L numbers are upper-cased with spaces removed.
- A container used on several jobs is assigned to the job whose movement window covers the evidence date. If two windows overlap, nothing is chosen and the case goes to staff review.
- Evidence is linked by job, then by a B/L, customs form or permit number that matches exactly one job, then by container. Conflicting references go to the review queue and are never used as evidence.
- An e-mail that names another job's container or vessel is excluded as a conflict.
- D&D day count: (end − start) − free days, with the start day counted and the return day not counted. This was derived from the posted charges and reproduces them. A container still out is counted to the as-of date and labelled provisional.
- "Today" is 20 November 2026 (`SCENARIO_DATE`).
- Retention periods (90 days for raw messages, 30 days for traces) are proposals, because no company rule exists.

## 7. What is built and what is only designed

| Built and tested | Designed only, or not verified |
| --- | --- |
| Import and normalisation of all exports, with source tracing | Live cloud model call (no API key; the code path is tested with fakes only) |
| E-mail, tracker and PDF evidence, local OCR with rotation and bundle splitting | A real BotFather bot run (needs the student's own account) |
| Privacy gateway, restricted store, leak scanner | HTTPS, a multi-process server and a production database |
| Diagnosis, D&D, document comparison | Scan-based field comparison (one known miss) |
| Masked procedure and case index, signed page links | Self-service password reset and MFA |
| Telegram intake, triage, drafts, approval, dispatch | Threading follow-up messages into an open ticket |
| Staff web app, roles, reminders, chatbot | The company process changes in the README improvement plan |
| AI guard (rate limit, timeout, retries, versioned prompts, traces) | |
| Evaluation harness, cost and time-saved measurement | |

## 8. Code map

| Area | Files |
| --- | --- |
| Settings and storage | `app/config.py`, `app/db.py` |
| Import (Phase 1) | `app/ingest/importer.py`, `normalise.py`, `app/linking.py`, `app/search.py` |
| Evidence (Phase 2) | `app/ingest/tracker.py`, `emails.py`, `documents.py`, `ocr.py`, `evidence.py`, `app/compare.py`, `app/privacy.py`, `app/ai_context.py` |
| Diagnosis and D&D (Phase 3) | `app/diagnosis.py`, `app/dnd.py`, `app/summary.py` |
| Retrieval (Phase 4) | `app/kb/catalog.py`, `passages.py`, `embed.py`, `index.py`, `retrieve.py`, `access.py` |
| Tickets (Phase 5) | `app/telegram.py`, `app/tickets/intake.py`, `triage.py`, `review.py`, `dispatch.py`, `common.py` |
| Staff app (Phase 6) | `app/auth.py`, `app/web.py`, `app/chatbot.py`, `app/tickets/reminders.py` |
| Security and AI guard (Phase 7) | `app/security.py`, `app/aiguard.py` |
| Evaluation (Phase 8) | `tests/eval_phase8.py`, `tests/time_phase8.py`, `tests/heldout_phase4.py` |
