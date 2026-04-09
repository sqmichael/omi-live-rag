# Epic 2 Codex Review (GPT-5.2)

**Date:** 2026-04-08
**Reviewer:** GPT-5.2 via `codex exec -m gpt-5.2-codex`
**Builder:** Claude Opus 4.6 (1M context)
**Scope:** Epic 2 — US-004, US-005, US-006 + non-negotiables 1, 2, 5, 6, 9
**Final verdict:** ✅ **GO** (after one fix round)

---

## Round 1 — Initial Review (NO-GO, 2 blockers + 1 non-blocker)

### Summary
Fuzzy matching, cooldowns, and substantial-portion logic broadly aligned with ACs. Two blockers: the reported-speech filter missed `"telling"`, so the AC's canonical "I was telling Sarah what you do for a living" example would still fire via Rule B (≤12-token segment). And the `latency.jsonl` records used `trigger_class`/`trigger_phrase` keys and `event: "fire"` instead of the AC-required `class`/`phrase` and `event: "trigger_fire"`.

### Per-file findings

#### sidecar/trigger_detector.py
- **Finding 1 [BLOCKER]:** `REPORTED_SPEECH_WORDS` omits `tell/telling/tells`. The 12-token segment `"I was telling Sarah what you do for a living"` falls through the blocklist and then passes Rule B (≤12 short standalone), producing an incorrect fire.
  - Fix: add `"telling"` and `"tells"` (deliberately NOT bare `"tell"` because `"Tell me, what do you do?"` is a legitimate networking question).

#### sidecar/main.py
- **Finding 2 [BLOCKER]:** `/segment` trigger logging uses `event: "fire"` and `trigger_class`/`trigger_phrase` keys. US-004 AC specifies `event: "trigger_fire"` with top-level `class`/`phrase`.
  - Fix: rewrite the `log_latency` call in the trigger event loop.

#### scripts/smoke_test_triggers.py
- **Finding 3 [non-blocker]:** Tests 3 and 4 run inside the class A cooldown set by Test 1, so a reported-speech failure or substantial-portion failure would be masked as a cooldown suppression. The tests would pass for the wrong reason.
  - Fix: either sleep >20s between tests or add a debug cooldown-reset endpoint and call it.

### Acceptance criteria coverage (Round 1)

| Story | AC | Status |
|---|---|---|
| US-004 | exact fire | PASS |
| US-004 | fuzzy fire (partial_ratio ≥85) | PASS |
| US-004 | reported speech ("asked" within 6 tokens) blocks | PASS |
| US-004 | latency.jsonl includes event/class/phrase/matched_text/fuzzy_score | **FAIL** |
| US-005 | Class B fires for is_user | PASS |
| US-005 | Class B duplicate within 20s suppressed | PASS |
| US-005 | A then B within 8s suppressed globally | PASS |
| US-005 | `boardy boardy` bypasses cooldown | PASS |
| US-006 | "what do you do" (4/4 tokens) fires | PASS |
| US-006 | "Yeah cool, so what do you do these days?" fires | PASS |
| US-006 | "I was telling Sarah ..." does NOT fire | **FAIL** |
| US-006 | 30-token segment <40% not final clause, no fire | PASS |

### Non-negotiable verdict (Round 1)

- **NN1** (silence by default): PASS — non-user segments and blocklist/substantial failures silent
- **NN2** (fuzzy matching): PASS — rapidfuzz partial_ratio_alignment with threshold default 85
- **NN5** (reported speech filtered): **FAIL** — missing `telling/tells`
- **NN6** (substantial portion enforced): PASS
- **NN9** (observable): **FAIL** — required fields `class`/`phrase` not present in latency records

**Round 1 Verdict:** NO-GO

---

## Builder Fix Round

### Fix 1 — `sidecar/trigger_detector.py`

Added `"telling"` and `"tells"` to `REPORTED_SPEECH_WORDS`. Skipped bare `"tell"` because `"Tell me, what do you do?"` is itself a natural networking question and blocking `"tell"` would create false positives. Added a comment explaining the reasoning so future maintainers don't "fix" it back.

```python
REPORTED_SPEECH_WORDS: frozenset[str] = frozenset(
    {
        "said", "says", "told", "telling", "tells",
        "asked", "quote", "mentioned", "called",
    }
)
```

**Builder-verified regressions (detector unit tests):**
- `"I was telling Sarah what you do for a living"` → BLOCKED ✓
- `"Tell me, what do you do"` → FIRES (bare `tell` not blocked) ✓
- `"tell me about yourself"` → FIRES (a legitimate Class A phrase) ✓
- `"she tells me what to do every day"` → BLOCKED via `tells` ✓

### Fix 2 — `sidecar/main.py` `/segment` trigger logging

Rewrote the `log_latency` call to emit AC-compliant field names and event names:

```python
event_name = "trigger_fire" if kind == "fire" else (kind or "trigger_unknown")
log_latency({
    "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
    "origin": "trigger",
    "event": event_name,               # "trigger_fire" | "cooldown_suppressed"
    "session_id": state.session_id,
    "class": ev.get("class"),          # was "trigger_class"
    "phrase": ev.get("phrase"),        # was "trigger_phrase"
    "matched_text": ev.get("matched_text"),
    "fuzzy_score": round(float(ev.get("fuzzy_score", 0.0)), 1),
    "suppressed_reason": ev.get("suppressed_reason"),
    "cooldown_remaining_s": ev.get("cooldown_remaining_s"),
    "bypass_cooldown": ev.get("bypass_cooldown"),
    "is_user": req.is_user,
})
```

### Fix 3 — Smoke test cooldown isolation

Added a `POST /debug/reset-cooldowns` endpoint in `sidecar/main.py` gated by `OMI_DEBUG_ENDPOINTS=true` that calls `reset_trigger_cooldowns(state.cooldown_state)`. Updated `scripts/smoke_test_triggers.py` Test 3, 4, and 5 to call `_reset_cooldowns()` before each, so they isolate from the Class A cooldown set by Test 1.

Also added the canonical `"I was telling Sarah what you do for a living"` case as an explicit Test 3 sub-assertion to prevent regression of Blocker 1.

Also tightened Test 8 assertions to require `event == "trigger_fire"` and top-level `class`/`phrase` keys, plus an explicit guard that forbids the deprecated `trigger_class`/`trigger_phrase` keys from reappearing.

---

## Round 2 — Re-review Verdict (GPT-5.2)

### Blocker 1 (telling/tells in blocklist): RESOLVED
> `sidecar/trigger_detector.py` shows `REPORTED_SPEECH_WORDS` includes `"telling"` and `"tells"` (with explicit note excluding bare `"tell"`).

### Blocker 2 (latency.jsonl event + class + phrase keys): RESOLVED
> `sidecar/main.py` logging block uses `event: "trigger_fire"` for fires and top-level `class`/`phrase` keys (not `trigger_class`/`trigger_phrase`).

### Non-blocker 3 (smoke test cooldown isolation): RESOLVED
> `scripts/smoke_test_triggers.py` Test 3 calls `_reset_cooldowns()` before both reported-speech subcases; Test 8 asserts `event: "trigger_fire"` and rejects deprecated field names.

### Overall: ✅ **GO**

---

## Token usage
- Round 1: 17,824 tokens
- Round 2 (first attempt, sandbox blocked file reads): 2,713 tokens
- Round 2 (retry with literal sed/grep content inlined): 2,169 tokens
- **Total: 22,706 tokens**

## Notes for future sessions
Codex's `--ephemeral` sandbox cannot execute `/bin/bash` shell commands to read workspace files (bubblewrap loopback denial). When the review prompt asks codex to "verify the current code", the prompt MUST include the literal file content (via `sed`/`grep`/`cat`) rather than assuming codex can read files from cwd. This happened on both Epic 1 and Epic 2 drift/review cycles — worth baking into the Checkpoint A/B command templates in build-plan.md as a lesson.
