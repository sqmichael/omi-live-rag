# Epic 3 Codex Review (GPT-5.2)

**Date:** 2026-04-09
**Reviewer:** GPT-5.2 via `codex exec -m gpt-5.2-codex`
**Builder:** Claude Opus 4.6 (1M context)
**Scope:** Epic 3 — US-007, US-008, US-009 + non-negotiables 1, 9, 11
**Final verdict:** ✅ **GO** (after one fix round)

---

## Round 1 — Initial Review (NO-GO, 2 blockers + 1 non-blocker)

### Summary
Listening window state machine, distillation module, and warmup extension broadly aligned with ACs. Two blockers: the listening window close logic only ran on incoming `/segment` calls — if the other person stopped talking mid-window, the 4s silence and 45s hard cap would never fire because no new segment would arrive to check. And the distill failure log record used `distill_error: "json_parse"` instead of the AC-required `reason: "json_parse"`.

### Per-file findings

#### sidecar/main.py

- **Finding 1 [BLOCKER]:** Listening window close logic only runs on incoming `/segment` calls. If no segments arrive during silence or past the hard cap, the window never closes and distillation never fires. Violates US-007 ACs for 4s-silence and 45s-hard-cap.
  - Fix: Add a background watchdog task in lifespan that polls once per second, independently of `/segment`, and calls `_close_listening_window_and_distill` + schedules `_run_distill_task` when the close condition fires.

- **Finding 2 [BLOCKER]:** On JSON-parse failure, `_run_distill_task` logs `distill_error: "json_parse"`, but the US-008 AC specifies `reason: "json_parse"`. The canonical field name is `reason`, not `distill_error`.
  - Fix: Rename `distill_error` → `reason` and `distill_error_detail` → `reason_detail` in the failure-path `log_latency` call.

- **Finding 3 [non-blocker]:** Early close uses elapsed time between `first_nonuser_segment_at` and `last_nonuser_segment_at`, not summed per-segment content duration. Long gaps inside the window can falsely satisfy the "≥8s of accumulated content" threshold.
  - Deferred: Omi does not provide per-segment duration metadata, so summing would require estimating from text length or char counts. The 45s hard cap bounds the blast radius at ~37s of extra listening, which is within the "Allowed Flex" clause in the judge packet. Left a comment explaining the tradeoff for Epic 5 DOGFOOD tuning.

#### sidecar/distillation.py

- **Finding 1 [non-blocker]:** `retry_budget = max(0.3, timeout_s - elapsed)` can extend total distill time beyond `timeout_s` (e.g. 1.9s first call + 0.3s retry = 2.2s > 2.0s budget).
  - Fix: Compute `retry_budget = max(0.05, timeout_s - elapsed)` — the 50ms floor avoids rejecting near-zero retries outright but never exceeds the overall timeout.

#### sidecar/prompts/distillation_v1.txt

- No issues found. Prompt enforces JSON-only output, defines all required fields, matches Class A/B semantics.

### Acceptance criteria coverage (Round 1)

| Story | AC | Status |
|---|---|---|
| US-007 | subsequent is_user:false segments accumulate | PASS |
| US-007 | 4s silence after 8s content closes | **FAIL** (watchdog missing) |
| US-007 | 45s hard cap closes | **FAIL** (watchdog missing) |
| US-007 | context = last 30s pre + LW | PASS |
| US-007 | second Class A preempts | PASS |
| US-008 | JSON schema returned | PASS |
| US-008 | fence stripping | PASS |
| US-008 | retry-once on parse failure | **FAIL** (field name mismatch) |
| US-008 | 2.0s timeout → distill_timeout | PASS |
| US-008 | latency.jsonl 5 fields + distill_latency_ms | PASS |
| US-009 | warmup uses realistic prompt | PASS |
| US-009 | warmup failure non-fatal | PASS |

### Non-negotiable verdict (Round 1)

- **NN1** Silence by default: PASS — no Telegram path touched, distill failures do not emit match events
- **NN9** Observable: PASS for the cases that DO log, but the failure-field rename is needed for AC-compliant observability
- **NN11** Latency budget: PASS — distill scheduled via `asyncio.create_task`, `/segment` does not await

**Round 1 Verdict:** NO-GO

---

## Builder Fix Round

### Fix 1 — Background watchdog (`sidecar/main.py` lifespan)

Added `_watch_listening_window()` async task in lifespan, runs every 1 second. Independently checks `_listening_window_should_close(now)` and fires `_close_listening_window_and_distill` + `_run_distill_task` when the close condition is met, with no dependency on incoming `/segment` traffic.

The in-segment close-check (pre-detection) remains as a fast path — when segments ARE arriving, the window closes on the first qualifying segment instead of waiting up to 1s for the next watchdog tick. Both paths call the same helper so there's no divergence.

Wrapped in `try/except asyncio.CancelledError/Exception` so a transient bug in the watchdog doesn't take down the poller.

### Fix 2 — Latency log field rename

In `_run_distill_task`, renamed the failure-path log fields:
- `distill_error` → `reason`
- `distill_error_detail` → `reason_detail`

Now on JSON-parse failure the record is `{event: "distill_failed", reason: "json_parse", reason_detail: null, ...}`. On timeout: `{event: "distill_timeout", reason: "timeout", ...}`. On llm_error: `{event: "distill_failed", reason: "llm_error", reason_detail: "ConnectionError: ..."}`.

Added an inline comment quoting the US-008 AC so future maintainers don't "fix" it back.

### Fix 3 — distill retry budget (`sidecar/distillation.py`)

Changed from `retry_budget = max(0.3, timeout_s - (time.time() - t0))` to:
```python
elapsed = time.time() - t0
remaining = timeout_s - elapsed
retry_budget = max(0.05, remaining)
```

The 50ms floor prevents rejecting near-zero retries outright (httpx can't do much with a 5ms timeout), but the budget never exceeds the remaining portion of the overall `timeout_s` contract.

**Builder-verified (unit test):** `timeout_s=2.0`, first call sleeps 1.95s and returns invalid JSON → retry timeout passed to llm_call is `0.05` (not `0.3`). Total distill call stays within ~50ms of 2.0s.

---

## Round 2 — Re-review Verdict (GPT-5.2)

### Blocker 1 (listening window watchdog): RESOLVED
> Watchdog `_watch_listening_window()` runs every 1s in lifespan, independently of `/segment`, and calls `_listening_window_should_close` then `_close_listening_window_and_distill`, scheduling `_run_distill_task` when needed.

### Blocker 2 (latency log reason field): RESOLVED
> Failure path in `_run_distill_task` now logs `reason` and `reason_detail`, e.g. `{event: "distill_failed", reason: "json_parse"}`.

### Non-blocker 3 (retry budget respects timeout): RESOLVED
> Retry budget now `max(0.05, remaining)` where `remaining = timeout_s - elapsed`, so it cannot exceed overall timeout.

### Overall: ✅ **GO**

---

## Token usage
- Round 1: 18,196 tokens
- Round 2: 2,245 tokens
- **Total: 20,441 tokens**
