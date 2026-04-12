# Epic 2 Implementation-Drift Check (GPT-5.4)

**Date:** 2026-04-08
**Judge:** GPT-5.4 via `codex exec -m gpt-5.4` (different model family from Claude Opus builder)
**Method source:** `~/reference/libraries/superpowers-methods/implementation-drift.md`
**Frozen target:** `docs/planning/judge-packet-triggers.md`
**Scope:** Epic 2 — US-004, US-005, US-006 + non-negotiables 1, 2, 5, 6, 9
**Final verdict:** ✅ **aligned** (after one fix round)

---

## Round 1 — Initial Drift Check: DRIFTED (3 items)

### Done Means (Epic 2 slice, per judge)
Trigger detection is silent by default. When Michael says a trigger phrase with `is_user: true`, the detector produces exactly one fire event per segment, subject to reported-speech filtering, substantial-portion enforcement, and per-class + global cooldowns. Fires and suppressions are logged with observability sufficient for DOGFOOD annotation. Class B `boardy boardy` bypasses cooldowns as an explicit override.

### Verdict: drifted
> The core detector path is mostly sound, and I do not see an Epic 1-style clock-base/lifecycle bug in the cooldown path. But the implementation still misses the product intent in live DOGFOOD on two fronts: some reported-speech cases can slip through because normalization is ASCII-apostrophe-only, and non-cooldown suppressions are completely invisible in `latency.jsonl`.

### Matched Intent (Round 1)
- Cooldowns are measured from the same wall-clock `now` passed into detection, and idle-gap session reset clears cooldown state — no Epic-1-style mixed-clock lifecycle failure
- Silence-by-default is correct for non-user, empty, and non-matching segments
- Gate order is correct for the backlog examples: fuzzy match → blocklist → substantial-portion → cooldowns

### Drift Items

**Drift 1 — Content suppressions are silent:**
`detect()` only emitted events for fires and cooldown suppressions. Reported-speech rejections and substantial-portion rejections returned no event at all, even though NN9 says fires and suppressions must be logged with enough detail for DOGFOOD annotation.
- **Impact:** In a live session, Michael would see an obvious phrase not fire and the logs would look identical whether the detector never matched it or matched it and suppressed it for being quoted/buried. That breaks annotation and tuning.

**Drift 2 — Smart-apostrophe transcripts can bypass reported-speech filtering:**
`normalize()` preserved only ASCII `'`. Curly apostrophes became spaces, so `"he's like"` normalized to `"he s like"` and `"they're like"` to `"they re like"`. Those no longer matched `REPORTED_SPEECH_PHRASES`, which are stored as ASCII-apostrophe phrases.
- **Impact:** Real Omi STT output using smart punctuation could incorrectly fire on reported speech like `"he's like what do you do"` or `"they're like what do you need"`.

**Drift 3 — A cooldown suppression can mask a later Class B override in the same segment:**
On the first cooldown suppression, `detect()` immediately `return`ed. Because Class A was scanned before Class B, a segment containing a cooled-down Class A phrase and a later Class B phrase — including `boardy boardy` with `bypass_cooldown: true` — never gave Class B a chance.
- **Impact:** If Omi batches multiple clauses into one segment, Michael could say the explicit override during an active cooldown and still get silence because an earlier Class A match was suppressed first.

### Per-NN coverage (Round 1)
- **NN1** Silence by default: ALIGNED — non-user/empty/non-matching segments produce no events
- **NN2** Fuzzy matching: ALIGNED — rapidfuzz.partial_ratio_alignment with default threshold 85, per-phrase override
- **NN5** Reported speech filtered: **DRIFTED** — smart-apostrophe variants slip through
- **NN6** Substantial portion: ALIGNED — Rules A/B/C correct, blocker order preserves the `telling` rejection
- **NN9** Observable: **DRIFTED** — content suppressions emit no events

**Round 1 Verdict:** DRIFTED

### Drift context — a note on the original Round 1 Codex (2A) blocker

While implementing Drift 1, the builder discovered that the Epic 2 code-review Round 1 blocker ("I was telling Sarah what you do for a living would fire via Rule B") was partially fictional: the canonical test text uses `"what you do"` (not `"what do you do"`), and the fuzzy match score between that substring and the configured `"what do you do"` phrase is only ~78.6, below the 85 threshold. The "telling/tells" blocklist addition applied in fix round 1 is defensive coverage but was not strictly necessary for that specific test case. This does not invalidate any Epic 2 work — the blocklist expansion is good defense-in-depth — but it does mean the smoke test Test 3 sub-case was passing for the wrong reason (fuzzy miss, not blocklist filter). Fixed in this round by updating the smoke test to use a text that actually fuzzy-matches so the blocklist path is really exercised.

---

## Builder Fix Round

### Fix 1 — Content suppression events (`sidecar/trigger_detector.py`, `sidecar/main.py`)

Added `blocklist_suppressed` and `substantial_portion_suppressed` event kinds. The detector emits one content suppression event per segment (first candidate only, to keep logs signal-dense) when a fuzzy match clears threshold but is rejected by the blocklist or substantial-portion gate. A real fire in the same segment outranks any accumulated content suppressions — `_fire()` explicitly clears them before appending the fire event so a single segment never logs both.

The `sidecar/main.py` logging block now maps the new event kinds into the latency.jsonl event name vocabulary and adds a `FILTERED` structured log line so ops can grep for content-suppressed fires vs cooldown-suppressed fires. All AC-required fields (`session_id, class, phrase, matched_text, fuzzy_score, suppressed_reason`) are populated on suppression records.

**Rationale for one-per-segment emission:** Multiple phrase candidates can fuzzy-match a single segment (e.g. `what do you do` and `what do you need` both scoring ≥85 on `"he said what do you do for work"`). Logging each one would spam latency.jsonl; logging none breaks observability. Logging the first creates a useful signal ("detector saw a content-suppressed candidate in this segment") without duplicating noise.

### Fix 2 — Smart-apostrophe canonicalization (`sidecar/trigger_detector.py` `normalize()`)

Added Unicode-apostrophe canonicalization at the start of `normalize()`, rewriting U+2019, U+2018, U+02BC, U+FF07, and U+201B to ASCII `'` before the punctuation-stripping regex runs. This makes the reported-speech phrase list (which contains ASCII-apostrophe entries like `"he's like"`, `"they're like"`) robust to Omi STT output and phone-keyboard autocorrect that emit curly quotes.

Added a docstring comment explaining why this step is load-bearing — the filter was silently incorrect on realistic transcripts, and a future refactor might "clean up" the Unicode replacements without realizing they're a correctness dependency.

### Fix 3 — Bypass-first pre-scan (`sidecar/trigger_detector.py` `detect()`)

Split the phrase scan into two explicit passes:
- **Pass 1** — scan all phrases across Class A and Class B for any with `bypass_cooldown: true`. If one matches the content gates, fire it immediately and return.
- **Pass 2** — normal Class A then Class B scan, skipping any phrase with `bypass_cooldown: true` (already handled in Pass 1). Cooldown checks apply here.

This guarantees `boardy boardy` (and any other future bypass phrase) fires ahead of any Class A cooldown suppression in the same segment. Refactored the match/fire logic into `_try_match()` and `_fire()` closures inside `detect()` to avoid duplicating the content-gate code across the two passes.

### Fix bonus — Smoke test hardening (`scripts/smoke_test_triggers.py`)

Discovered while implementing Fix 1: the smoke test Test 3 sub-case used `"I was telling Sarah what you do for a living"`, which never fuzzy-matched (max score 78.6 against `"what do you do"`, below 85 threshold). And Test 4's 25-token substantial-portion text didn't fuzzy-match either. Both were passing for the wrong reason ("detector silent" vs "detector silent because content gate fired").

Updated Test 3 to use `"I was telling Sarah what do you do for a living"` (exact phrase match, fuzzy score 100, blocked by `telling` lookbehind) and Test 4 to use a 22-token segment with verbatim `"what do you do"` at the start that clears fuzzy threshold but fails all three substantial-portion rules. Test 8 now asserts:
- `fires >= 3`
- `cooldown_supp >= 1`
- `blocklist_supp >= 2`
- `subportion_supp >= 1`
- every content-suppression record has all AC fields populated
- blocklist suppressions cite `reported_speech`, substantial-portion suppressions cite `substantial_portion`

### Builder-verified (detector unit tests, 13/13 passing)

Original Epic 2 suite:
- exact Class A fires ✓
- non-user silent ✓
- empty segment silent ✓

Drift 1 (content suppressions observable):
- `"he said what do you do for fun"` → `blocklist_suppressed` ✓
- `"I was telling Sarah what do you do for a living"` → `blocklist_suppressed` ✓
- 22-token buried `"what do you do ... at networking events lately you know"` → `substantial_portion_suppressed` ✓
- content suppression event has all AC fields populated ✓

Drift 2 (smart-apostrophe):
- `"he\u2019s like what do you do"` → `blocklist_suppressed` ✓
- `"they\u2019re like what do you do"` → `blocklist_suppressed` ✓

Drift 3 (boardy-first bypass):
- mid-cooldown `"so what are you working on, boardy boardy"` → fires `boardy boardy` ✓
- `"boardy boardy"` alone during Class B cooldown → still fires ✓
- `"so what are you working on"` alone during Class A cooldown → still `cooldown_suppressed` ✓

Cooldown regressions:
- Class B repeat within 8s → `cooldown_global` ✓
- bare `"tell"` in `"tell me about yourself"` → fires (not blocked) ✓
- `"Yeah cool, so what do you do these days?"` → fires (final clause, ≤12 tokens) ✓

---

## Round 2 — Re-check Verdict (GPT-5.4)

### Drift 1 (content suppressions observable): RESOLVED
> `_try_match()` now appends `blocklist_suppressed` / `substantial_portion_suppressed` events on gate rejection, and `sidecar/main.py` explicitly logs/maps those kinds into `latency.jsonl`, so filtered matches are no longer silent.

### Drift 2 (smart-apostrophe canonicalization): RESOLVED
> `normalize()` now rewrites curly/apostrophe-like codepoints to ASCII `'` before punctuation stripping, so inputs like `he\u2019s like ...` normalize to `he's like ...` and can match the reported-speech phrases.

### Drift 3 (boardy boardy bypass-first): RESOLVED
> `detect()` now does a dedicated pre-scan for any `bypass_cooldown: true` phrase before the normal cooldown-suppression path, so a cooled-down Class A hit can no longer short-circuit a later Class B override like `boardy boardy`.

### Overall: ✅ **aligned**

---

## Notes

- **GPT-5.4 again caught what GPT-5.2 missed.** The code review (Checkpoint 2A, GPT-5.2) returned GO after one fix round, verifying that the code satisfied the ACs on paper. The drift check (Checkpoint 2B, GPT-5.4) caught three orthogonal product-fit failures: one observability gap (silent content filtering), one text-normalization gap (smart apostrophes), and one state-ordering gap (boardy boardy masked by an earlier Class A cooldown). Same lesson as Epic 1: the code review checks that the code matches the AC; the drift check checks whether the code delivers the user-facing promise. Both are needed.
- **The smoke test hardening was incidental but valuable.** Implementing Drift 1 surfaced that two smoke test cases had been passing for the wrong reason. Without the observable-suppression fix, we would never have noticed because the test only checked `trigger_fires == 0`. Observability is the foundation for annotation *and* for test correctness.
- **The Round 1 Codex 2A "blocker"** about `"I was telling Sarah what you do for a living"` firing via Rule B was partially fictional — the fuzzy match score for the canonical text is ~78.6, below threshold. The builder's fix (adding `telling` / `tells` to the blocklist) is still a good defensive addition, but the smoke test was not actually exercising the blocklist path until Fix 1 in this round.

## Token usage
- Round 1: ~31,800 tokens (GPT-5.4, full inlined context)
- Round 2 (re-check): ~23,300 tokens (GPT-5.4, fix deltas inlined)
- **Total: ~55,100 tokens**
