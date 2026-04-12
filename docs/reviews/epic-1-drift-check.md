# Epic 1 Implementation-Drift Check (GPT-5.4)

**Date:** 2026-04-08
**Judge:** GPT-5.4 via `codex exec -m gpt-5.4` (different model from the Claude Opus builder)
**Method source:** `~/reference/libraries/superpowers-methods/implementation-drift.md`
**Frozen target:** `docs/planning/judge-packet-triggers.md`
**Scope:** Epic 1 — US-001, US-002, US-003 + non-negotiables 7, 8, 9
**Final verdict:** ✅ **aligned** (after one fix round)

---

## Round 1 — Initial Drift Check: drifted

### Done Means (Epic 1 slice, per judge)
Omi segments flow into sidecar `/segment`, stay in a hot-reload-configured 120-second in-memory conversation buffer with session boundaries, and the plugin acts only as a segment forwarder without matching or Telegram behavior.

### Verdict: drifted

### Matched Intent
- `plugin/src/index.js` is a true dumb pipe: forwards per-segment payloads to `/segment`, preserves `text`/`is_user`/`speaker`, still responds 200 to Omi on sidecar failure
- `sidecar/main.py` adds the Epic 1 foundation: `/segment`, manual 400-on-bad-payload, in-memory `rolling_buffer`, `session_id`, idle-gap session reset
- `config/triggers.yaml` + lifespan poller implements 30s hot reload; malformed reloads keep the prior config
- Epic 1 observability groundwork exists: entries are stamped with `session_id`, `/segment` emits session-tagged log lines

### Drift items (both flagged by GPT-5.4, missed by GPT-5.2 code review)

**Drift 1 — Clock mismatch / buffer collapse (critical):**
The plugin forwards `timestamp: seg.start` where `seg.start` is Omi's **relative offset within the recording session** (e.g. `0.0, 10.5, 15.2`), NOT wall-clock epoch. The sidecar stored this as `ts` and compared it against `time.time() - 120` in `_evict_old_segments`. For any reasonable wall-clock (~1.74e9), a stored `ts = 15.0` is astronomically less than the cutoff → every entry evicted immediately → 120s buffer collapses to 1 entry on every new segment.

**Drift 2 — Smoke test gap:**
The smoke test posted `time.time() + offset` as the timestamp field, which is wall-clock-shaped. It never exercised the plugin's actual shape (`seg.start` as a small relative offset or `null`), so Drift 1 was completely invisible to the smoke test.

### Evidence
- `sidecar/main.py` `_evict_old_segments(now)`: `cutoff = now - buffer_window_s`
- `sidecar/main.py` `ingest_segment` (pre-fix): `ts = req.timestamp if req.timestamp is not None else now` — trusted the plugin's timestamp when present
- `plugin/src/index.js`: `timestamp: typeof seg.start === "number" ? seg.start : null` — forwards Omi relative offset as-is
- `scripts/smoke_test_segment.py` (pre-fix): `{"timestamp": now + 0.0, ...}, {"timestamp": now + 1.2, ...}` — wall-clock-shaped, not plugin-shaped

### Required Action
1. Make buffer aging use one consistent time base end-to-end
2. Add a smoke test case that exercises the plugin's actual timestamp shapes

---

## Builder Fix Round

### Fix 1 — sidecar/main.py `ingest_segment`

Changed the buffer append to always stamp wall-clock `now` as `ts`, preserving Omi's reported offset in a separate `omi_start` field:

```python
state.rolling_buffer.append({
    "session_id": state.session_id,
    "ts": now,                      # wall-clock arrival — used for eviction
    "omi_start": req.timestamp,     # may be None; not used for eviction
    "text": req.text,
    "is_user": req.is_user,
    "speaker": req.speaker or "",
})
```

Added a comment block explaining why: "Omi's `seg.start` is a **relative offset** within the Omi recording session, not a wall-clock epoch — using it here would collapse the buffer to 1 entry because `15.0 < time.time() - 120` evaluates True for any reasonable wall-clock."

### Fix 2 — scripts/smoke_test_segment.py

Two changes:

**(a)** Segments now match the plugin's exact shape — `None` and small-float relative offsets:
```python
segments = [
    {"timestamp": None, "text": "what do you do", "is_user": True, "speaker": "U"},
    {"timestamp": 0.0, "text": "I build robots", "is_user": False, "speaker": "A"},
    {"timestamp": 1.2, "text": "that's amazing", "is_user": True, "speaker": "U"},
    {"timestamp": 2.5, "text": "we just raised a seed round", "is_user": False, "speaker": "A"},
    {"timestamp": None, "text": "looking for deep tech investors", "is_user": False, "speaker": "A"},
]
```

**(b)** New regression assertion: every buffered entry's `ts` must be a wall-clock epoch (>1e9). If the sidecar ever reverts to trusting `req.timestamp`, this assertion fails.
```python
wall_clock_epoch_threshold = 1_000_000_000
for entry in buf["buffer"]:
    ts = entry.get("ts")
    if not isinstance(ts, (int, float)) or ts < wall_clock_epoch_threshold:
        _fail(f"buffer entry has non-wall-clock ts={ts!r} ...")
```

---

## Round 2 — Re-check Verdict (GPT-5.4)

### Drift 1 (clock mismatch / buffer collapse): RESOLVED
> `ingest_segment` now writes `ts: now` and preserves the plugin's relative offset separately as `omi_start`, so eviction compares wall-clock epoch against wall-clock epoch instead of `seg.start` against `time.time()`.

### Drift 2 (smoke test doesn't exercise plugin shape): RESOLVED
> The smoke test now posts the plugin's actual timestamp shapes (`None` and small relative floats) and asserts every buffered `ts` is a wall-clock epoch `> 1e9`, which would fail if `req.timestamp` were still being trusted for eviction time.

### Overall: ✅ **aligned**

---

## Notes

- **GPT-5.4 caught what GPT-5.2 missed.** The code review (Checkpoint 1A) verified acceptance criteria were met on paper — but the AC said "120s rolling buffer" without specifying the clock base, and GPT-5.2 accepted the implementation as-is. The drift check (Checkpoint 1B) caught the product-fit failure: the buffer would not actually retain the last 120 seconds of conversation. This is the value of layered checkpoints: code review checks the code, drift check checks whether the code delivers on the user-facing promise.
- The drift surfaced a real schema change (new `omi_start` field on buffer entries). Future code that reads from `state.rolling_buffer` should treat `ts` as wall-clock-only and use `omi_start` when Omi's relative time is needed.

## Token usage
- Round 1: 36,596 tokens (GPT-5.4, with full inlined context)
- Round 2: 15,400 tokens (GPT-5.4, targeted re-check)
- **Total: 51,996 tokens**
