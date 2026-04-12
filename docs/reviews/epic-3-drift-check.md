# Epic 3 Implementation-Drift Check (GPT-5.4)

**Date:** 2026-04-09
**Judge:** GPT-5.4 via `codex exec -m gpt-5.4`
**Builder:** Claude Opus 4.6 (1M context)
**Scope:** Epic 3 — US-007, US-008, US-009 + non-negotiables 1, 9, 11
**Final verdict:** ✅ **aligned** (after two fix rounds)

---

## Round 1 — Initial Drift Check: DRIFTED (5 items)

### Done Means (Epic 3 slice, per judge)
When a Class A trigger fires, a listening window opens, non-user segments accumulate, and the window closes on silence+content OR hard cap OR new-Class-A preempt. When Class B fires, buffer is snapshotted immediately. Gemma distills the content into `{match_query, need_source, need_summary, domain_signals, confidence}` with fence stripping, one retry, 2.0s timeout. Every outcome is logged to latency.jsonl with enough fields for DOGFOOD annotation. Fire-and-forget so /segment returns fast.

### Verdict: drifted
> The scaffolding matches the Epic 3 checklist, but it still misses live-session intent in a few places that matter in DOGFOOD. The main drift is that answer-boundary timing is being inferred from segment arrival mechanics, not from the conversational state Michael actually cares about, and the resulting failures are not observable enough to annotate cleanly.

### Matched Intent (Round 1)
- No double-distill on natural-close + new Class A fire (helper clears state.active_window before fire loop)
- Pre-trigger snapshot isolation via `[dict(seg) for seg ...]` is correct for flat segment shapes
- Distill mechanics (fire-and-forget, fence strip, one retry, 2.0s timeout) match the intended design
- session_id is captured as a task parameter, not looked up at close time — safe across session resets

### Drift Items

**Drift 1 — A stale window can be revived by the next non-user segment:**
`/segment` appended non-user segments into `state.active_window` BEFORE checking whether the window should already have closed on silence. If the prior answer crossed the 4s silence threshold just before the watchdog's next 1s tick, the next speaker segment got merged into the old window and reset `last_nonuser_segment_at`.
- **Impact:** A completed answer can absorb a follow-up thought or a new turn, making the distill context too broad.

**Drift 2 — The 8s content gate measures callback spacing, not content duration:**
`content_duration = last - first` only measured wall-clock span between segment arrivals. A 10-second uninterrupted answer delivered as ONE STT segment looked like 0s of span; two tiny 1-second segments spread 9s apart looked like 9s.
- **Impact:** Early-close fires on the wrong signal, depending on STT chunking rather than actual speech content.

**Drift 3 — Empty Class A windows still distill:**
A Class A trigger that opened a window where the other person never answered still called distill at the 45s hard cap, with `listening_window_segments=[]` and only the pre-trigger buffer.
- **Impact:** Silence-by-default violated — the system would manufacture a match query from Michael's own question.

**Drift 4 — Background distill failures can disappear:**
`asyncio.create_task(_run_distill_task(...))` had no wrapper. If `_run_distill_task` itself raised (not caught by `distill()`'s own try/except), the task died without a structured latency.jsonl record.
- **Impact:** Real failures missing from DOGFOOD telemetry; observability hole.

**Drift 5 — Listening-window telemetry too thin for DOGFOOD annotation:**
The distill log record had the distill result but no window lifecycle: no `close_reason`, `duration_s`, `accumulated_count`, `closed_at`.
- **Impact:** No way to tell from latency.jsonl whether the window closed on silence, hard cap, or preemption, or correlate "felt wrong in the room" against content volume.

### Per-NN coverage (Round 1)
- **NN1** Silence by default: DRIFTED (empty-window distill violates)
- **NN9** Observable: DRIFTED (task crashes + thin telemetry)
- **NN11** Latency budget: ALIGNED (fire-and-forget + 2.0s timeout correct)

**Round 1 Verdict:** DRIFTED

---

## Builder Fix Round 1

### Fix 1 — Close-check BEFORE accumulate (`sidecar/main.py` `/segment`)
Swapped the order in `/segment`: `_listening_window_should_close(now)` now runs BEFORE the non-user accumulation block. If the window was already past the silence threshold when this segment arrives, it closes first; the incoming segment then has no active window to revive.

### Fix 2 — Char-based content proxy (`_listening_window_should_close`)
Replaced `content_duration = last - first` with `total_chars / _CHARS_PER_SECOND_PROXY` where `_CHARS_PER_SECOND_PROXY = 15.0` (conversational English rate). This is invariant to STT chunking: a 150-char single segment reads as 10s content; a 30-char two-segment stretch across 9s reads as 2s content.

Added a docstring comment explaining the tradeoff so a future refactor doesn't "clean up" the char-count proxy without realizing it's load-bearing.

### Fix 3 — Skip distill on empty Class A windows
In `_run_distill_task_body`, if `trigger_class == "A"` and `window_meta["accumulated_count"] == 0`, emit a structured `window_empty_no_distill` event to latency.jsonl and return without calling distill. Preserves silence-by-default.

### Fix 4 — Top-level try/except wrapper
Refactored `_run_distill_task` into an outer wrapper and an inner `_run_distill_task_body`. The wrapper catches any exception from the body and emits a fallback `distill_failed` record with `reason: "task_crash"` and `reason_detail` carrying the exception type + message.

### Fix 5 — Window lifecycle fields in log records
Added `window_meta` parameter to `_run_distill_task` carrying `{close_reason, closed_at, duration_s, accumulated_count}`. `base_record` now includes these four fields when `window_meta is not None`. Added `_window_meta_from_snapshot(snapshot)` helper and updated all four distill-scheduling callsites (watchdog, /segment pre-detection close, /segment Class A preempt, /debug/close-listening-window) to pass it. Class B fires pass `None` since they have no window.

**Round 1 fix verification (unit tests, all passing):**
- Char-based proxy tests: 140 chars = 9.3s proxy closes; single 180-char segment closes; two 15-char segments 9s apart no close; hard cap still fires on empty
- `_window_meta_from_snapshot` extracts exactly the 4 lifecycle fields

---

## Round 2 — Re-check: DRIFTED on 2 items still

GPT-5.4 accepted Drifts 1, 2, 3 as resolved but found Drifts 4 and 5 incompletely fixed:

### Drift 4 — NOT RESOLVED (Round 2)
> "The wrapper catches task crashes, but its fallback still writes via `log_latency(...)`; if `log_latency` is the failing dependency, you can still lose the latency.jsonl record the fix claims to guarantee."

Correct observation: `log_latency()` in `sidecar/main.py` has its own `try/except` that silently swallows IO errors. Routing the task-crash fallback through it means a disk-full / permission-error scenario (the exact condition that might have crashed the task) still loses the record.

### Drift 5 — NOT RESOLVED (Round 2)
> "`base_record` carries the four lifecycle fields inside `_run_distill_task_body()`, but the outer wrapper's `distill_failed` task-crash fallback record omits `close_reason`, `closed_at`, `duration_s`, and `accumulated_count`."

Correct observation: The fallback record lived in the outer wrapper and didn't touch `base_record`, so the window_meta fields were absent.

---

## Builder Fix Round 2

### Fix 4b — Direct file write bypassing log_latency

In the task-crash fallback, replaced `log_latency(fallback_record)` with a direct `open(LOG_PATH, "a"); f.write(json.dumps(fallback_record) + "\n")` call. Since `log_latency` can silently swallow IO errors, bypassing it gives us one more attempt at getting the record on disk. If the direct write also fails, `log.exception()` earlier in the wrapper has already written the trace to stderr/systemd — that's the final signal.

### Fix 5b — window_meta in fallback record

The outer wrapper now constructs `fallback_record` dict inline and, when `window_meta is not None`, merges `close_reason`, `closed_at`, `duration_s`, `accumulated_count` into it. Class B path (`window_meta=None`) omits these fields as expected.

**Round 2 fix verification (integration test):**
- Mock `_run_distill_task_body` to raise `RuntimeError("simulated crash")`
- Mock `log_latency` to ALSO raise `IOError("disk full")` (tests the exact scenario)
- Point `LOG_PATH` at a temp file
- Call the wrapper with Class A window_meta
- Verify temp file contains one record with all 13 expected fields including all four lifecycle fields
- Verify Class B path (window_meta=None) writes a record without the lifecycle fields

All assertions pass.

---

## Round 3 — Re-check Verdict (GPT-5.4)

### Drift 1 (stale window revival on new segment): RESOLVED
> `_listening_window_should_close(now)` now runs before accumulation, and accumulation is gated on `state.active_window is not None`, so a boundary-arriving non-user segment cannot refresh a window that should already have closed.

### Drift 2 (span vs char-based content): RESOLVED
> `_listening_window_should_close()` no longer uses `last_nonuser_segment_at - first_nonuser_segment_at`; it uses `total_chars / _CHARS_PER_SECOND_PROXY`, which removes the chunking-dependent span bug.

### Drift 3 (empty window no distill): RESOLVED
> `_run_distill_task_body()` explicitly returns early for Class A windows with `accumulated_count == 0`, logging `window_empty_no_distill` instead of calling distill.

### Drift 4 (task crash fallback bypasses log_latency): RESOLVED
> The fallback path no longer calls `log_latency(...)`; it writes `json.dumps(fallback_record) + "\n"` directly via `open(LOG_PATH, "a")`, so a broken `log_latency` is no longer on the write path.

### Drift 5 (window lifecycle fields in fallback record): RESOLVED
> The wrapper now copies `close_reason`, `closed_at`, `duration_s`, and `accumulated_count` from `window_meta` into `fallback_record` when `window_meta is not None`, and omits them when it is `None`.

### Overall: ✅ **aligned**

---

## Notes

- **GPT-5.4 once again caught what GPT-5.2 missed.** The code review (Checkpoint 3A) verified the AC checklist on paper and caught 2 real blockers (watchdog task + log field name) plus a retry-budget non-blocker. The drift check (Checkpoint 3B) found 5 orthogonal product-fit failures: a boundary race between watchdog and /segment, STT-chunking sensitivity in the content gate, a silent empty-window distill path, a swallowed task-crash path, and thin telemetry. And on the re-check it rejected the partial fix for Drifts 4 and 5, forcing a tighter implementation that bypasses `log_latency`'s own silent error handling.

- **The `log_latency` silent-swallow behavior is intentional for the normal path** — we don't want a disk-full error to crash /segment — but it's exactly what makes it unsuitable as the fallback path for a task that ALREADY crashed. The fix (direct `open().write()`) is a narrow exception for the outer wrapper only; the normal path still uses `log_latency` and inherits its silent-swallow semantics.

- **Char-based content proxy is a tradeoff, not a perfect measure.** 15 chars/second is an English conversational rate; a fast talker or a non-English speaker will diverge. The 45s hard cap bounds the blast radius. If DOGFOOD shows the early-close firing systematically wrong, the rate is a single constant to tune, not an architecture change.

- **The empty-window-no-distill path emits a new `window_empty_no_distill` event.** Future consumers (Epic 5 DOGFOOD annotator) need to treat this as a non-match event, separate from fires and suppressions. Documented in the `_run_distill_task_body` docstring.

## Token usage
- Round 1: ~7,800 tokens (GPT-5.4)
- Round 2: ~15,400 tokens (GPT-5.4)
- Round 3: ~12,300 tokens (GPT-5.4)
- **Total: ~35,500 tokens**
