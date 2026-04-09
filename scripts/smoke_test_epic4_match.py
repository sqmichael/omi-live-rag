#!/usr/bin/env python3
"""
Smoke test for Epic 4: confidence gate + match + attributed Telegram.

This test asserts against latency.jsonl *records* that the Epic 4 wiring
produced, rather than hitting Telegram for real. It requires a running
sidecar with:
  OMI_DEBUG_ENDPOINTS=true
  Ollama reachable + Gemma loaded (for distill)
  BGE + people indexes loaded (for _handle_people_search)
  TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID CAN be empty — in that case,
    the test asserts `telegram_fail` with reason=missing_credentials

The test does NOT actually read Telegram messages. Michael should run a
separate live-send smoke against his own bot on a private chat once the
env is wired up.

Scenarios:
  1. Class B fire with real conversation context → distill → match →
     either trigger_match_sent (if retrieval finds something ≥0.45 AND
     distill conf ≥0.55 AND Telegram creds set) OR a structured
     suppression/failure record we can assert against.
  2. Class A fire + listening window with substantive answer →
     force-close → same downstream path.

Usage:
    OMI_DEBUG_ENDPOINTS=true uvicorn main:app --host 127.0.0.1 --port 8042 &
    python scripts/smoke_test_epic4_match.py
"""

import json
import os
import sys
import time
import urllib.request

SIDECAR_URL = os.environ.get("OMI_SIDECAR_URL", "http://127.0.0.1:8042")
LATENCY_LOG_PATH = os.environ.get(
    "OMI_LOG_PATH", os.path.expanduser("~/omi-live-rag/logs/latency.jsonl")
)
# Epic 4 downstream events we care about
DOWNSTREAM_EVENTS = (
    "trigger_match_sent",
    "suppressed",
    "telegram_fail",
    "match_failed",
    "distill_failed",
    "distill_timeout",
)


def _post(path: str, body: dict) -> dict:
    req = urllib.request.Request(
        f"{SIDECAR_URL}{path}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _post_segment(text: str, is_user: bool, speaker: str | None = None) -> dict:
    return _post(
        "/segment",
        {"timestamp": None, "text": text, "is_user": is_user, "speaker": speaker},
    )


def _reset_cooldowns() -> None:
    _post("/debug/reset-cooldowns", {})


def _close_window() -> dict:
    return _post("/debug/close-listening-window", {})


def _tail_trigger_events(since_count: int = 0) -> list[dict]:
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
    return events[since_count:]


def _fail(msg: str) -> None:
    print(f"FAIL: {msg}", file=sys.stderr)
    sys.exit(1)


def _ok(msg: str) -> None:
    print(f"  ok: {msg}")


def _wait_for_downstream_event(since_count: int, timeout_s: float = 6.0) -> list[dict]:
    """Poll latency.jsonl until an Epic-4-downstream event appears, or
    the timeout expires. Returns any new downstream events found."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        evs = _tail_trigger_events(since_count)
        downstream = [e for e in evs if e.get("event") in DOWNSTREAM_EVENTS]
        if downstream:
            return downstream
        time.sleep(0.3)
    return []


def main() -> None:
    print(f"Smoke testing Epic 4 match + Telegram against {SIDECAR_URL}")
    start_count = len(_tail_trigger_events(0))
    print(f"  baseline trigger events in log: {start_count}")

    # --- Scenario 1: Class B direct invocation with substantive buffer ---
    print("\n[1/2] Class B trigger → distill → downstream")
    _reset_cooldowns()
    # Seed the buffer with a clear, actionable need
    _post_segment(
        "yeah so we're actively raising our seed round and honestly the thing I need most is a deep-tech investor who has done seed rounds in robotics before, someone who can actually add value beyond the check",
        is_user=False, speaker="A",
    )
    _post_segment("oh that's really specific", is_user=True, speaker="U")
    _post_segment("boardy boardy", is_user=True, speaker="U")

    downstream = _wait_for_downstream_event(start_count, timeout_s=6.0)
    if not downstream:
        _fail(f"no Epic 4 downstream event appeared within 6s (check sidecar logs)")

    ev = downstream[0]
    print(f"  scenario 1 event: {ev.get('event')}")
    event_name = ev.get("event")
    if event_name == "trigger_match_sent":
        # Full happy path: verify all required fields
        required = [
            "need_source", "need_summary", "match_query", "distill_confidence",
            "match_score", "telegram_message_id", "telegram_latency_ms",
            "total_e2e_ms", "origin",
        ]
        missing = [k for k in required if k not in ev or ev[k] is None]
        if missing:
            _fail(f"trigger_match_sent missing fields: {missing}\n  record: {ev}")
        if ev.get("origin") != "trigger":
            _fail(f"trigger_match_sent has wrong origin: {ev.get('origin')}")
        _ok(f"trigger_match_sent: e2e={ev['total_e2e_ms']}ms conf={ev['distill_confidence']} score={ev['match_score']}")
    elif event_name == "suppressed":
        reason = ev.get("suppressed_reason")
        if reason not in ("low_confidence", "low_match_score", "empty_query"):
            _fail(f"suppressed with unexpected reason: {reason}")
        _ok(f"suppressed ({reason}) — Class B downstream gate fired correctly")
    elif event_name == "telegram_fail":
        reason = ev.get("reason")
        if reason not in ("missing_credentials", "http_401", "http_400", "http_403",
                          "network", "timeout", "bad_response"):
            _fail(f"telegram_fail with unexpected reason: {reason}")
        _ok(f"telegram_fail ({reason}) — Telegram unreachable or unauthorized, non-crash")
    elif event_name in ("distill_failed", "distill_timeout"):
        _ok(f"{event_name} — Gemma unavailable/failing; downstream was not reached but that's not an Epic 4 regression")
    elif event_name == "match_failed":
        _ok(f"match_failed: {ev.get('reason')} — FAISS/Zilliz issue, non-crash")
    else:
        _fail(f"unexpected downstream event: {event_name}")

    # --- Scenario 2: Class A listening window → force-close → downstream ---
    print("\n[2/2] Class A listening window → force-close → downstream")
    _reset_cooldowns()
    pre_count = len(_tail_trigger_events(0))
    _post_segment("so what do you do", is_user=True, speaker="U")
    _post_segment(
        "I'm a founder, we're building an AI voice agent for enterprise customer support",
        is_user=False, speaker="A",
    )
    _post_segment(
        "right now we're actively looking for a designer with healthcare experience because we're pivoting into that vertical",
        is_user=False, speaker="A",
    )
    # Force close
    close_r = _close_window()
    if close_r.get("window") is None:
        _fail("window was not open when we tried to close")
    _ok(f"window closed: {close_r['window']['accumulated_count']} segments, duration={close_r['window']['duration_s']}s")

    downstream2 = _wait_for_downstream_event(pre_count, timeout_s=6.0)
    if not downstream2:
        _fail("no Epic 4 downstream event for Class A scenario within 6s")

    ev2 = downstream2[0]
    print(f"  scenario 2 event: {ev2.get('event')}")
    # Same acceptance logic as scenario 1
    if ev2.get("event") in ("trigger_match_sent", "suppressed", "telegram_fail", "match_failed", "distill_failed", "distill_timeout"):
        _ok(f"Class A downstream reached: event={ev2.get('event')}")
    else:
        _fail(f"Class A unexpected downstream event: {ev2.get('event')}")

    # Sanity: verify the suppressed records have the required shape
    all_new = _tail_trigger_events(start_count)
    suppressed = [e for e in all_new if e.get("event") == "suppressed"]
    for s in suppressed:
        req = ["suppressed_reason", "origin", "session_id", "class", "phrase"]
        missing = [k for k in req if k not in s or s[k] is None]
        if missing:
            _fail(f"suppressed record missing fields: {missing}\n  record: {s}")

    print("\nEpic 4 smoke test: PASS")


if __name__ == "__main__":
    main()
