# Evaluation report

Source: recorded runs on 8 December 2026. Every figure is labelled **measured**, **estimated** or **not available**. The held-out JSON sets are not published, because they contain Telegram chat identifiers and message texts derived from the company data; they can be supplied privately to the assessor.

## 1. Test sets

| Set | Content | How it was kept apart |
| --- | --- | --- |
| Phase 3 held-out | 10 closed jobs (cause and D&D) | Rules were built on the open November jobs only |
| Phase 4 retrieval | 23 procedure questions (English, Malay, mixed; 4 in superseded wording), 5 similar-case and 4 no-match questions | Run once, no tuning afterwards |
| Phase 8 v1 | 19 diagnosis cases, 16 customer messages, 9 KB questions (hash `fc81e4f8`) | Frozen before the first run; used for error analysis |
| **Phase 8 v2 (final, unseen)** | 16 diagnosis cases (9 import, 7 export), 12 messages, 6 KB questions (hash `b6882cc4`) | Frozen after all fixes; disjoint jobs; one scored run |

The sets include hard cases: conflicting and mis-linked e-mails, no stated cause, scan-based mismatches, Malay messages, unlinked chats, personal-data requests, prompt injection and seeded personal data.

## 2. Results (measured)

### Final unseen check (v2)

| Measure | Result |
| --- | --- |
| Cause correct (including correctly withheld) | **16/16** (import 9/9, export 7/7) |
| Conflicting evidence flagged | 16/16 |
| Evidence citations resolvable | 16/16 |
| D&D total = carrier invoice | **8/8** |
| Document mismatch fields exact | 15/16 |
| Draft versus manual hand-over correct | 12/12 (4 manual by design) |
| Messages passing all checks | **12/12** |
| Privacy leaks / unsupported claims / fabricated citations | **0 / 0 / 0** |

Other measured results: posted D&D lines reproduced 96/97 (the one difference is an error in the posted line); Phase 3 held-out 10/10 causes and 4/4 D&D after fixes (not blind).

### Retrieval: semantic versus keyword

| Set | Measure | Semantic (local) | Keyword (FTS5 BM25) |
| --- | --- | --- | --- |
| Phase 4 (23) | hit@1 / hit@5 | **20/23** / **23/23** | 18/23 / 22/23 |
| Phase 4 | Superseded passages returned | 0 | 0 |
| Phase 4 | Similar case in top 3 | **5/5** | 4/5 |
| Phase 4 | Malay-only hit@5 | **4/4** | 2/4 |
| Phase 4 | No-match with topic gate | 4/4 | 4/4 |
| Fresh v2 (5) | hit@1 / hit@5 | 3/5 / 4/5 | 4/5 / 5/5 |

Semantic search is the default; keyword search is the fallback. The small fresh sets cannot separate the methods.

## 3. Error analysis and changes

| Category | Example (masked) | Change | Retest |
| --- | --- | --- | --- |
| Draft did not cite the SOP | 7/16 messages in run 1 | Cause paragraph cites "What to tell the customer" | run 3: 0 failures; v2 0/12 |
| Parsing | Haulier "no trailer available" not recognised | Pattern added (English and Malay) | that case correct in v2 |
| Source weight | Depot "no empty available" weighted as weak → withheld | Depot, terminal and port e-mails count as operator evidence | That case passes |
| Tie between causes | Pre- and post-release causes tied → withheld | Tie-break with a staff check on D&D attribution | run 3 |
| Timeline end date | D/O hold ended at customs release | Ends at D/O issue; consignee delay ends at last gate-out | run 4 |
| Multi-container total | Reply had per-container amounts only | Shipment total line | v2 RM2,260.00 |
| Malay intent | "kenapa lambat release?" not classified | `kenapa/mengapa` added | v2 correct |
| Ground truth | Invoice e-mail filed under another job | Adjudication file written before code fixes; both scores reported | — |
| Evaluator | 13 real `T:`/`file:line` citations counted as fabricated | Checker fixed | run 2 |

Runs 2–4 are development retests on the examples that informed the fixes. Only final_v2 is evidence of generalisation.

**Known open errors:** export causes never resolve (no loading date in the exports); `document_mismatch` ends at customs release rather than D/O issue; scan-based mismatches on two jobs were missed; some "since" dates come before the triggering e-mail; "IC number" in customer text is over-masked.

## 4. Cost estimate

**Pricing source:** https://platform.claude.com/docs/en/about-claude/pricing, fetched 2026-12-08 (per million tokens): Opus 5.5 $4.00 in / $20.00 out; Sonnet 5.5 $2.00 / $10.00; Haiku 5.5 $0.10 / $0.50. Batch API −50%.

Token counts are **estimated** from **measured** prompt characters (3.0 characters per token, range 2.5–4.0), because no API key was available. `ai_trace` records provider-reported tokens once a key is configured.

| Component | Input chars (measured mean) | Input tokens (est.) | Output tokens (est.) |
| --- | --- | --- | --- |
| Diagnosis summary (staff question) | 5,427 | 1,809 | 250 (assumed) |
| Reply wording (customer draft) | 1,811 | 604 | 310 |

| Cost (estimated) | Opus 5.5 | Sonnet 5.5 | Haiku 5.5 |
| --- | --- | --- | --- |
| Per staff question | $0.0122 | $0.0061 | $0.0003 |
| Per customer message (model used for 64% of messages, measured) | $0.0055 | $0.0028 | $0.0001 |
| Embeddings, retrieval, D&D, diagnosis | $0 (local) | | |
| Per day, planning volume (20 messages + 40 staff questions, **assumed**) | **$0.60** | | |
| Per day, observed e-mail rate (1 + 1, measured) | $0.018 | | |
| Per day, stress (100 + 200) | $2.99 | | |

Ways to reduce cost: keep embeddings and retrieval local; keep the model to short wording calls; skip the model on manual cases; use Sonnet (half) or Haiku (≈40× cheaper) after a quality test; Batch for overnight summaries. The 20% accuracy target cannot be checked until provider-measured tokens exist.

## 5. Time saved

Baseline minutes are **estimated** (no time study exists). "After" is **measured** on the prototype (n = 12, v2 messages, review operated by an agent), with an estimated human reading time added.

| Step | Before (min) | After (min) |
| --- | --- | --- |
| Read message, identify customer and job | 3 | 0.01 (automatic, measured) |
| Search e-mails, tracker, records | 8 | 0 (automatic) |
| Compare B/L, invoice, packing list | 5 | 0 (automatic) |
| Calculate D&D across tiers | 6 | 0 (automatic, < 1 ms) |
| Find current SOP and allowed wording | 3 | 0 (automatic) |
| Write the reply | 4 | 0 (draft) |
| Review: read draft, open citations, edit, approve | 2 | 3.0–5.0 (human estimate; agent measured 0.08–0.25) |
| Send | 1 | 0 (dispatcher) |
| **Total, draft path** | **32** | **3.0–5.0** |

Across all 12 tickets (both draft and manual paths): 309 min before → 46.6 min after (adjusted), **262.4 minutes saved (84.9%)**. For a draft approved as-is: 32 → 3.0 min, **29 minutes saved (90.6%)**. Assumptions: an experienced staff member; e-mails often misfiled (as the audit showed); a human needs 3 min to read a draft plus 2 min per edit. A human-timed session is still needed.
