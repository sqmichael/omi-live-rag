# Epic 4 Implementation-Drift Check (GPT-5.4)

**Date:** 2026-04-09
**Judge:** GPT-5.4 via `codex exec -m gpt-5.4`
**Builder:** Claude Opus 4.6 (1M context)
**Scope:** Epic 4 — US-010, US-011, US-012 + non-negotiables 3, 4, 7, 9, 11
**Final verdict:** ✅ **aligned** (after three fix rounds)

---

## Round 1 — Initial Drift Check: DRIFTED (5 items)

### Done Means (Epic 4 slice, per judge)
A successful distillation triggers a confidence-gated people-search call that filters by score, formats an attributed Telegram, and sends it — silently on any gate failure. No HTTP to /match, no classify LLM call, and legacy /match remains unchanged. Total e2e p50 ≤2500ms.

### Verdict (Round 1): drifted
> Epic 4 meets the checklist mechanics, but it still drifts from the room-use intent in three places that matter: attribution can be confidently wrong, latency telemetry is semantically wrong for Class A, and concurrent fires can produce noisy or out-of-order Telegrams. The observability is good enough to prove the feature exists, not good enough to annotate one live trigger end-to-end under concurrency or crash conditions.

### Drift Items

**Drift 1 — Attribution could fail "confidently":**
`need_source or "B"` defaulted missing → "They said:"; no validation of malformed values. Real reported speech + paraphrase could produce a confidently wrong header.
- **Impact:** Michael acts on the wrong person in the room (worse than silence).

**Drift 2 — NN11 latency not a coherent budget:**
`total_e2e_ms = time.time() - fired_at` conflated Class A (15-45s listening window) with Class B (1-2s pipeline). One field, two products.
- **Impact:** NN11 p50 ≤2500ms is meaningless across classes; DOGFOOD can't measure performance.

**Drift 3 — Duplicate/out-of-order Telegrams:**
Per-fire pipeline with no dedupe, no ordering. Boardy-boardy repeat could produce duplicate or reversed messages.
- **Impact:** Trust-eroding phone noise; chronology inverts.

**Drift 4 — Observability not joinable under concurrency:**
No `trigger_attempt_id` to correlate `_handle_people_search` with `trigger_match_sent` records. Task crashes emitted a generic `task_crash` without Epic 4 context.
- **Impact:** Can't reconstruct one trigger's path in DOGFOOD annotation.

**Drift 5 — Cold-start silent first-fire miss:**
Warmup is asynchronous; trigger fires before warmup returns hit cold Gemma → silent timeout.
- **Impact:** First meaningful room moment after startup can vanish.

### Per-NN coverage (Round 1)

- **NN3** Attribution: DRIFTED (confidence-wrong header possible)
- **NN4** Confidence gate: ALIGNED (both gates enforced post-3A fix)
- **NN7** Plugin dumb pipe: ALIGNED
- **NN9** Observable origin: ALIGNED with caveat (no joinable id)
- **NN11** Latency budget: DRIFTED (field is not a performance measurement)

**Round 1 Verdict:** DRIFTED

---

## Builder Fix Round 1 — five fixes applied

### Fix 1 — Strict attribution validation
`_run_match_and_send` rejects `need_source` not in `{U,A,B}` before the attribution header is built. Emits `suppressed_reason: "invalid_need_source"` with `need_source_raw` in the log record.

### Fix 2 — `execution_ms` latency split
Added `execution_start_ts` parameter. `_run_distill_task_body` marks `time.time()` right before the distill call — for Class A this is after the listening window closes, for Class B it's effectively fire time. `trigger_match_sent` now logs BOTH:
- `total_e2e_ms = t_done - fired_at` (wall-clock, includes listening window)
- `execution_ms = t_done - execution_start_ts` (NN11 p50 ≤2500ms is measured against this)

### Fix 3 — Dedupe cache (round 1)
New state field `recent_telegram_sends: list[tuple[hash, ts]]` capped at 20 entries. `_is_duplicate_recent_send` + `_record_telegram_send` helpers. Check-and-record around the Telegram send.

### Fix 4 — `trigger_attempt_id`
New `_mint_trigger_attempt_id()` helper. Every fire (including watchdog-closed, preempted, and debug-forced windows) gets a unique id at scheduling time. Threaded through `_run_distill_task → _run_distill_task_body → _run_match_and_send → _handle_people_search` and stamped on every log record including the task-crash fallback.

### Fix 5 — `cold_start_not_ready` suppression
New state flag `warmup_complete: bool` set to True in a `finally:` at the end of `_warm_gemma` (covers success AND failure cases). `_run_distill_task_body` gates distill on the flag and emits `suppressed_reason: "cold_start_not_ready"` before the distill call if warmup hasn't completed.

---

## Round 2 — Re-check: 4 RESOLVED, 1 NOT RESOLVED

### Drift 1 (attribution validation): RESOLVED
> `need_source_raw` is explicitly rejected unless it is exactly `"U"`, `"A"`, or `"B"`, and invalid/missing values now emit `suppressed_reason: "invalid_need_source"` before any attribution header is built.

### Drift 2 (execution_ms latency split): RESOLVED
> The code now logs both `total_e2e_ms` and `execution_ms`, with `execution_start_ts` taken at distill start, so Class A listening-window time is excluded from the NN11 budget field.

### Drift 3 (dedupe cache): **NOT RESOLVED (round 1 fix)**
> This adds only a best-effort duplicate check; `_is_duplicate_recent_send(...)` and `_record_telegram_send(...)` are separate non-atomic operations, and there is still no ordering mechanism, so concurrent/reordered sends remain possible.

### Drift 4 (trigger_attempt_id): RESOLVED
### Drift 5 (cold_start_not_ready): RESOLVED

---

## Builder Fix Round 2 — asyncio.Lock serialized critical section

Added `state.telegram_send_lock: asyncio.Lock` (lazy-initialized on first acquire). `_run_match_and_send` now wraps `check → reserve → send` in `async with state.telegram_send_lock:` so the entire critical section is serialized across concurrent fires.

---

## Round 3 — Re-check: still NOT RESOLVED

### Drift 3 (dedupe cache): **NOT RESOLVED (round 2 fix)**
> From the provided snippet, the lock serializes `check → reserve → send`, but `_rollback_telegram_reservation(...)` runs after lock release, so a waiting same-content coroutine can still observe the stale reservation and be suppressed after a failed send.

Correct observation. The sequence was:
1. A: lock → check empty → reserve → await send → FAIL → release lock
2. B (waiting): lock → check cache → sees A's stale reservation → SUPPRESS
3. A (after release): `_rollback_telegram_reservation()` — too late

---

## Builder Fix Round 3 — rollback inside lock

Moved `_rollback_telegram_reservation` INSIDE the `async with` block so the failed reservation is cleared BEFORE the lock releases. A `duplicate_suppressed: bool` flag carries the dedupe decision out of the lock so post-lock logging is fast.

Added exception-safe rollback: wrapped the `await send_message(...)` in try/except so a raise inside telegram_client (theoretically possible even though it wraps httpx in its own try) also rolls back before re-raising. Idempotent rollback (list filter by hash) is safe to call twice.

**Builder-verified (integration test against real asyncio concurrency):**
- Mock `send_message` returns `{ok: False}` on first call, `{ok: True}` on second
- Coroutine A fires; 20ms later coroutine B fires with identical content
- **Result:** `fails == 1` (A), `sends == 1` (B), `dups == 0` (B did NOT see stale reservation), `actual_telegrams == 1`
- B correctly retried after A's rollback

Also verified with a raise-based mock: `send_message` raises `RuntimeError` → rollback in except → cache cleared → `telegram_fail` logged with `reason: "send_raised"`.

---

## Round 4 — Re-check Verdict (GPT-5.4)

### Drift 3 (rollback inside lock): RESOLVED
> From the shown round-3 control flow, `_rollback_telegram_reservation(...)` executes before `state.telegram_send_lock` is released, so a waiting same-content coroutine cannot re-run `_is_duplicate_recent_send(...)` until after the stale reservation has been cleared.

### Overall: ✅ **aligned**

> Strict caveat: this resolves the specific round-2 race as described. A separate residual risk would exist only if `send_message(...)` can raise and bypass the explicit `if not send_outcome.get("ok")` rollback path.

The builder closed the caveat too by wrapping `await send_message(...)` in try/except with rollback in both the general Exception path and the CancelledError path. Verified by mocking `send_message` to raise RuntimeError and asserting the dedupe cache is empty post-raise.

---

## Final Per-NN coverage

- **NN3** Attribution: ALIGNED — strict `need_source` validation before header build
- **NN4** Confidence gate: ALIGNED — both floors enforced, both logged on success
- **NN7** Plugin dumb pipe: ALIGNED — no plugin-side code touched
- **NN9** Observable origin: ALIGNED — `origin: "trigger"` on every trigger record, `legacy_match` default on legacy callers, `trigger_attempt_id` joins records across stages
- **NN11** Latency budget: ALIGNED — `execution_ms` is the measured budget field; warmup gate prevents cold-start outliers

## Notes

- **GPT-5.4 required 4 rounds for Epic 4** (vs 2-3 for earlier epics). Drift 3 alone took 3 rounds because each fix revealed a subtler concurrency bug: (1) non-atomic check-and-record; (2) lock fixed the atomicity but rollback was outside the lock; (3) moved rollback inside lock but `send_message` could theoretically raise and bypass rollback. Each iteration was a legitimate refinement, not the reviewer moving goalposts.

- **The dedupe cache is session-local in-memory.** A sidecar restart clears it, so the "first fire after restart" can't be deduped against a pre-restart send. This is intentional: persistent dedupe would require a file-backed cache, and the dedupe window is only 10s anyway.

- **The asyncio.Lock pattern means Telegram sends are globally serialized within a session.** Under burst fires (3+ boardy-boardy within 2s), the 3rd fire queues behind the 2nd, adding ~300ms latency. This is acceptable trade-off for ordering + dedupe correctness. If DOGFOOD shows this is a problem, a per-content-hash finer-grained lock could replace it, but the current simple global lock is cheapest and correct.

- **`cold_start_not_ready` as a flag vs a gate**: the fix emits a suppression record instead of blocking `/segment` acceptance at the network layer. This is deliberate — we want the lifecycle miss to be visible and countable in DOGFOOD rather than hidden by a 503. A future change can promote this to a hard gate if DOGFOOD annotation shows it's worth the cost.

## Token usage

- Round 1: 27,687 tokens
- Round 2: 14,440 tokens
- Round 3: 26,066 tokens
- Round 4: 25,905 tokens
- **Total: ~94,100 tokens**

## Test coverage

- 8 unit tests on `_run_match_and_send` covering: low_confidence, empty_query, invalid_need_source, low_match_score, explicit score gate, happy path with all fields, need_source=U, need_source=A/B
- 4 concurrency tests: concurrent identical dedupe, concurrent different fires, rollback-visible-to-waiting-coroutine, exception-safe rollback on send_message raise
- All 12 tests passing
