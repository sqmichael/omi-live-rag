# DOGFOOD Session 001 — Annotation Template

**Date:** TBD
**Wearer:** Michael
**Duration:** target ≥30 minutes
**Location / context:** TBD
**Sidecar version:** `git rev-parse HEAD` at session start
**triggers.yaml snapshot:** `docs/dogfood/session-001-triggers.yaml` (copy before session)
**latency.jsonl window:** session_id = `YYYYMMDDTHHMMSS-NNNN` (auto-minted on first segment)

---

## Pre-session checklist (run before the conversation)

- [ ] Sidecar running on media server (`systemctl --user status omi-rag-sidecar`)
- [ ] `OMI_DEBUG_ENDPOINTS=false` (DOGFOOD should NOT expose debug routes)
- [ ] `OMI_TELEGRAM_BOT_TOKEN` and `OMI_TELEGRAM_CHAT_ID` set in sidecar env, verified by sending a test message via `curl`
- [ ] Test Telegram: `curl -X POST https://api.telegram.org/bot$TOKEN/sendMessage -d chat_id=$CHAT_ID -d text="DOGFOOD test"` — confirm arrival on phone
- [ ] Omi plugin pointed at sidecar (`https://<tailnet-host>/segment`)
- [ ] BGE + people FAISS + Zilliz all loaded (`curl -s http://127.0.0.1:8042/health | jq`)
- [ ] Gemma warmed up (wait for `Gemma warmup phase complete` in sidecar log)
- [ ] `triggers.yaml` snapshot copied to `docs/dogfood/session-001-triggers.yaml`
- [ ] Note the current max line number of `logs/latency.jsonl` so we can grep just this session's records afterwards

---

## During session

Wear Omi normally. Say trigger phrases as they naturally come up in conversation:
- "so what do you do", "what are you working on now", "tell me about yourself", etc. (Class A)
- "boardy boardy", "what's up what's up" (Class B — direct invocation)

Watch phone for Telegram arrivals. Note whether each arrives within ~3 seconds of speaking.

---

## Post-session extraction

1. Grep the session's records from `logs/latency.jsonl`:
   ```bash
   grep '"session_id":"<YYYYMMDDTHHMMSS-NNNN>"' ~/omi-live-rag/logs/latency.jsonl > session-001.jsonl
   ```
2. Count each event type:
   ```bash
   jq -r '.event' session-001.jsonl | sort | uniq -c
   ```
3. Extract just the `trigger_fire` and `trigger_match_sent` records in order:
   ```bash
   jq -c 'select(.event == "trigger_fire" or .event == "trigger_match_sent" or .event == "suppressed" or .event == "telegram_fail")' session-001.jsonl
   ```

---

## Annotation table

For EACH `trigger_fire` and `trigger_match_sent` event, fill in one row. The
columns below match US-014 AC field names exactly: `session_id, timestamp,
trigger_phrase, need_source, need_summary, distill_confidence, match_score,
total_latency_ms, send_status` — plus Michael's `would-forward` judgment,
which is the core evidence for the Done Means sentence.

| # | session_id | timestamp | trigger_class | trigger_phrase | matched_text | need_source | need_summary | distill_confidence | match_score | distill_latency_ms | match_latency_ms | total_latency_ms (total_e2e_ms) | execution_ms | send_status (event) | telegram_message_id | **would-forward?** | notes |
|---|-----------|-----------|---------------|----------------|--------------|-------------|--------------|---------------------|-------------|---------------------|------------------|----------------------------------|--------------|---------------------|---------------------|--------------------|-------|
| 1 |           |           |               |                |              |             |              |                     |             |                     |                  |                                  |              |                     |                     | would-forward / would-not-forward |        |
| 2 |           |           |               |                |              |             |              |                     |             |                     |                  |                                  |              |                     |                     |                    |        |
| … |           |           |               |                |              |             |              |                     |             |                     |                  |                                  |              |                     |                     |                    |        |

**Field sourcing (jq queries):**
- `session_id`, `timestamp (ts)`, `trigger_class (class)`, `trigger_phrase (phrase)`,
  `matched_text`, `fuzzy_score` → from the `trigger_fire` record for this fire
- `need_source`, `need_summary`, `match_query`, `distill_confidence`,
  `distill_latency_ms`, `match_score`, `total_e2e_ms`, `execution_ms`,
  `telegram_message_id`, `telegram_latency_ms` → from the `trigger_match_sent`
  record with the matching `trigger_attempt_id`
- `send_status` = the record's `event` field: `trigger_match_sent` (success),
  `telegram_fail`, `suppressed` (with suppressed_reason), etc.

**would-forward rate =** `#(would-forward) / #(trigger_match_sent)`

Target per Done Means: **≥ 80%**.

**Note on latency metrics:** `total_latency_ms` in the US-014 AC corresponds to
`total_e2e_ms` in the latency.jsonl record (wall-clock from trigger fire to
Telegram sent, which for Class A includes the 15-45s listening window).
`execution_ms` is the NN11 p50 ≤2500ms budget metric (distill → match →
Telegram only, excluding the listening window). Record BOTH fields — they
measure different things and matter in different ways during DOGFOOD tuning.

---

## Missed triggers

Cases where Michael said a trigger phrase that SHOULD have fired but didn't. Check
`latency.jsonl` for a corresponding `blocklist_suppressed`, `substantial_portion_suppressed`,
`cooldown_suppressed`, or `cold_start_not_ready` record at that timestamp — if none, it's
a true missed trigger (detector miss).

| # | ts | what was said | why it should have fired | what the log shows (if anything) |
|---|----|---------------|--------------------------|----------------------------------|

---

## Suppressions (silent gates)

Non-fires that DID make it into the detector but were filtered out. Good suppressions
(reported speech, low confidence on a rhetorical question) are a feature — bad
suppressions (a real need filtered by a too-high confidence floor) are tuning signal.

| # | ts | suppressed_reason | phrase | need_summary (if any) | correct? | notes |
|---|----|-------------------|--------|------------------------|----------|-------|

---

## Latency sample

From `trigger_match_sent` records, list the `execution_ms` values (not `total_e2e_ms` —
that field includes the Class A listening window and is not the NN11 budget metric):

```
fire 1: execution_ms = ?
fire 2: execution_ms = ?
...
```

- **p50** = ? ms  → NN11 target ≤ 2500ms
- **p95** = ? ms  → NN11 target ≤ 4000ms
- **max** = ? ms

---

## Session summary

**Total segments posted:** ?
**Total fires:** ?
**Class A fires:** ?
**Class B fires:** ?
**Total match sent (reached Telegram successfully):** ?
**Would-forward rate:** ? / ? = ?%
**Missed triggers:** ?

## Observations

(Free text — what felt good, what felt bad, what needs tuning in `triggers.yaml`
for session 002.)

## Adjustments for session 002

- `settings.confidence_floor`: keep at 0.55 / raise to X / lower to X
- `settings.fuzzy_threshold`: keep at 85 / raise / lower
- `settings.listening_window_silence_s`: keep at 4 / adjust
- New trigger phrase to add / remove:
- New reported-speech blocklist term:

---

## Attached evidence for the judge

- `docs/dogfood/session-001.jsonl` — the grep'd slice of latency.jsonl for this session
- `docs/dogfood/session-001-triggers.yaml` — the config in effect during the session
- `docs/dogfood/session-001-annotated.md` — this file, filled in
- Judge invocation: `codex-exec -m gpt-5.2 "..."` (see judge-packet-triggers.md)
