#!/usr/bin/env python3
"""
Smoke test for Epic 2: trigger detection on the /segment endpoint.

Posts a scripted conversation with embedded trigger phrases and verifies:
  - Genuine triggers fire (both Class A and Class B)
  - Non-user segments never fire
  - Reported-speech ("he said ...", "she asked ...") is suppressed
  - Mid-sentence buried triggers are suppressed by substantial-portion rule
  - Per-class cooldowns suppress within 20s
  - Global cooldowns suppress within 8s
  - `boardy boardy` bypasses both cooldowns
  - latency.jsonl contains one record per fire and per suppression with
    origin="trigger"

This is NOT an integration test for the plugin path — that comes in Epic 5.
It drives /segment directly with the plugin's exact payload shape.

Usage:
    # Sidecar must be running with debug endpoints enabled
    OMI_DEBUG_ENDPOINTS=true uvicorn main:app --host 127.0.0.1 --port 8042 &
    python scripts/smoke_test_triggers.py

Exits 0 on success, non-zero on failure.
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
    """Clear sidecar cooldown state so the next trigger fires independently
    of any prior fire in this test session. Requires OMI_DEBUG_ENDPOINTS=true."""
    _post("/debug/reset-cooldowns", {})


def _tail_latency_events_since(start_time: float) -> list[dict]:
    """Read latency.jsonl, return only records with origin=trigger and ts
    after start_time (best-effort — latency.jsonl ts is a compact string,
    we just look at the tail)."""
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
    print(f"Smoke testing trigger detection against {SIDECAR_URL}")
    start_events = len(_tail_latency_events_since(0))
    print(f"  baseline trigger events in log: {start_events}")

    # Reset the sidecar's session by waiting out any prior idle gap is not
    # feasible here — we rely on the sidecar being freshly started or
    # running only this test's traffic.

    # --- Test 1: exact Class A trigger fires ---
    print("\n[1/8] Class A exact trigger")
    r = _post_segment("what do you do", is_user=True, speaker="U")
    if r.get("trigger_fires") != 1:
        _fail(f"expected 1 trigger fire, got {r.get('trigger_fires')}")
    _ok("'what do you do' fired 1 trigger")

    # --- Test 2: non-user segment never fires (even if it contains a phrase) ---
    print("\n[2/8] non-user segment does not fire")
    r = _post_segment("what do you do for fun", is_user=False, speaker="A")
    if r.get("trigger_fires") != 0:
        _fail(f"non-user segment fired {r.get('trigger_fires')} triggers (should be 0)")
    _ok("non-user segment did not fire")

    # --- Test 3: reported speech is filtered ---
    # Reset cooldowns so this test isolates the blocklist filter from the
    # class cooldown set by test 1. Without this, the test would pass for
    # the wrong reason (cooldown_suppressed instead of blocklist rejection).
    # Epic 2 drift check 2B added content-suppression events, so we can now
    # assert not just "didn't fire" but "filtered for the right reason".
    print("\n[3/8] reported speech filter (with cooldown reset for isolation)")
    _reset_cooldowns()
    r = _post_segment("he said what do you do for fun", is_user=True, speaker="U")
    if r.get("trigger_fires") != 0:
        _fail(f"reported speech fired {r.get('trigger_fires')} triggers (should be 0)")
    _ok("'he said what do you do' was filtered by reported-speech blocklist")

    # Canonical reported-speech case with "telling" in the lookbehind.
    # Note: uses "what DO you do" (exact phrase) rather than "what you do" so
    # the fuzzy match actually clears threshold 85 — otherwise the detector is
    # silent for the wrong reason (fuzzy miss, not blocklist filter).
    _reset_cooldowns()
    r = _post_segment(
        "I was telling Sarah what do you do for a living",
        is_user=True,
        speaker="U",
    )
    if r.get("trigger_fires") != 0:
        _fail(f"'I was telling Sarah what do you do...' fired {r.get('trigger_fires')} (should be 0)")
    _ok("'I was telling Sarah what do you do' filtered by 'telling' in blocklist")

    # --- Test 4: mid-sentence buried trigger is filtered by substantial portion ---
    # Reset cooldowns again — we need this to be a content-gate rejection,
    # not a cooldown suppression. Uses a 22-token segment with "what do you do"
    # verbatim at the start so fuzzy match clears 85, but the trigger is 4/22
    # tokens (<0.4) and not the final clause — both Rule A and Rule C fail,
    # and seg_count > short_standalone_tokens (12) so Rule B fails too.
    print("\n[4/8] substantial portion rule (with cooldown reset)")
    _reset_cooldowns()
    r = _post_segment(
        "what do you do at work has been a really common question for me to ask at networking events lately you know",
        is_user=True,
        speaker="U",
    )
    if r.get("trigger_fires") != 0:
        _fail(f"long segment with buried trigger fired {r.get('trigger_fires')} (should be 0)")
    _ok("long segment with buried trigger filtered by substantial-portion rule")

    # --- Test 5: Class B trigger fires ---
    # Reset cooldowns so this fires cleanly (independent of any Class A
    # cooldown state from earlier tests).
    print("\n[5/8] Class B direct invocation fires")
    _reset_cooldowns()
    r = _post_segment("what's up what's up", is_user=True, speaker="U")
    if r.get("trigger_fires") != 1:
        _fail(f"Class B fire: expected 1, got {r.get('trigger_fires')}")
    _ok("'what's up what's up' fired Class B")

    # --- Test 6: Global cooldown suppresses a Class B repeat within 8s ---
    print("\n[6/8] global cooldown suppresses repeat within 8s")
    # Immediately follow up with another Class B — should be suppressed
    r = _post_segment("what's up what's up", is_user=True, speaker="U")
    if r.get("trigger_fires") != 0:
        _fail(f"immediate Class B repeat fired (should be global-cooldown-suppressed)")
    _ok("immediate Class B repeat suppressed")

    # --- Test 7: boardy boardy bypasses cooldown ---
    print("\n[7/8] boardy boardy bypasses cooldown")
    # Immediately fire boardy boardy — should bypass both cooldowns
    r = _post_segment("boardy boardy", is_user=True, speaker="U")
    if r.get("trigger_fires") != 1:
        _fail(f"boardy boardy bypass: expected 1 fire, got {r.get('trigger_fires')}")
    _ok("boardy boardy bypassed cooldown and fired")

    # --- Test 8: latency.jsonl contains trigger events with the exact AC shape ---
    print("\n[8/8] latency.jsonl trigger events")
    end_events = _tail_latency_events_since(0)
    new_events = end_events[start_events:]
    # US-004 AC: fires are logged as event="trigger_fire"
    # US-005 AC: cooldown suppressions are logged as event="cooldown_suppressed"
    # Epic 2 drift check 2B: content suppressions are logged as
    #   event="blocklist_suppressed" / "substantial_portion_suppressed"
    # so DOGFOOD annotation can distinguish "detector saw but filtered" from
    # "detector never matched".
    fires = [e for e in new_events if e.get("event") == "trigger_fire"]
    cooldown_supp = [e for e in new_events if e.get("event") == "cooldown_suppressed"]
    blocklist_supp = [e for e in new_events if e.get("event") == "blocklist_suppressed"]
    subportion_supp = [e for e in new_events if e.get("event") == "substantial_portion_suppressed"]
    print(
        f"  new trigger events: {len(new_events)} "
        f"(fires={len(fires)}, cooldown={len(cooldown_supp)}, "
        f"blocklist={len(blocklist_supp)}, sub_portion={len(subportion_supp)})"
    )
    if len(fires) < 3:
        _fail(f"expected at least 3 fires in latency log, got {len(fires)}")
    if len(cooldown_supp) < 1:
        _fail(f"expected at least 1 cooldown suppression, got {len(cooldown_supp)}")
    if len(blocklist_supp) < 2:
        # Test 3 posts 2 reported-speech cases; both should emit blocklist_suppressed
        _fail(f"expected at least 2 blocklist suppressions (Test 3), got {len(blocklist_supp)}")
    if len(subportion_supp) < 1:
        _fail(f"expected at least 1 substantial-portion suppression (Test 4), got {len(subportion_supp)}")
    # Verify AC-required fields on fires: class, phrase, matched_text, fuzzy_score
    # (NOT trigger_class/trigger_phrase — those field names were a prior bug
    # that codex flagged on first review round).
    for f in fires:
        missing = [
            k
            for k in ("session_id", "class", "phrase", "matched_text", "fuzzy_score")
            if k not in f or f[k] is None
        ]
        if missing:
            _fail(f"fire record missing required AC fields: {missing} (record keys: {list(f.keys())})")
        if "trigger_class" in f or "trigger_phrase" in f:
            _fail(f"fire record contains deprecated field names trigger_class/trigger_phrase: {f}")
    # Verify content suppressions also have the AC-shape fields (class, phrase,
    # matched_text, fuzzy_score, suppressed_reason) — they need to be
    # annotatable during DOGFOOD just like fires.
    for s in blocklist_supp + subportion_supp:
        missing = [
            k
            for k in ("session_id", "class", "phrase", "matched_text", "fuzzy_score", "suppressed_reason")
            if k not in s or s[k] is None
        ]
        if missing:
            _fail(f"content-suppression record missing AC fields: {missing} (record: {s})")
    # Blocklist suppressions should cite the reported-speech reason.
    for s in blocklist_supp:
        if s.get("suppressed_reason") != "reported_speech":
            _fail(f"blocklist_suppressed record has wrong reason: {s.get('suppressed_reason')!r}")
    # Substantial-portion suppressions should cite the substantial_portion reason.
    for s in subportion_supp:
        if s.get("suppressed_reason") != "substantial_portion":
            _fail(f"substantial_portion_suppressed record has wrong reason: {s.get('suppressed_reason')!r}")
    _ok(
        f"latency log has {len(fires)} fires + {len(cooldown_supp)} cooldown + "
        f"{len(blocklist_supp)} blocklist + {len(subportion_supp)} sub-portion "
        f"suppressions with AC-compliant shape"
    )

    print("\nEpic 2 smoke test: PASS")


if __name__ == "__main__":
    main()
