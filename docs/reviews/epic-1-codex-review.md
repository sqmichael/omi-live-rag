# Epic 1 Codex Review (GPT-5.2)

**Date:** 2026-04-08
**Reviewer:** GPT-5.2 via `codex exec -m gpt-5.2-codex`
**Session:** 019d6da1-59f7-7862-9cac-d6aef9f0939a
**Builder:** Claude Opus 4.6 (1M context)
**Scope:** Epic 1 — US-001, US-002, US-003 + non-negotiables 7, 8, 9
**Final verdict:** ✅ **GO** (after one fix round)

---

## Round 1 — Initial Review (NO-GO, 3 blockers)

### Summary
Core buffering and hot-reload mostly in place, but US-001 had two gaps: segments not stamped with `session_id`, malformed `/segment` payloads didn't log or return the required 400. Session IDs were also not included in log records.

### Per-file findings

#### sidecar/main.py
- **Finding 1 [BLOCKER]:** Segments appended without `session_id` stamp, violating US-001.
  - Suggested fix: include `session_id` on each buffer entry.
- **Finding 2 [BLOCKER]:** Malformed payloads returned FastAPI's default 422, not 400, and were not logged. AC requires error logging and 400.
  - Suggested fix: add manual body parsing with `RequestValidationError` handling.
- **Finding 3 [BLOCKER]:** Session ID not included in log records.
  - Suggested fix: add a per-segment log with `session_id` or a logger adapter.
- **Finding 4 [non-blocker]:** `_maybe_reset_session` does not clear cooldown/listening-window state (not yet implemented — future Epic 2/3 placeholder).

#### plugin/src/index.js — no findings
#### config/triggers.yaml — no findings
#### sidecar/pyproject.toml — no findings

#### scripts/smoke_test_segment.py
- **Finding 1 [non-blocker]:** Malformed payload test allowed 422, masking the AC requirement for 400.
  - Suggested fix: assert 400 specifically.

### Acceptance criteria coverage (Round 1)

| Story | AC | Status |
|---|---|---|
| US-001 | buffer append + session_id stamp | FAIL |
| US-001 | 120s eviction | PASS |
| US-001 | restart clears buffer | PASS |
| US-001 | malformed payload logs error, 400 | FAIL |
| US-001 | >300s idle resets + new session_id | PASS (partial) |
| US-001 | session_id included in log records | FAIL |
| US-002 | load config on start | PASS |
| US-002 | hot reload within 30s on mtime | PASS |
| US-002 | malformed YAML keeps old config + warns | PASS |
| US-002 | new config used after reload | PASS |
| US-003 | plugin forwards segments to /segment | PASS |
| US-003 | sidecar unreachable => still 200 | PASS |
| US-003 | remove /match + Telegram send | PASS |
| US-003 | sidecar owns delivery/env | PASS |

### Non-negotiable verdict (Round 1)

- **NN7** (plugin dumb pipe): PASS — no `/match` or Telegram in plugin
- **NN8** (hot-reloadable config): PASS — mtime poller + atomic replace
- **NN9** (observable, Epic 1 scope): PASS with caveat — config/session events logged, but session_id not embedded in per-session records (also Blocker 3)

**Round 1 Verdict:** NO-GO

---

## Builder Fix Round

Applied 3 fixes in a single commit-less iteration:

1. **`sidecar/main.py:25-26`** — imported `Request` from fastapi and `ValidationError` from pydantic
2. **`sidecar/main.py` `ingest_segment`** — rewrote endpoint to:
   - Accept `Request` instead of a typed `SegmentRequest` parameter
   - Manually parse `await request.json()`, catching `JSONDecodeError` → log + 400
   - Type-check `raw` is a dict → log + 400
   - Validate via `SegmentRequest.model_validate(raw)`, catching `ValidationError` → log + 400
   - Include `"session_id": state.session_id` in every buffer entry
   - Emit `log.info("segment session=%s is_user=%s buffer_size=%d text_len=%d", ...)` on every accepted segment so the `session_id` is recorded per-request
3. **`scripts/smoke_test_segment.py`** — tightened malformed payload assertion from `in (400, 422)` to strict `== 400`

---

## Round 2 — Re-review Verdict (GPT-5.2)

### Blocker 1 (session_id stamp on buffer): RESOLVED
> `state.rolling_buffer.append(...)` now includes `"session_id": state.session_id`.

### Blocker 2 (400 + log on malformed body): RESOLVED
> Manual parse + validation now `log.warning(...)` and raises `HTTPException(status_code=400, ...)` for JSON decode, non-object, and validation errors.

### Blocker 3 (session_id in log records): RESOLVED
> Per-segment log line includes `state.session_id` in `log.info("segment session=%s ...")`.

### Overall: ✅ **GO**

---

## Non-blockers carried forward

These are recorded for a future polish pass — they do not block Epic 2:

1. `_maybe_reset_session` should also clear cooldown state (Epic 2) and active listening window state (Epic 3) when those fields exist. A placeholder comment in that function would make this explicit.

---

## Token usage
- Round 1: 24,165 tokens
- Round 2: 1,493 tokens
- **Total: 25,658 tokens**
