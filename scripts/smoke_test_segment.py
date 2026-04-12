#!/usr/bin/env python3
"""
Smoke test for Epic 1: /segment endpoint + rolling buffer + session boundary.

Posts a mix of segments against the sidecar and verifies buffer state via
/debug/buffer. Run against a dev sidecar (export OMI_DEBUG_ENDPOINTS=true
before starting it).

Usage:
    uvicorn main:app --host 127.0.0.1 --port 8042 &
    OMI_DEBUG_ENDPOINTS=true python scripts/smoke_test_segment.py

Exits 0 on success, non-zero on failure. Does NOT verify trigger detection
or distillation — those are Epic 2+ concerns.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

SIDECAR_URL = os.environ.get("OMI_SIDECAR_URL", "http://127.0.0.1:8042")


def _post(path: str, body: dict) -> dict:
    req = urllib.request.Request(
        f"{SIDECAR_URL}{path}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get(path: str) -> dict:
    with urllib.request.urlopen(f"{SIDECAR_URL}{path}", timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fail(msg: str) -> None:
    print(f"FAIL: {msg}", file=sys.stderr)
    sys.exit(1)


def _ok(msg: str) -> None:
    print(f"  ok: {msg}")


def main() -> None:
    print(f"Smoke testing /segment against {SIDECAR_URL}")

    # --- Test 1: POST 5 segments using the plugin's exact shape ---
    # The plugin forwards `seg.start` as `timestamp`, which can be:
    #   (a) null/None when Omi omits it
    #   (b) a small float (Omi relative offset within the recording)
    # Neither is wall-clock epoch. The sidecar must NOT use req.timestamp for
    # eviction — it must stamp wall-clock `ts` internally. We exercise both
    # shapes here to prove the buffer keeps all 5 entries regardless.
    print("\n[1/4] POST 5 segments (plugin-shaped: null and small-float timestamps)")
    segments = [
        {"timestamp": None, "text": "what do you do", "is_user": True, "speaker": "U"},
        {"timestamp": 0.0, "text": "I build robots", "is_user": False, "speaker": "A"},
        {"timestamp": 1.2, "text": "that's amazing", "is_user": True, "speaker": "U"},
        {"timestamp": 2.5, "text": "we just raised a seed round", "is_user": False, "speaker": "A"},
        {"timestamp": None, "text": "looking for deep tech investors", "is_user": False, "speaker": "A"},
    ]
    for i, seg in enumerate(segments):
        try:
            resp = _post("/segment", seg)
        except (urllib.error.URLError, urllib.error.HTTPError) as e:
            _fail(f"segment {i} POST failed: {e}")
        if resp.get("status") != "ok":
            _fail(f"segment {i} returned status={resp.get('status')}")
    _ok(f"all 5 segments accepted")

    # --- Test 2: /debug/buffer shows 5 entries, session_id set ---
    print("\n[2/4] GET /debug/buffer")
    try:
        buf = _get("/debug/buffer")
    except (urllib.error.URLError, urllib.error.HTTPError) as e:
        _fail(f"/debug/buffer not reachable: {e} (did you set OMI_DEBUG_ENDPOINTS=true?)")
    if buf.get("buffer_size") != 5:
        _fail(f"expected buffer_size=5, got {buf.get('buffer_size')}")
    if not buf.get("session_id"):
        _fail("session_id is empty after first segment")
    session_id_1 = buf["session_id"]
    _ok(f"buffer_size=5, session_id={session_id_1}")
    texts = [s["text"] for s in buf["buffer"]]
    expected_texts = [s["text"] for s in segments]
    if texts != expected_texts:
        _fail(f"buffer content mismatch: {texts} != {expected_texts}")
    _ok("buffer content matches posted segments in order")

    # Critical: each buffered entry's `ts` must be a wall-clock epoch
    # (>1e9), NOT a small float or None. This proves the sidecar ignores
    # Omi's relative-offset timestamp and stamps wall-clock arrival time.
    # Regression guard for the clock-mismatch drift surfaced by the Epic 1
    # drift check.
    wall_clock_epoch_threshold = 1_000_000_000  # anything past ~2001
    for entry in buf["buffer"]:
        ts = entry.get("ts")
        if not isinstance(ts, (int, float)) or ts < wall_clock_epoch_threshold:
            _fail(f"buffer entry has non-wall-clock ts={ts!r} (expected > {wall_clock_epoch_threshold})")
    _ok("all buffer entries stamped with wall-clock ts (eviction will work)")

    # --- Test 3: POST a segment with a "past" timestamp that should evict nothing ---
    # (Eviction is wall-clock-based, not ts-field-based; adding a fresh one
    # should just append.)
    print("\n[3/4] POST 1 more segment")
    _post(
        "/segment",
        {"timestamp": time.time(), "text": "what's up what's up", "is_user": True, "speaker": "U"},
    )
    buf = _get("/debug/buffer")
    if buf["buffer_size"] != 6:
        _fail(f"expected buffer_size=6 after 6th segment, got {buf['buffer_size']}")
    if buf["session_id"] != session_id_1:
        _fail(f"session_id changed unexpectedly: {buf['session_id']} != {session_id_1}")
    _ok(f"buffer_size=6, session_id unchanged")

    # --- Test 4: Malformed payload returns 4xx (don't crash sidecar) ---
    print("\n[4/4] POST malformed payload")
    req = urllib.request.Request(
        f"{SIDECAR_URL}/segment",
        data=b'{"text": "missing is_user"}',
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=5)
        _fail("expected 400 on malformed payload, got 200")
    except urllib.error.HTTPError as e:
        # Strict 400 per US-001 AC — sidecar has a manual body parser that
        # catches ValidationError and returns 400, overriding FastAPI's
        # default 422 for typed-param validation failures.
        if e.code != 400:
            _fail(f"expected 400 on malformed payload, got {e.code}")
        _ok(f"malformed payload rejected with {e.code}")
    # Verify sidecar still responsive after malformed input
    _get("/debug/buffer")
    _ok("sidecar still responsive after malformed input")

    print("\nEpic 1 smoke test: PASS")


if __name__ == "__main__":
    main()
