# Epic 4 Codex Review (GPT-5.2)

**Date:** 2026-04-09
**Reviewer:** GPT-5.2 via `codex exec -m gpt-5.2-codex`
**Builder:** Claude Opus 4.6 (1M context)
**Scope:** Epic 4 — US-010, US-011, US-012 + non-negotiables 3, 4, 7, 9, 11
**Final verdict:** ✅ **GO** (after one fix round)

---

## Round 1 — Initial Review (NO-GO, 2 blockers + 3 non-blockers)

### Summary
Match pipeline, attribution, and confidence gate broadly aligned. Two blockers: the match score gate was implicit (`if not match_body`) instead of an explicit `match_score >= PEOPLE_THRESHOLD` check, risking silent breakage if the internal filter ever changed; and "body reuses format_people_match verbatim" couldn't be verified without the function's source. Three non-blockers: telegram_client returned `"network"` on httpx ImportError, and the NN11 latency estimate assumed `format_people_match` was an LLM call.

### Per-file findings

#### sidecar/main.py
- **Finding 1 [BLOCKER]:** US-012 requires `match_score >= PEOPLE_THRESHOLD(0.45)` as an explicit gate. `_run_match_and_send` only checked `if not match_body: suppressed`, which relies on `_handle_people_search`'s internal filter. A future refactor of that internal filter would silently break the AC.
  - Fix: Add `or match_score < PEOPLE_THRESHOLD` to the gate condition. Explicit layer-local enforcement.

- **Finding 2 [BLOCKER]:** US-011 says "Body reuses `format_people_match` verbatim." The reviewer couldn't verify without the function's source.
  - Fix: Provided `format_people_match` source inline in the re-review prompt. Verified: pure-Python string formatting, does not reference `speech`, `_handle_people_search` returns its output directly as `match_response.match`.

#### sidecar/telegram_client.py
- **Finding 3 [non-blocker]:** `send_message` returned `"network"` on httpx ImportError, conflating missing dependency with runtime network failure.
  - Fix: Return `"missing_dependency"` instead, so DOGFOOD annotation can distinguish deploy-time config from runtime transient failure.

- **Finding 4 [non-blocker]:** `format_attributed_message` treats any non-`"U"` as "They said:" — even an invalid `need_source` like `"X"`. The reviewer noted this as acceptable defensive default since distillation.py already validates `need_source` at parse time.
  - Deferred as acceptable: the schema validator in `distillation.parse_distill_response` rejects any `need_source` not in `{"U", "A", "B"}`, so an invalid value cannot reach `format_attributed_message` in the normal path. The defensive default is a safety net, not the primary gate.

#### NN11 latency budget
- **Finding 5 [non-blocker]:** Original review estimated p50 > 2500ms based on incorrect assumption that `format_people_match` was an LLM call (~400ms).
  - Fix: Correct the math. `format_people_match` is pure Python (<5ms), so the true p50 is distill (~640ms warm) + FAISS/Zilliz (~200ms parallel) + format (~5ms) + Telegram (~200ms) = ~1050ms, well under budget. p95 worst case: cold distill (~2.0s) + Telegram spike (~800ms) ~= 3000ms, under 4000ms p95.

### Acceptance criteria coverage (Round 1)

| Story | AC | Status |
|---|---|---|
| US-010 | direct call signature match | PASS |
| US-010 | no extract_and_classify invoked | PASS |
| US-010 | legacy /match unchanged | PASS |
| US-010 | origin=trigger / legacy_match | PASS |
| US-011 | need_source=U → You said | PASS |
| US-011 | need_source=A/B → They said | PASS |
| US-011 | telegram_fail on delivery failure | PASS |
| US-011 | body reuses format_people_match verbatim | **FAIL** (unverifiable) |
| US-011 | tokens from sidecar env | PASS |
| US-012 | confidence < 0.55 suppressed | PASS |
| US-012 | both gates pass → send | **FAIL** (score gate implicit) |
| US-012 | low_match_score suppressed_reason | **FAIL** (implicit via match=None only) |
| US-012 | floor tunable via triggers.yaml | PASS |

### Non-negotiable verdict (Round 1)

- **NN3** Attribution: PASS
- **NN4** Confidence gate: **FAIL** (match score threshold not enforced at the Epic 4 layer)
- **NN7** Plugin dumb pipe: PASS (plugin Telegram code removed in Epic 1; Epic 4 only extends sidecar)
- **NN9** Observable origin: PASS
- **NN11** Latency budget: **FAIL** (per incorrect `format_people_match` assumption)

**Round 1 Verdict:** NO-GO

---

## Builder Fix Round

### Fix 1 — Explicit match_score gate (`sidecar/main.py`)

Added explicit `match_score < PEOPLE_THRESHOLD` check to the score-gate path alongside the `if not match_body` check:

```python
match_score = float(match_response.score or 0.0)

# Two belt-and-suspenders conditions suppress on low match score:
#   (a) match_body is None — this is how _handle_people_search
#       signals "no result cleared PEOPLE_THRESHOLD internally"
#   (b) match_score < PEOPLE_THRESHOLD — explicit check at this
#       layer so the AC gate is enforced here even if a future
#       refactor of _handle_people_search changes its internal
#       filter semantics.
if not match_body or match_score < PEOPLE_THRESHOLD:
    log_latency({
        **base_record,
        "event": "suppressed",
        "suppressed_reason": "low_match_score",
        "distill_confidence": round(confidence, 3),
        "match_score": round(match_score, 3),
        "people_threshold": PEOPLE_THRESHOLD,
        ...
    })
    return
```

**Builder-verified (unit tests):**
- `MatchResponse(match="weak match", score=0.30)` → suppressed (new explicit gate fires)
- `MatchResponse(match="exact threshold", score=0.45)` → sends (boundary inclusive)
- `MatchResponse(match="above threshold", score=0.46)` → sends

### Fix 2 — Clarified with inlined `format_people_match` source

Provided the verbatim source from `sidecar/main.py:1150-1175` in the re-review prompt. Confirmed by GPT-5.2 on re-review: the function is pure Python, does not reference `speech`, and `_handle_people_search` returns its output directly as `match_response.match`. No code change needed — verification issue only.

### Fix 3 — `missing_dependency` error code (`sidecar/telegram_client.py`)

```python
try:
    import httpx
except ImportError as e:
    return {
        "ok": False,
        "error": "missing_dependency",   # was "network"
        "latency_ms": 0,
        "detail": f"httpx import failed: {e}",
    }
```

### Fix 5 — NN11 corrected math

Provided corrected breakdown in re-review prompt. Re-review accepted:
- Distill warm ~640ms (OQ-02 measured)
- FAISS || Zilliz ~200ms effective
- format_people_match <5ms (pure Python)
- Telegram ~200ms
- **p50 ~1050ms** << 2500ms budget
- p95 worst case ~3000ms << 4000ms budget

Warmup in Epic 3 (US-009) covers the cold-start case.

---

## Round 2 — Re-review Verdict (GPT-5.2)

### Blocker 1 (explicit match_score gate): RESOLVED
> `_run_match_and_send` now explicitly checks `match_score < PEOPLE_THRESHOLD` in addition to `match_body` (per snippet).

### Blocker 2 (format_people_match verbatim): RESOLVED
> `_handle_people_search` returns `match=oneliner` where `oneliner = await format_people_match(...)`, and the provided `format_people_match` source is pure Python.

### Non-blocker 3 (missing_dependency error code): RESOLVED
> `send_message` now returns `{"error": "missing_dependency"}` on `ImportError`.

### NN11 latency budget (corrected math): PASS
> With pure-Python `format_people_match`, p50 ~1000–1200ms < 2500ms; p95 still < 4000ms per provided breakdown.

### Overall: ✅ **GO**

---

## Token usage
- Round 1: 5,933 tokens
- Round 2: 3,332 tokens
- **Total: 9,265 tokens**

## Notes

- **NN11 caveat:** The p50 estimate assumes warm Gemma. First-session-of-the-day fires may hit a cold model before the warmup task completes. Epic 5 DOGFOOD will confirm whether the first-fire latency actually sits under 2500ms in practice, or whether the warmup task needs to complete synchronously before accepting `/segment` traffic (trade off: longer sidecar startup time for guaranteed first-fire warmth).

- **Non-blocker 4 (format_attributed_message defensive fallthrough):** Deferred because `distillation.parse_distill_response` already rejects invalid `need_source` values at schema-validation time, so the defensive fallthrough is a safety net that cannot actually fire in the normal path. If a future refactor removes that validation, this becomes a real gap — documented here as a latent dependency.
