# Epic 5 Codex Review (GPT-5.2)

**Date:** 2026-04-09
**Reviewer:** GPT-5.2 via `codex exec -m gpt-5.2-codex`
**Builder:** Claude Opus 4.6 (1M context)
**Scope:** Epic 5 — US-013 (replay harness) + US-014 (DOGFOOD annotation scaffolding) + non-negotiables 9, 11 + required evidence items
**Final verdict:** ✅ **GO** (after one fix round)

---

## Round 1 — Initial Review (NO-GO, 5 blockers + 3 non-blockers)

### Summary
Replay harness scaffolding was in place, but the verification function used the wrong NN11 metric (distill_latency_ms instead of execution_ms), treated non-trigger validation as a warning instead of a hard fail, missed required fields, had an unexpanded `~` in the default log path, and the annotation template didn't match US-014 AC field names. Debug endpoint errors were ignored silently.

### Per-file findings

#### scripts/replay_transcript.py

- **Finding 1 [BLOCKER]:** Latency metric for NN11 was `distill_latency_ms` from `distill_success` records. NN11 explicitly budgets execution_ms (distill→match→telegram) from `trigger_match_sent` records, per Epic 4 drift 2 split. Using the wrong field would green-light runs that violate NN11.
  - Fix: Compute p50/p95/max from `execution_ms` on `trigger_match_sent` records. Default budgets 2500/4000/7000, CLI-overridable.

- **Finding 2 [BLOCKER]:** US-013 AC requires per-fire records to include distill latency, match latency, total latency, and send status. Original script only checked 4 fields on trigger_fire records and never validated the downstream trigger_match_sent fields.
  - Fix: Add `fuzzy_score` to the trigger_fire required-fields tuple. Add a separate trigger_match_sent field check for distill_latency_ms, match_score, total_e2e_ms, execution_ms, telegram_latency_ms, and telegram_message_id.

- **Finding 3 [BLOCKER]:** Non-trigger verification was a warning instead of a hard fail. Original script warned if blocklist_suppressed count was low; the AC says "the embedded non-triggers do NOT fire (reported-speech blocklist verified)" — this MUST be enforced. Also, the script only counted fires, not which phrases fired — so a wrong trigger firing could still pass.
  - Fix: Hard-fail when `len(blocklist_suppressed) < expected_non_fire_blocklist_hits`. Add phrase-set validation comparing `{(class, phrase) for f in fires}` against `EXPECTED_PHRASES_DEFAULT = {("A","what do you do"), ("A","what are you working on now"), ("A","tell me about yourself"), ("B","boardy boardy"), ("B","what's up what's up")}`.

- **Finding 4 [BLOCKER]:** `LATENCY_LOG_PATH` default was `"~/omi-live-rag/logs/latency.jsonl"` without expansion, so `os.path.exists` returned False in a fresh shell where `OMI_LOG_PATH` wasn't set.
  - Fix: Wrap the env-provided value in `os.path.expanduser(os.path.expandvars(...))`.

- **Finding 5 [BLOCKER]:** Annotation template columns didn't match US-014 AC field names (`session_id`, `total_latency_ms`, `send_status`). Missing those columns risks judge confusion.
  - Fix: Rename columns to match AC exactly. Add explicit field-sourcing jq examples. Add a note explaining the Epic 4 drift 2 distinction between `total_latency_ms (total_e2e_ms)` and `execution_ms`.

- **Finding 6 [non-blocker]:** 4-second drain window was too tight — with 5 fires and up to 2s distill + 1s match + 300ms Telegram per fire, late events could be missed.
  - Fix: Replace fixed sleep with a polling loop that checks every 500ms until both (a) at least `expected_fires` trigger_fire events present AND (b) total event count stable for two consecutive 500ms checks. Default timeout 15s, CLI-overridable.

- **Finding 7 [non-blocker]:** Debug endpoint errors were swallowed — a reset_cooldowns or close_window 404 (when `OMI_DEBUG_ENDPOINTS` is off) would proceed silently and cause cooldown masking in subsequent segments.
  - Fix: Hard-raise RuntimeError with a clear message directing the user to set `OMI_DEBUG_ENDPOINTS=true`. Verified via dry-run against no sidecar: "RuntimeError: close_window at line 5 failed: ... Check that OMI_DEBUG_ENDPOINTS=true is set on the sidecar."

- **Finding 8 [non-blocker]:** No session scoping — the script scans the entire latency.jsonl using `start_count` as the diff point. For shared sidecars this could be polluted by concurrent sessions.
  - Deferred: Acceptable for local single-run smoke test use. The annotation template instructs Michael to `grep '"session_id":"<id>"'` when extracting the DOGFOOD session slice.

### Acceptance criteria coverage (Round 1)

| Story | AC | Status |
|---|---|---|
| US-013 | fixture has >=5 triggers + >=2 non-triggers | FAIL (unverifiable — fixture not inlined in review prompt) |
| US-013 | replay posts at original cadence | PASS |
| US-013 | exactly 5 fires verified | FAIL (no phrase-identity check) |
| US-013 | non-triggers do NOT fire | FAIL (warning, not hard-fail) |
| US-013 | fire records have complete fields | FAIL (missing fuzzy_score + downstream fields) |
| US-013 | p50 ≤ 4500ms verified | FAIL (wrong metric + wrong budget) |
| US-014 | annotation template actionable | FAIL (missing AC-named columns) |
| US-014 | evidence attachments listed | PASS |

### Non-negotiable verdict (Round 1)

- **NN9** Observable (fire + send fields): FAIL
- **NN11** Latency budget: FAIL (wrong metric)

**Round 1 Verdict:** NO-GO

---

## Builder Fix Round

All 5 blockers + non-blockers 6 and 7 fixed. Non-blocker 8 (session scoping) deferred with annotation template instructions.

**Fix 1** — Replaced `distill_latency_ms` with `execution_ms` for NN11 budget. Default 2500/4000/7000 ms aligned with judge packet NN11. Added `--p50-budget-ms`, `--p95-budget-ms`, `--p-hard-cap-ms` CLI flags for override.

**Fix 2** — Added `fuzzy_score` to trigger_fire required fields. New trigger_match_sent required-field check: `distill_latency_ms, match_score, total_e2e_ms, execution_ms, telegram_latency_ms, telegram_message_id`. All produce hard FAIL if missing.

**Fix 3** — Hard-fail when `len(blocklist_supp) < expected_non_fire_blocklist_hits` (default 1). New `EXPECTED_PHRASES_DEFAULT` set, validated as order-agnostic set-membership against the 5 fires. Mismatches print both `missing_from_fired` and `extra_fired` for clarity. `--skip-phrase-validation` CLI flag for custom fixtures.

**Fix 4** — `LATENCY_LOG_PATH = os.path.expanduser(os.path.expandvars(os.environ.get("OMI_LOG_PATH", "~/omi-live-rag/logs/latency.jsonl")))`. Verified default resolves in a fresh shell.

**Fix 5** — Annotation template rewritten with explicit US-014 AC column names: `session_id, timestamp, trigger_class, trigger_phrase, matched_text, need_source, need_summary, distill_confidence, match_score, distill_latency_ms, match_latency_ms, total_latency_ms (total_e2e_ms), execution_ms, send_status (event), telegram_message_id, would-forward?, notes`. Added jq sourcing examples and a note distinguishing `total_latency_ms` from `execution_ms` (Epic 4 drift 2).

**Fix 6** — Polling drain loop: checks every 500ms until both conditions met, default 15s timeout, `--drain-timeout-s` flag.

**Fix 7** — RuntimeError on debug endpoint HTTP/URL errors with actionable message. Verified dry-run.

---

## Round 2 — Re-review Verdict (GPT-5.2)

### Blocker 1 (execution_ms NN11 metric): RESOLVED
### Blocker 2 (complete field validation): RESOLVED
### Blocker 3 (hard-fail non-trigger + phrase set): RESOLVED
### Blocker 4 (LATENCY_LOG_PATH expansion): RESOLVED
### Blocker 5 (template AC field names): RESOLVED
### Non-blocker 6 (polling drain): RESOLVED
### Non-blocker 7 (debug endpoint hard-fail): RESOLVED

### Overall: ✅ **GO**

---

## Notes

- **GPT-5.2 initially refused round 2 verification** because the prompt didn't include enough verbatim code — it asked for "the exact current code" rather than accepting builder summaries. Second attempt pasted the full `verify_expectations` function, `LATENCY_LOG_PATH` definition, debug endpoint handlers, and template annotation table section verbatim. Verdict came back clean. Lesson for future checkpoint re-reviews: when the round-1 prompt was already detailed, include even more verbatim code in the re-review rather than describing the changes.

- **US-014 (real DOGFOOD session) is a human task** — Michael wears Omi for 30+ min, fills in the annotation template, produces the evidence for the final judge. Epic 5 BUILD produced the scaffolding (replay harness + fixture + template + triggers.yaml snapshot) only. The actual DOGFOOD run happens after the implementation-drift check.

## Token usage

- Round 1: 9,483 tokens
- Round 2 attempt 1 (insufficient code inlined): 2,841 tokens
- Round 2 attempt 2 (verbatim code inlined): 3,722 tokens
- **Total: 16,046 tokens**
