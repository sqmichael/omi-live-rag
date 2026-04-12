#!/usr/bin/env python3
"""
Smoke test for Epic 3: Class A listening window + distillation pipeline.

Posts a scripted conversation with a Class A trigger, accumulates non-user
segments into the window, then force-closes the window via the debug
endpoint and verifies:
  - Window opens on Class A fire
  - Non-user segments are accumulated into the window
  - User segments after the trigger do NOT accumulate
  - Window closes on debug request
  - latency.jsonl contains a distill_success or distill_failed record
    (distill_success requires a running Gemma; distill_failed/timeout is
    acceptable and still proves the distill task ran)
  - A Class B fire schedules an immediate distill (no window)
  - A second Class A fire while a window is open closes the first and
    opens a new one

This test requires:
  OMI_DEBUG_ENDPOINTS=true (for /debug/buffer and /debug/close-listening-window)
  Running sidecar on http://127.0.0.1:8042 (default)

Usage:
    python scripts/smoke_test_listening_window.py
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

SIDECAR_URL = os.environ.get("OMI_SIDECAR_URL", "http://127.0.0.1:8042")
LATENCY_LOG_PATH = os.environ.get(
    "OMI_LOG_PATH", os.path.expanduser("~/omi-live-rag/logs/latency.jsonl")
)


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


def _post_segment(text: str, is_user: bool, speaker: str | None = None) -> dict:
    return _post(
        "/segment",
        {
            "timestamp": None,
            "text": text,
            "is_user": is_user,
            "speaker": speaker,
        },
    )


def _reset_cooldowns() -> None:
    _post("/debug/reset-cooldowns", {})


def _close_window() -> dict:
    return _post("/debug/close-listening-window", {})


def _buffer_state() -> dict:
    return _get("/debug/buffer")


def _tail_trigger_events() -> list[dict]:
    if not os.path.exists(LATENCY_LOG_PATH):
        return []
    events: list[dict] = []
    with open(LATENCY_LOG_PATH) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("origin") == "trigger":
                events.append(rec)
    return events


def main() -> None:
    print(f"Smoke testing Epic 3 listening window against {SIDECAR_URL}")
    start_events = len(_tail_trigger_events())
    print(f"  baseline trigger events: {start_events}")

    # --- Test 1: Class A trigger opens a listening window ---
    print("\n[1/7] Class A trigger opens listening window")
    _reset_cooldowns()
    r = _post_segment("so what do you do", is_user=True, speaker="U")
    if r.get("trigger_fires") != 1:
        _fail(f"Class A trigger did not fire: {r}")
    if not r.get("active_window"):
        _fail(f"Class A fire did not open a window: {r}")
    buf = _buffer_state()
    window = buf.get("active_window")
    if window is None:
        _fail("active_window missing from /debug/buffer response")
    if window.get("trigger_class") != "A":
        _fail(f"window has wrong class: {window}")
    _ok(f"window opened on phrase={window['trigger_phrase']!r} pre_buffer={window['pre_trigger_buffer_size']}")

    # --- Test 2: non-user segments accumulate into the window ---
    print("\n[2/7] non-user segments accumulate into window")
    _post_segment("I build autonomous trading systems", is_user=False, speaker="A")
    _post_segment("mostly equities and some crypto", is_user=False, speaker="A")
    buf = _buffer_state()
    window = buf.get("active_window")
    if window is None:
        _fail("window was closed unexpectedly")
    if window.get("accumulated_count") != 2:
        _fail(f"expected accumulated_count=2, got {window}")
    if window.get("first_nonuser_segment_at") is None:
        _fail(f"first_nonuser_segment_at not set: {window}")
    _ok(f"accumulated {window['accumulated_count']} non-user segments")

    # --- Test 3: user segments during the window do NOT accumulate ---
    print("\n[3/7] user segments during window do not accumulate")
    _post_segment("that's so cool", is_user=True, speaker="U")
    buf = _buffer_state()
    window = buf.get("active_window")
    if window is None:
        _fail("window closed unexpectedly after user segment")
    if window.get("accumulated_count") != 2:
        _fail(f"user segment incorrectly accumulated: {window}")
    _ok("user segment did not accumulate into window")

    # --- Test 4: force-close the window via debug endpoint ---
    print("\n[4/7] force-close window via /debug/close-listening-window")
    r = _close_window()
    w = r.get("window")
    if w is None:
        _fail("debug close returned no window")
    if w.get("close_reason") != "debug_force_close":
        _fail(f"wrong close_reason: {w}")
    if w.get("accumulated_count") != 2:
        _fail(f"wrong accumulated_count on close: {w}")
    _ok(f"window closed with {w['accumulated_count']} accumulated, duration={w['duration_s']}s")

    # Distill task is fire-and-forget — give it time to run or fail.
    # Gemma distill budget is 2s + httpx overhead; wait up to 4s then
    # check latency.jsonl for either distill_success or a failure record.
    print("\n[4b/7] waiting for distill task to land in latency.jsonl")
    deadline = time.time() + 4.0
    distill_events: list[dict] = []
    while time.time() < deadline:
        events = _tail_trigger_events()[start_events:]
        distill_events = [
            e for e in events
            if e.get("event") in ("distill_success", "distill_failed", "distill_timeout")
        ]
        if distill_events:
            break
        time.sleep(0.2)
    if not distill_events:
        _fail("no distill_success / distill_failed / distill_timeout record appeared in latency.jsonl within 4s")
    for d in distill_events:
        if "distill_latency_ms" not in d:
            _fail(f"distill record missing distill_latency_ms: {d}")
    # If gemma is running we should get at least one distill_success
    has_success = any(e.get("event") == "distill_success" for e in distill_events)
    if has_success:
        success = next(e for e in distill_events if e.get("event") == "distill_success")
        required = ["match_query", "need_source", "need_summary", "domain_signals", "confidence"]
        missing = [k for k in required if k not in success or success[k] is None]
        if missing:
            _fail(f"distill_success missing fields: {missing}")
        _ok(f"distill_success: source={success['need_source']} conf={success['confidence']} latency={success['distill_latency_ms']}ms")
    else:
        kinds = [e["event"] for e in distill_events]
        _ok(f"distill task ran (events={kinds}) — Gemma may be unavailable, which is OK for this smoke test")

    # --- Test 5: Class B fire schedules immediate distill (no window) ---
    print("\n[5/7] Class B fire schedules immediate distill (no window)")
    _reset_cooldowns()
    # Seed buffer with some recent talk
    _post_segment("and we're looking for senior AI engineers", is_user=False, speaker="A")
    # Fire Class B
    r = _post_segment("boardy boardy", is_user=True, speaker="U")
    if r.get("trigger_fires") != 1:
        _fail(f"Class B did not fire: {r}")
    if r.get("active_window"):
        _fail(f"Class B should NOT open a window: {r}")
    if r.get("distill_tasks_scheduled", 0) < 1:
        _fail(f"Class B did not schedule a distill task: {r}")
    _ok(f"Class B fired and scheduled {r['distill_tasks_scheduled']} distill task(s)")

    # --- Test 6: second Class A fire preempts and reopens window ---
    print("\n[6/7] second Class A fire preempts existing window")
    _reset_cooldowns()
    _post_segment("so what are you working on", is_user=True, speaker="U")
    buf = _buffer_state()
    if buf.get("active_window") is None:
        _fail("first Class A fire didn't open window")
    _post_segment("building a robotics startup", is_user=False, speaker="A")

    # Now reset cooldowns and fire another Class A — this should close
    # the first window (with 1 accumulated) and open a fresh one.
    _reset_cooldowns()
    r = _post_segment("tell me about yourself", is_user=True, speaker="U")
    if r.get("trigger_fires") != 1:
        _fail(f"second Class A didn't fire: {r}")
    if not r.get("active_window"):
        _fail(f"second Class A didn't open a fresh window: {r}")
    # distill_tasks_scheduled should be >= 1 for the preempted window
    if r.get("distill_tasks_scheduled", 0) < 1:
        _fail(f"preemption didn't schedule distill for old window: {r}")
    buf = _buffer_state()
    window = buf.get("active_window")
    if window is None or window.get("accumulated_count") != 0:
        _fail(f"new window should be fresh (accumulated_count=0): {window}")
    _ok(f"second Class A closed old window and opened new one")

    # --- Test 7: debug close on no window returns null ---
    print("\n[7/7] debug close with no active window returns null")
    _close_window()  # close the one from test 6
    r = _close_window()  # now there's nothing
    if r.get("window") is not None:
        _fail(f"debug close on empty state should return null: {r}")
    _ok("debug close on empty state returned null cleanly")

    print("\nEpic 3 smoke test: PASS")


if __name__ == "__main__":
    main()
