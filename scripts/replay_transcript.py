#!/usr/bin/env python3
"""
Epic 5 (US-013) — Replay a captured Omi webhook transcript into the
sidecar's /segment endpoint at original cadence, then verify the
expected trigger fires and non-fires actually happened.

This is the pre-DOGFOOD end-to-end smoke test: it runs against a
LIVE sidecar and exercises the full Epic 1-4 pipeline on scripted
traffic. DOGFOOD (US-014) is a separate human task: Michael wears
Omi for 30+ minutes, then annotates the resulting latency.jsonl.

Fixture format (JSONL, one dict per line):
  {"cmd": "segment", "text": str, "is_user": bool, "speaker": str|null, "delay_ms": int}
  {"cmd": "reset_cooldowns", "delay_ms": int}
  {"cmd": "close_window", "delay_ms": int}

`delay_ms` is the wait BEFORE performing this line's action. This
models the original cadence so cooldowns play out in real wall-clock
time. `reset_cooldowns` and `close_window` are test-only command
lines that call the sidecar's debug endpoints (requires
OMI_DEBUG_ENDPOINTS=true on the sidecar host).

The verification step counts trigger_fire events in latency.jsonl
between a before/after snapshot. For a live DOGFOOD session, use
`--capture-only` to skip verification and just save a before/after
diff log to the session folder.

Usage:
  # End-to-end smoke test with the canned fixture:
  python scripts/replay_transcript.py --fixture fixtures/replay-sample.jsonl

  # Capture a real session (no verification):
  python scripts/replay_transcript.py --fixture path/to/real-capture.jsonl --capture-only

Requires:
  OMI_DEBUG_ENDPOINTS=true on the sidecar (for reset_cooldowns/close_window)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

SIDECAR_URL = os.environ.get("OMI_SIDECAR_URL", "http://127.0.0.1:8042")
# Explicit expanduser AND expandvars on the env-provided value too —
# Checkpoint 5A non-blocker: the default path had `~/` but without
# expansion, causing os.path.exists to return False in a fresh shell
# where OMI_LOG_PATH wasn't set.
LATENCY_LOG_PATH = os.path.expanduser(
    os.path.expandvars(
        os.environ.get("OMI_LOG_PATH", "~/omi-live-rag/logs/latency.jsonl")
    )
)


@dataclass
class ReplayStats:
    segments_posted: int = 0
    reset_cooldowns_calls: int = 0
    close_window_calls: int = 0
    sidecar_errors: int = 0


def _post(path: str, body: dict, timeout: float = 10.0) -> dict:
    req = urllib.request.Request(
        f"{SIDECAR_URL}{path}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return {"__http_error__": e.code, "detail": e.read().decode("utf-8", errors="ignore")[:200]}
    except urllib.error.URLError as e:
        return {"__url_error__": str(e)}


def _tail_trigger_events() -> list[dict]:
    """Return all origin='trigger' records from latency.jsonl."""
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


def replay_fixture(fixture_path: str, scale: float = 1.0) -> tuple[int, ReplayStats]:
    """Read the fixture and execute each line in order, respecting
    delay_ms. Returns (start_event_count, stats)."""
    start_count = len(_tail_trigger_events())
    print(f"[replay] start event count in {LATENCY_LOG_PATH}: {start_count}")
    stats = ReplayStats()
    with open(fixture_path) as f:
        lines = [json.loads(l) for l in f if l.strip()]

    print(f"[replay] loaded {len(lines)} commands from {fixture_path}")
    for i, cmd in enumerate(lines, 1):
        delay_s = float(cmd.get("delay_ms", 0)) / 1000.0 * scale
        if delay_s > 0:
            time.sleep(delay_s)
        ct = cmd.get("cmd", "segment")
        if ct == "segment":
            text = cmd.get("text", "")
            is_user = bool(cmd.get("is_user", False))
            speaker = cmd.get("speaker")
            body = {
                "timestamp": cmd.get("timestamp"),
                "text": text,
                "is_user": is_user,
                "speaker": speaker,
            }
            resp = _post("/segment", body)
            if "__http_error__" in resp or "__url_error__" in resp:
                stats.sidecar_errors += 1
                print(f"  [{i:03d}] SEGMENT ERROR: {resp}")
            else:
                stats.segments_posted += 1
                fires = resp.get("trigger_fires", 0)
                window = resp.get("active_window", False)
                fire_marker = f" FIRES={fires}" if fires > 0 else ""
                window_marker = " +window" if window else ""
                preview = text[:50] + ("..." if len(text) > 50 else "")
                print(
                    f"  [{i:03d}] SEGMENT is_user={is_user} {preview!r}{fire_marker}{window_marker}"
                )
        elif ct == "reset_cooldowns":
            resp = _post("/debug/reset-cooldowns", {})
            # Checkpoint 5A non-blocker: debug endpoints returning 404
            # (OMI_DEBUG_ENDPOINTS not set) were previously ignored
            # silently, causing cooldown masking and false failures.
            # Hard-fail on any error so the user gets a clear signal.
            if "__http_error__" in resp or "__url_error__" in resp:
                raise RuntimeError(
                    f"reset_cooldowns at line {i} failed: {resp}. "
                    f"Check that OMI_DEBUG_ENDPOINTS=true is set on the sidecar."
                )
            stats.reset_cooldowns_calls += 1
            print(f"  [{i:03d}] RESET_COOLDOWNS")
        elif ct == "close_window":
            resp = _post("/debug/close-listening-window", {})
            if "__http_error__" in resp or "__url_error__" in resp:
                raise RuntimeError(
                    f"close_window at line {i} failed: {resp}. "
                    f"Check that OMI_DEBUG_ENDPOINTS=true is set on the sidecar."
                )
            stats.close_window_calls += 1
            window = resp.get("window")
            if window:
                print(
                    f"  [{i:03d}] CLOSE_WINDOW reason={window.get('close_reason')} "
                    f"duration={window.get('duration_s')}s accumulated={window.get('accumulated_count')}"
                )
            else:
                print(f"  [{i:03d}] CLOSE_WINDOW (no active window)")
        else:
            print(f"  [{i:03d}] UNKNOWN CMD: {ct}")

    return start_count, stats


def verify_expectations(
    start_count: int,
    expected_fires: int = 5,
    expected_non_fire_blocklist_hits: int = 1,
    expected_phrases: set[str] | None = None,
    p50_budget_ms: int = 2500,
    p95_budget_ms: int = 4000,
    p_hard_cap_ms: int = 7000,
    drain_timeout_s: float = 15.0,
    require_downstream: bool = True,
) -> bool:
    """Assert the AC for US-013 with strict hard-fails, not warnings.

    - exactly `expected_fires` trigger_fire events appeared
    - if `expected_phrases` is provided, the 5 fires MUST match that set
      (order-agnostic, so cooldowns or watchdog re-orderings don't break)
    - at least `expected_non_fire_blocklist_hits` blocklist_suppressed
      events from the embedded non-trigger (reported speech) — this is
      a HARD fail per US-013 AC "Given the embedded non-triggers... they
      do NOT fire (reported-speech blocklist verified)"
    - every trigger_fire has all AC-required fields (session_id, class,
      phrase, matched_text, fuzzy_score)
    - every trigger_match_sent (when Gemma + people index available) has
      the AC-required latency fields (distill_latency_ms, match_score,
      total_e2e_ms, execution_ms, telegram_message_id OR telegram_latency_ms)
    - NN11 latency budget: p50 execution_ms ≤ `p50_budget_ms`, p95 ≤
      `p95_budget_ms`, no fire exceeds `p_hard_cap_ms`
    - if `require_downstream` is True, every trigger_fire must have a
      corresponding downstream outcome (success | failure | timeout |
      suppressed | window_empty_no_distill); otherwise the downstream
      check is informational

    Polls for up to `drain_timeout_s` until all expected fires and
    downstream outcomes land in the log, instead of a fixed sleep.
    """
    print(f"\n[verify] polling for background distill/match/send tasks to drain (up to {drain_timeout_s}s)...")

    def _current_events() -> list[dict]:
        all_events = _tail_trigger_events()
        return all_events[start_count:]

    deadline = time.time() + drain_timeout_s
    last_count = -1
    stable_for = 0
    while time.time() < deadline:
        new_events = _current_events()
        fires = [e for e in new_events if e.get("event") == "trigger_fire"]
        downstream = [
            e for e in new_events
            if e.get("event") in (
                "trigger_match_sent",
                "distill_failed",
                "distill_timeout",
                "suppressed",
                "telegram_fail",
                "window_empty_no_distill",
                "match_failed",
            )
        ]
        # Stop polling once (a) we have at least expected_fires fires AND
        # (b) the total event count has been stable for two consecutive
        # 500ms checks (meaning no more in-flight tasks).
        if len(fires) >= expected_fires and len(new_events) == last_count:
            stable_for += 1
            if stable_for >= 2:
                break
        else:
            stable_for = 0
            last_count = len(new_events)
        time.sleep(0.5)

    new_events = _current_events()
    print(f"[verify] {len(new_events)} new trigger events after drain")

    fires = [e for e in new_events if e.get("event") == "trigger_fire"]
    blocklist_supp = [e for e in new_events if e.get("event") == "blocklist_suppressed"]
    subportion_supp = [e for e in new_events if e.get("event") == "substantial_portion_suppressed"]
    cooldown_supp = [e for e in new_events if e.get("event") == "cooldown_suppressed"]
    distill_success = [e for e in new_events if e.get("event") == "distill_success"]
    distill_failed = [e for e in new_events if e.get("event") == "distill_failed"]
    distill_timeout = [e for e in new_events if e.get("event") == "distill_timeout"]
    window_empty = [e for e in new_events if e.get("event") == "window_empty_no_distill"]
    match_sent = [e for e in new_events if e.get("event") == "trigger_match_sent"]
    suppressed_downstream = [e for e in new_events if e.get("event") == "suppressed"]
    telegram_fail = [e for e in new_events if e.get("event") == "telegram_fail"]
    match_failed = [e for e in new_events if e.get("event") == "match_failed"]

    print(f"[verify] fires={len(fires)} expected={expected_fires}")
    print(f"[verify] blocklist_suppressed={len(blocklist_supp)} (AC hard-fail if < {expected_non_fire_blocklist_hits})")
    print(f"[verify] substantial_portion_suppressed={len(subportion_supp)}")
    print(f"[verify] cooldown_suppressed={len(cooldown_supp)} (informational)")
    print(f"[verify] distill_success={len(distill_success)} distill_failed={len(distill_failed)} distill_timeout={len(distill_timeout)}")
    print(f"[verify] window_empty_no_distill={len(window_empty)}")
    print(f"[verify] trigger_match_sent={len(match_sent)}")
    print(f"[verify] suppressed (downstream gates)={len(suppressed_downstream)}")
    print(f"[verify] telegram_fail={len(telegram_fail)} match_failed={len(match_failed)}")

    ok = True

    # --- AC: exactly expected_fires trigger_fire events ---
    if len(fires) != expected_fires:
        print(f"[verify] FAIL: expected exactly {expected_fires} fires, got {len(fires)}")
        ok = False
    else:
        print(f"[verify] PASS: exactly {expected_fires} fires")

    # --- AC: the 5 fires must match the EXPECTED phrase set ---
    # A previous version just counted fires — so wrong fires (e.g. cooldown
    # firing on a phrase that shouldn't have matched) could pass.
    # Checkpoint 5A blocker: validate identities.
    if expected_phrases is not None:
        fired_phrases = {(f.get("class"), f.get("phrase")) for f in fires}
        expected_set = {(c, p) for c, p in expected_phrases}
        missing_from_fired = expected_set - fired_phrases
        extra_fired = fired_phrases - expected_set
        if missing_from_fired or extra_fired:
            print(f"[verify] FAIL: phrase set mismatch")
            if missing_from_fired:
                print(f"  expected but NOT fired: {sorted(missing_from_fired)}")
            if extra_fired:
                print(f"  fired but NOT expected: {sorted(extra_fired)}")
            ok = False
        else:
            print(f"[verify] PASS: fired phrase set matches expected set")

    # --- AC: non-trigger reported-speech line MUST produce a
    #   blocklist_suppressed event. Hard-fail per US-013 AC. ---
    if len(blocklist_supp) < expected_non_fire_blocklist_hits:
        print(
            f"[verify] FAIL: expected at least {expected_non_fire_blocklist_hits} "
            f"blocklist_suppressed from reported-speech non-trigger, got {len(blocklist_supp)}"
        )
        ok = False
    else:
        print(f"[verify] PASS: reported-speech non-trigger correctly blocklist_suppressed")

    # --- AC: trigger_fire records must carry session_id, class, phrase,
    # matched_text, fuzzy_score ---
    for fire in fires:
        required = ("session_id", "class", "phrase", "matched_text", "fuzzy_score")
        missing = [k for k in required if k not in fire or fire[k] is None]
        if missing:
            print(f"[verify] FAIL: fire record missing fields {missing}: {fire}")
            ok = False

    # --- AC: every fire gets a downstream outcome (gemma + index avail) ---
    downstream_total = (
        len(distill_success) + len(distill_failed) + len(distill_timeout)
        + len(window_empty) + len(match_failed)
        + len(match_sent) + len(suppressed_downstream) + len(telegram_fail)
    )
    if downstream_total < len(fires):
        if require_downstream:
            print(
                f"[verify] FAIL: expected >= {len(fires)} downstream outcomes, got {downstream_total} "
                f"(Gemma/index may be unavailable — re-run with --no-require-downstream to tolerate)"
            )
            ok = False
        else:
            print(f"[verify] WARN: only {downstream_total} downstream outcomes for {len(fires)} fires")

    # --- AC: trigger_match_sent records carry the required latency/send fields ---
    for rec in match_sent:
        required = (
            "distill_latency_ms", "match_score", "total_e2e_ms",
            "execution_ms", "telegram_latency_ms",
        )
        missing = [k for k in required if k not in rec or rec[k] is None]
        if missing:
            print(f"[verify] FAIL: trigger_match_sent record missing fields {missing}: {rec}")
            ok = False
        # send_status proxy: any of telegram_message_id OR event name
        if rec.get("telegram_message_id") is None:
            print(f"[verify] FAIL: trigger_match_sent missing telegram_message_id (AC 'send_status')")
            ok = False

    # --- NN11 latency budget (per-class measurement) ---
    # Epic 5 drift 5B fix: the judge packet's literal NN11 wording is
    # "Trigger → Telegram e2e latency: p50 ≤2500ms, p95 ≤4000ms". For
    # Class B fires there's no listening window, so total_e2e_ms IS
    # the literal trigger-to-Telegram time and we can enforce NN11
    # directly on total_e2e_ms. For Class A fires the listening window
    # is 15-45s by design (US-007), so total_e2e_ms literally can't
    # clear 2500ms — the budget must apply to the execution phase
    # (distill → match → telegram) after the window closes, which is
    # `execution_ms`. Both measurements are reported; Class B
    # enforcement uses total_e2e_ms (literal NN11), Class A uses
    # execution_ms (the post-window execution metric).
    class_b_sent = [r for r in match_sent if r.get("class") == "B"]
    class_a_sent = [r for r in match_sent if r.get("class") == "A"]

    def _pxx(records: list[dict], field: str) -> tuple[int, int, int] | None:
        values = [r.get(field) for r in records if r.get(field) is not None]
        if not values:
            return None
        values_sorted = sorted(values)
        p50 = values_sorted[len(values_sorted) // 2]
        p95_idx = max(0, int(len(values_sorted) * 0.95) - 1)
        p95 = values_sorted[p95_idx]
        max_v = max(values_sorted)
        return (p50, p95, max_v)

    # Class B: literal NN11 on total_e2e_ms
    class_b_stats = _pxx(class_b_sent, "total_e2e_ms")
    if class_b_stats is not None:
        b_p50, b_p95, b_max = class_b_stats
        print(
            f"[verify] NN11 Class B total_e2e_ms: p50={b_p50}ms p95={b_p95}ms max={b_max}ms "
            f"(literal judge-packet metric — no listening window)"
        )
        if b_p50 > p50_budget_ms:
            print(f"[verify] FAIL: NN11 Class B p50 {b_p50}ms > budget {p50_budget_ms}ms")
            ok = False
        if b_p95 > p95_budget_ms:
            print(f"[verify] FAIL: NN11 Class B p95 {b_p95}ms > budget {p95_budget_ms}ms")
            ok = False
        if b_max > p_hard_cap_ms:
            print(f"[verify] FAIL: Class B max total_e2e_ms {b_max}ms > hard cap {p_hard_cap_ms}ms")
            ok = False

    # Class A: execution_ms gate (post-listening-window execution only)
    class_a_exec_stats = _pxx(class_a_sent, "execution_ms")
    if class_a_exec_stats is not None:
        a_p50, a_p95, a_max = class_a_exec_stats
        print(
            f"[verify] NN11 Class A execution_ms: p50={a_p50}ms p95={a_p95}ms max={a_max}ms "
            f"(post-listening-window execution phase only)"
        )
        if a_p50 > p50_budget_ms:
            print(f"[verify] FAIL: NN11 Class A execution_ms p50 {a_p50}ms > budget {p50_budget_ms}ms")
            ok = False
        if a_p95 > p95_budget_ms:
            print(f"[verify] FAIL: NN11 Class A execution_ms p95 {a_p95}ms > budget {p95_budget_ms}ms")
            ok = False
        if a_max > p_hard_cap_ms:
            print(f"[verify] FAIL: Class A max execution_ms {a_max}ms > hard cap {p_hard_cap_ms}ms")
            ok = False
        # Informational: Class A total_e2e_ms for DOGFOOD context
        class_a_total_stats = _pxx(class_a_sent, "total_e2e_ms")
        if class_a_total_stats is not None:
            ta_p50, ta_p95, ta_max = class_a_total_stats
            print(
                f"[verify] INFO: Class A total_e2e_ms: p50={ta_p50}ms p95={ta_p95}ms max={ta_max}ms "
                f"(includes listening window duration, NOT gated)"
            )

    if not class_b_sent and not class_a_sent:
        if require_downstream:
            print(f"[verify] FAIL: no trigger_match_sent records for NN11 budget verification")
            ok = False
        else:
            print(f"[verify] WARN: no trigger_match_sent records; NN11 budget cannot be verified")

    return ok


EXPECTED_PHRASES_DEFAULT = {
    ("A", "what do you do"),
    ("A", "what are you working on now"),
    ("A", "tell me about yourself"),
    ("B", "boardy boardy"),
    ("B", "what's up what's up"),
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixture", required=True, help="Path to JSONL fixture")
    ap.add_argument(
        "--capture-only",
        action="store_true",
        help="Replay without running verification (for real sessions)",
    )
    ap.add_argument(
        "--scale", type=float, default=1.0, help="Scale delay_ms (e.g. 0.5 = 2x speed)"
    )
    ap.add_argument(
        "--expected-fires", type=int, default=5, help="Expected trigger_fire count"
    )
    ap.add_argument(
        "--expected-non-fire-blocklist-hits",
        type=int,
        default=1,
        help="Minimum blocklist_suppressed events expected from reported-speech non-triggers",
    )
    ap.add_argument(
        "--p50-budget-ms", type=int, default=2500, help="NN11 p50 budget (execution_ms)"
    )
    ap.add_argument(
        "--p95-budget-ms", type=int, default=4000, help="NN11 p95 budget (execution_ms)"
    )
    ap.add_argument(
        "--p-hard-cap-ms", type=int, default=7000, help="Per-fire hard cap"
    )
    ap.add_argument(
        "--drain-timeout-s", type=float, default=15.0,
        help="How long to wait for background distill/match/send tasks to drain",
    )
    ap.add_argument(
        "--no-require-downstream",
        action="store_true",
        help="Tolerate missing downstream events (useful when Gemma/index unavailable)",
    )
    ap.add_argument(
        "--skip-phrase-validation",
        action="store_true",
        help="Skip expected-phrase-set check (useful for custom fixtures)",
    )
    args = ap.parse_args()

    print(f"Replaying {args.fixture} against {SIDECAR_URL} (scale={args.scale}x)")
    start_count, stats = replay_fixture(args.fixture, scale=args.scale)
    print(
        f"\n[replay] done: segments={stats.segments_posted} "
        f"resets={stats.reset_cooldowns_calls} closes={stats.close_window_calls} "
        f"errors={stats.sidecar_errors}"
    )
    if args.capture_only:
        print("\n[replay] --capture-only mode, skipping verification")
        print(f"[replay] start_count={start_count} — inspect latency.jsonl manually")
        sys.exit(0)

    expected_phrases = None if args.skip_phrase_validation else EXPECTED_PHRASES_DEFAULT

    ok = verify_expectations(
        start_count,
        expected_fires=args.expected_fires,
        expected_non_fire_blocklist_hits=args.expected_non_fire_blocklist_hits,
        expected_phrases=expected_phrases,
        p50_budget_ms=args.p50_budget_ms,
        p95_budget_ms=args.p95_budget_ms,
        p_hard_cap_ms=args.p_hard_cap_ms,
        drain_timeout_s=args.drain_timeout_s,
        require_downstream=not args.no_require_downstream,
    )
    if ok:
        print("\nEpic 5 (US-013) replay smoke test: PASS")
        sys.exit(0)
    else:
        print("\nEpic 5 (US-013) replay smoke test: FAIL")
        sys.exit(1)


if __name__ == "__main__":
    main()
