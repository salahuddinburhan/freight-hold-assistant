# Personal data inventory (Phases 1–2)

Scope: the structured exports and company files that Phase 1 imports. Emails, the Excel
tracker, PDFs and scans are inventoried in Phase 2, when they are first read.
No values are reproduced here: field names and handling only.

| Source | Field(s) | Personal data | Where it is stored after import | Access |
| --- | --- | --- | --- | --- |
| `exports/SE16_PTYMST.txt` (party master) | `NRIC` | **Identity number** (sole proprietors) | `data/restricted/pii.db` → `party_contact.nric` | Restricted store only |
| | `CONTACT` | Contact person's name | `party_contact.contact_name` | Restricted |
| | `PHONE`, `EMAIL` | Direct contact details | `party_contact.phone`, `.email` | Restricted |
| | `ADDR` | Address (home address for sole proprietors) | `party_contact.address` | Restricted |
| | `REGNO` | Company registration no. (not personal for companies) | `party_contact.reg_no` | Restricted (kept with the contact data) |
| | `NAME` | Company name; **a person's name** for sole proprietors (e.g. "<person> Enterprise") | `data/app.db` → `party.name`, flag `party.name_personal` | App DB; masked in CLI output unless `--reveal` |
| `exports/LEGACY_JOB_LIST.txt` | Customer name (truncated) | Same as party `NAME` | `job.customer_name` | Masked in output when the linked party is personal or unresolved |
| `company_files/telegram_contacts.csv` | `chat_id`, `contact_name`, `phone` | Telegram identifier, person's name, phone | `data/restricted/pii.db` → `telegram_link` | Restricted |
| `exports/LEGACY_CONTAINER_LIST.csv`, `LEGACY_CHARGES.csv`, `SE16_CUSREF.txt`, `SE16_PRMMST.txt`, `REF_*.csv` | none found | No direct identifiers (job, container, form, permit and invoice numbers, amounts) | `data/app.db` | App DB |

### Phase 2 sources

| Source | Personal data found | Stored in `app.db` (evidence, search index) | Restricted store (`data/restricted/`) |
| --- | --- | --- | --- |
| `exports/Ops_Tracker.xlsx` | `PIC`/`HANDLER`/`Staff` (staff names), `Cust contact` (name + phone), names/IC numbers inside remarks | Masked row text with sheet + row reference; remark tags | `tracker_person` (PIC, contact), `raw_text`, `known_person` |
| `exports/emails/*.eml` | Sender/recipient names and addresses, signatures, phone numbers, IC numbers in bodies | Masked subject/body; sender **domain** only | `raw_text`, `known_person` (display names) |
| `exports/documents/*.pdf` (native) | Contact names, phones, bank accounts, signatory names, driver name/IC/vehicle (D/O), importer ID | Masked text per document page range; field values (masked) | `raw_text`, `field_raw` (unmasked consignee for comparison) |
| `exports/documents/scan_*.pdf` | As above, plus handwritten notes (e.g. "pls call <name> <phone>"), signatures, stamps | Masked OCR text only; never images | `ocr_page` (OCR word boxes), `raw_text` |

## Privacy gateway (`app/privacy.py`)

- Masks e-mail addresses, phone numbers (also partly written ones), MyKad/NRIC, passport and labelled ID
  numbers, bank accounts, vehicle plates and people's names. Names come from the restricted name list
  (party contacts, Telegram contacts, e-mail display names, tracker PIC/contact columns, sole-proprietor
  party names) and from patterns (bin/binti, a/l, a/p, s/o, d/o; Attn:, Contact, Signed, Driver, Dear, Hi,
  pls call; e-mail sign-off lines). Names become keyed pseudonyms `[PERSON:xxxxxx]` (key in
  `data/restricted/mask.key`), stable across documents.
- `for_index()` and `for_model()` mask, then re-check and **refuse** if anything personal is still detected.
  Evidence whose text cannot be masked reliably is stored as `[WITHHELD]` and raised for review.
- `image()` always refuses: scans, ID copies, signatures and handwriting are only processed locally
  (Tesseract on this machine; page images in a 0700 temp folder, deleted after each page).
- The `app` logger has a masking filter; review-item details pass through the gateway.
- Known limits: single first names on the name list are masked wherever they appear as capitalised words
  (e.g. a staff first name that is also a product word); OCR-garbled names that match no list entry or pattern
  can pass unmasked. Sole-proprietor business names stay in Phase 1's `job`/`party` tables (flagged personal,
  masked on display) but are masked in all Phase 2 evidence, the index and model inputs.

## Controls in place

- **Separation.** Contact fields and the Telegram mapping are written only to
  `data/restricted/pii.db`. Its folder is created with mode 0700 and the file with 0600. `app.db` holds no NRIC,
  phone, email, address or contact names.
- **Personal names flagged.** `party.name_personal` is set when an NRIC is on file or the name has no
  company marker (Sdn Bhd, Bhd, Ltd, GmbH, …). Unresolved customers are treated as personal.
- **Masked output.** `search` masks personal customer names by default. `trace` masks lines from the
  party master and Telegram mapping (letters → x, digits → 9).
- **Masked review report.** Malformed rows are recorded by their *shape* (x/9), never by content.
- **Git.** `data/`, `.env`, `exports/`, `company_files/`, `.venv/` and the legacy image are ignored.
  The tests use synthetic, made-up fixtures written at test time.
- **No model calls in Phases 1–2.** Nothing is sent to any AI model. `app/ai_context.py` builds the only
  sanctioned model input, through `PrivacyGateway.for_model()`.

## Open items for later phases

- Closed cases may contain personal data. They must be masked before indexing (Phase 4).
- Staff re-identification and the audit log for `--reveal` (Phase 6/7 roles). *Done:* per-ticket `reveal` permission, audited `reveal_message`; data flow, retention and incident steps are in `docs/security_privacy.md` (Phase 7).
- Phase 7 adds Telegram sender profile names to `known_person` (restricted) and fixes closed-case company names ('… Sdn Bhd') being treated as people.
