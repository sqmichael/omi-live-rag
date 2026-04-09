# DOGFOOD Session 001 — Annotated

**Date:** 2026-04-09
**Wearer:** Michael
**Duration:** ~1h48m (15:25–17:14)
**Location / context:** Multiple conversations (networking, business discussions)
**Sidecar version:** `6fae1a3` (pre-fix; fixes in `b876e1c`)
**triggers.yaml snapshot:** `docs/dogfood/session-001-triggers.yaml`
**Session ID:** `20260409T152548-8903`

---

## Session Summary

**Total segments posted:** ~200+ (estimated from buffer sizes in logs)
**Total trigger fires:** 16
**Class A fires:** 12
**Class B fires:** 4
**Distill successes:** 7
**Distill failures:** 9 (all `json_parse` — need_source "S" validation bug)
**Matches sent to Telegram:** 7
**Suppressed (low confidence):** 0
**False triggers (matched on short fragments):** 8

**Would-forward rate:** 1/7 = **14%** (target ≥80%)

---

## Annotation Table

| # | Time | Class | Trigger Phrase | Matched Text | Outcome | Conf | Score | Exec ms | Need Summary | Would-Forward? | Notes |
|---|------|-------|---------------|-------------|---------|------|-------|---------|-------------|----------------|-------|
| 1 | 15:33 | A | so what are you working on | so | SENT | 0.6 | 0.555 | 2080 | "law of fighting citizens and Holon Village" | **would-not-forward** | False trigger on "so". Garbled transcription — "Holon Village" = Holland Village. Match query nonsensical. |
| 2 | 15:43 | B | i know someone | i know someone | SENT | 0.9 | 0.674 | 2047 | "defense technology startups" | **would-forward** | Correct! Friend scouting for Insignia Ventures, needed defense tech startup intros. Pipeline worked as designed. |
| 3 | 15:49 | A | what do you do | you | SENT | 0.8 | 0.596 | 2198 | "upgrade models, handle multi-step tasks" | **would-not-forward** | False trigger on "you". Misattribution — Michael was explaining multi-model orchestration, not seeking help. |
| 4 | 15:52 | A | so what are you working on | so | FAILED | — | — | — | — | false trigger | need_source "S" validation failure. Matched on "so". |
| 5 | 15:57 | A | what are you up to these days | these | FAILED | — | — | — | — | false trigger | need_source "S" validation failure. Matched on "these". |
| 6 | 15:58 | A | so what are you working on | or what | FAILED | — | — | — | — | false trigger | need_source "S" validation failure. Matched on "or what". |
| 7 | 16:00 | A | what are you working on now | no | FAILED | — | — | — | — | false trigger | need_source "S" validation failure. Matched on "no". |
| 8 | 16:04 | A | so what are you working on | so | FAILED | — | — | — | — | false trigger | need_source "S" validation failure. Matched on "so". |
| 9 | 16:18 | B | i know someone | i know someone | SENT | 0.6 | 0.576 | 2207 | "supply/demand of content creation" | **would-not-forward** | Michael was explaining a business model framework (supply vs demand side), not expressing a need. |
| 10 | 16:18 | A | what's your focus right now | right | SENT | 0.85 | 0.668 | 2507 | "SEO optimizer for content creation journey" | **would-not-forward** | Other person described their role (SEO optimizer) but didn't express a need. Gemma described what they do, not what they need. Close — could have surfaced "content curators" as their implicit need. |
| 11 | 16:22 | A | so what are you working on | so | FAILED | — | — | — | — | false trigger | need_source "S" validation failure. Matched on "so". |
| 12 | 16:23 | B | i know someone | i know some o | SENT | 0.8 | 0.754 | 1320 | "make a property luxury" | **would-not-forward** | Michael said "I know someone who does straps for luxury watches". Omi garbled "luxury watches" → "property luxury". Michael already knew who to intro — no match needed. |
| 13 | 16:32 | A | tell me about yourself | yours | FAILED | — | — | — | — | false trigger | need_source "S" validation failure. Matched on "yours". |
| 14 | 16:35 | A | so what are you working on | so | FAILED | — | — | — | — | false trigger | need_source "S" validation failure. Matched on "so". |
| 15 | 16:40 | B | who can I introduce | i i | SENT | 0.9 | 0.535 | 2536 | "fire three of his administrators" | **would-not-forward** | Discussion about AI replacing admin jobs at a law firm — hypothetical, not a need. Omi garbled again. |
| 16 | 17:13 | A | tell me about yourself | but you | FAILED | — | — | — | — | false trigger | need_source "S" validation failure. Matched on "but you". |

---

## Missed Triggers

No known missed triggers — Michael didn't report intentionally saying trigger phrases that failed to fire. However, with 8 false triggers consuming attention, genuine trigger moments may have been masked.

---

## Latency Sample (execution_ms for the 7 sent fires)

```
fire 1: execution_ms = 2080
fire 2: execution_ms = 2047
fire 3: execution_ms = 2198
fire 9: execution_ms = 2207
fire 10: execution_ms = 2507
fire 12: execution_ms = 1320
fire 15: execution_ms = 2536
```

- **p50** = 2198 ms → NN11 target ≤ 2500ms ✓
- **p95** = 2536 ms → NN11 target ≤ 4000ms ✓
- **max** = 2536 ms

Latency is within budget. The pipeline speed is fine.

---

## Root Cause Analysis

### Bug 1: False triggers from partial substring matching (8/16 fires)
`rapidfuzz.partial_ratio` gives score=100 for "so" matching "so what are you working on" because it finds perfect 2-char substrings. The substantial-portion gate (rule B: ≤12 tokens) let short standalone segments through.

**Fix applied (commit `b876e1c`):** `min_matched_chars=10` gate added to `trigger_detector.py`. Matched text must be ≥10 characters to fire. Eliminates all false triggers ("so"=2, "you"=3, "right"=5, "or what"=7) while preserving real ones ("boardy boardy"=13, "i know someone"=14).

### Bug 2: Gemma need_source "S" validation failure (9/9 Class A distills after 15:50)
Context format uses `[U]` and `[S]` speaker labels. Gemma returned `need_source: "S"` (echoing the label) instead of `"A"` or `"B"`. The validator rejected "S" as invalid and treated the response as a JSON parse failure.

**Fix applied (commit `b876e1c`):** Accept "S" in `_VALID_NEED_SOURCES` and map it to "A" in `distillation.py`.

### Bug 3: Gemma misreads explanations/hypotheticals as needs (4/7 sent fires)
Fires 3, 9, 12, 15 all involved Michael explaining concepts or discussing hypotheticals, but Gemma interpreted them as actionable needs with 0.6–0.9 confidence.

**Fix applied (commit `b876e1c`):** Distillation prompt (`prompts/distillation_v1.txt`) rewritten with explicit anti-patterns: explaining ≠ needing, describing role ≠ seeking, hypotheticals ≠ actionable, offering a known connection ≠ seeking a match. Confidence scoring guidance tightened with concrete threshold descriptions.

### Upstream: Omi transcription quality
"Holland Village" → "Holon Village", "luxury watches" → "property luxury", "fire three administrators" (garbled). Not fixable in the pipeline — but better intent detection (bug 3 fix) would have suppressed these fires since the speaker wasn't expressing a need.

---

## Observations

**What worked:**
- Fire 2 was perfect — friend expressed a real need (defense tech startups for Insignia Ventures), trigger fired correctly, match was relevant
- Latency is consistently within budget (p50=2198ms, all <2600ms)
- Listening window mechanics worked (silence-based close, correct context collection)
- Silence-by-default works — no spontaneous fires outside of triggers

**What didn't work:**
- 50% of fires were false triggers from fragment matching
- 100% of Class A distillations after 15:50 failed due to need_source validation
- Gemma can't reliably distinguish "explaining" from "needing"
- Omi transcription quality is poor for proper nouns and specific terms

**DOGFOOD assessment:** The architecture is sound but the detection and distillation layers need the three fixes applied. Would-forward rate of 14% is not shippable; the three fixes should bring this dramatically up by eliminating false triggers (8 fires gone), fixing distill failures (9 fires recovered), and suppressing non-need explanations (lower confidence → gated).

---

## Adjustments Applied for Session 002

- `settings.min_matched_chars`: added, default 10 (new gate)
- `need_source` validation: "S" → "A" mapping added
- Distillation prompt: rewritten with anti-pattern guidance
- `settings.confidence_floor`: kept at 0.55 (may raise to 0.65 after session 2)
- Deployed to media-server and verified: commit `b876e1c`
