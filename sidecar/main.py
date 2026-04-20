"""
Omi RAG Sidecar — FastAPI service for real-time transcript matching.

Two search paths:
  1. Document RAG — searches sq-co docs + reference hub via FAISS (1024-dim Qwen3)
  2. People matching — searches Boardy profiles via local FAISS (1024-dim Qwen3) + Zilliz (1024-dim Qwen3)

Gemma 4 E2B handles topic extraction, classification (people vs document), and output formatting.

Usage:
    uvicorn main:app --host 127.0.0.1 --port 8042
"""

import asyncio
import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import faiss
import numpy as np
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ValidationError

from trigger_detector import detect as detect_triggers
from trigger_detector import reset_cooldowns as reset_trigger_cooldowns

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

# --- Config ---
MODEL_PATH = os.environ.get(
    "OMI_MODEL_PATH",
    "Qwen/Qwen3-Embedding-0.6B",
)
INDEX_PATH = os.environ.get("OMI_INDEX_PATH", os.path.expanduser("~/omi-live-rag/data/faiss.index"))
METADATA_PATH = os.environ.get(
    "OMI_METADATA_PATH", os.path.expanduser("~/omi-live-rag/data/metadata.json")
)
VECTOR_MAP_PATH = os.environ.get(
    "OMI_VECTOR_MAP_PATH", os.path.expanduser("~/omi-live-rag/data/vector_to_chunk.json")
)

PEOPLE_INDEX_PATH = os.environ.get(
    "OMI_PEOPLE_INDEX_PATH", os.path.expanduser("~/omi-live-rag/data/faiss_people.index")
)
PEOPLE_METADATA_PATH = os.environ.get(
    "OMI_PEOPLE_METADATA_PATH", os.path.expanduser("~/omi-live-rag/data/people_metadata.json")
)
PEOPLE_VECTOR_MAP_PATH = os.environ.get(
    "OMI_PEOPLE_VECTOR_MAP_PATH", os.path.expanduser("~/omi-live-rag/data/people_vector_map.json")
)
LINKEDIN_MAP_PATH = os.environ.get(
    "OMI_LINKEDIN_MAP_PATH", os.path.expanduser("~/omi-live-rag/data/linkedin_urls.json")
)

ZILLIZ_URI = os.environ.get("OMI_ZILLIZ_URI", os.environ.get("ZILLIZ_URI", ""))
ZILLIZ_TOKEN = os.environ.get("OMI_ZILLIZ_TOKEN", os.environ.get("ZILLIZ_TOKEN", ""))

MATCH_THRESHOLD = float(os.environ.get("OMI_MATCH_THRESHOLD", "0.5"))
PEOPLE_THRESHOLD = float(os.environ.get("OMI_PEOPLE_THRESHOLD", "0.45"))
OLLAMA_URL = os.environ.get("OMI_OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("OMI_OLLAMA_MODEL", "gemma4:e2b")
TOPIC_EXTRACTION = os.environ.get("OMI_TOPIC_EXTRACTION", "true").lower() == "true"
LOG_PATH = os.environ.get("OMI_LOG_PATH", os.path.expanduser("~/omi-live-rag/logs/latency.jsonl"))

# --- Trigger pipeline config (Epic 1 / US-001, US-002) ---
TRIGGER_CONFIG_PATH = os.environ.get(
    "OMI_TRIGGER_CONFIG_PATH",
    os.path.expanduser("~/omi-live-rag/config/triggers.yaml"),
)
TRIGGER_CONFIG_POLL_INTERVAL_S = float(os.environ.get("OMI_TRIGGER_CONFIG_POLL_S", "30"))
DEBUG_ENDPOINTS = os.environ.get("OMI_DEBUG_ENDPOINTS", "false").lower() == "true"

# --- Telegram config (Epic 4 / US-011) ---
# Moved from plugin env per US-003 (plugin is a dumb pipe; sidecar owns
# the full trigger-to-delivery pipeline). Both must be set on the sidecar
# host for Telegram delivery to work. If either is empty, the distill
# pipeline still runs but the final send emits a `telegram_fail` record
# with reason=missing_credentials.
TELEGRAM_BOT_TOKEN = os.environ.get(
    "OMI_TELEGRAM_BOT_TOKEN", os.environ.get("TELEGRAM_BOT_TOKEN", "")
)
TELEGRAM_CHAT_ID = os.environ.get("OMI_TELEGRAM_CHAT_ID", os.environ.get("TELEGRAM_CHAT_ID", ""))
TELEGRAM_TIMEOUT_S = float(os.environ.get("OMI_TELEGRAM_TIMEOUT_S", "5.0"))

# Fallback defaults merged into whatever triggers.yaml provides. Anything in
# triggers.yaml's `settings` block overrides these. Keep in sync with the
# same block in config/triggers.yaml (that file is the source of truth for
# deployments; this dict just guarantees the sidecar starts sanely if the
# config is missing, malformed, or partially specified).
DEFAULT_TRIGGER_SETTINGS: dict = {
    # Trigger detection (Epic 2)
    "fuzzy_threshold": 85,
    "substantial_portion_ratio": 0.4,
    "short_standalone_tokens": 12,
    # Listening window (Class A, Epic 3)
    "listening_window_max_s": 45,
    "listening_window_silence_s": 4,
    "listening_window_min_content_s": 8,
    # Cooldowns (Epic 2)
    "cooldown_class_s": 20,
    "cooldown_global_s": 8,
    # Distillation + confidence gate (Epic 3/4)
    "confidence_floor": 0.55,
    "distill_timeout_s": 2.0,
    "distill_max_context_tokens": 1500,
    # Rolling buffer + session (Epic 1)
    "buffer_window_s": 120,
    "session_idle_timeout_s": 300,
}


# --- State ---
class State:
    model = None  # Qwen3-Embedding-0.6B 1024-dim
    index = None  # Document FAISS index
    metadata = None  # Document chunk metadata
    vector_map = None  # Document vector → chunk mapping
    people_index = None  # People FAISS index
    people_metadata = None  # People profile metadata
    people_vector_map = None  # People vector → profile mapping
    linkedin_by_pid = {}  # {person_id: linkedin_url} — additive lookup, no rebuild needed
    zilliz_client = None  # Zilliz/Milvus client
    device = "cpu"

    # --- Trigger pipeline state (Epic 1) ---
    # Rolling buffer of recent segments: list of dicts with keys
    # {ts: float, text: str, is_user: bool, speaker: str}. Sorted by arrival
    # order; eviction on every append based on settings.buffer_window_s.
    rolling_buffer: list = []
    # Wall-clock time of the most recent /segment arrival. Used to detect
    # session boundaries (300s idle → new session).
    last_segment_at: float = 0.0
    # Minted on the first segment of a session (or after a >300s idle gap).
    # Format: "YYYYMMDDTHHMMSS-NNNN" where NNNN is ms mod 10000. Stamped on
    # every log record for this session.
    session_id: str = ""
    # Parsed triggers.yaml config: {class_a: [...], class_b: [...], settings: {...}}.
    # Hot-reloaded by the mtime poller in lifespan.
    triggers: dict = {}
    # mtime of triggers.yaml at last load; poller compares against current
    # mtime and reloads on change.
    trigger_config_mtime: float = 0.0
    # --- Trigger detection cooldown state (Epic 2) ---
    # Passed by reference into trigger_detector.detect(), which mutates it
    # in place on real fires. Cleared on session reset by reset_trigger_cooldowns.
    #   last_fire_at_global: wall-clock epoch of most recent fire (any class)
    #   last_fire_at_by_class: {"A": float, "B": float}
    cooldown_state: dict = {"last_fire_at_global": 0.0, "last_fire_at_by_class": {}}
    # --- Listening window state (Epic 3 / US-007) ---
    # None when no Class A listening window is active. Shape when active:
    #   {
    #     "started_at": float,              # wall-clock of the trigger fire
    #     "trigger_class": str,             # "A" (only Class A opens a window)
    #     "trigger_phrase": str,            # matched trigger phrase verbatim
    #     "pre_trigger_buffer": list[dict], # buffer snapshot at fire time (last 30s)
    #     "first_nonuser_segment_at": float | None,
    #     "last_nonuser_segment_at": float | None,
    #     "accumulated": list[dict],        # non-user segments received during window
    #   }
    # At most one active window; a new Class A fire closes the existing one.
    active_window: dict | None = None
    # Loaded once at lifespan startup. Source: sidecar/prompts/distillation_v1.txt.
    distill_prompt_template: str = ""
    # --- Epic 4 checkpoint 4B drift fixes ---
    # True once _warm_gemma has completed both the basic ping and the
    # distillation-shaped JSON-mode call. Trigger fires that land before
    # this flag flips emit a `cold_start_not_ready` suppression record
    # instead of hitting a cold Gemma → 2.0s timeout → silent drop.
    warmup_complete: bool = False
    # Bounded recent-sends cache for duplicate-burst suppression. Each
    # entry: (need_summary_hash, ts). Pruned on every check. Guards
    # against boardy-boardy double-fires producing duplicate Telegrams.
    recent_telegram_sends: list = []
    # Async lock held around the entire [check dedupe → reserve hash →
    # send Telegram → record send] critical section. Without this,
    # two concurrent _run_match_and_send coroutines can both pass the
    # check, await sendMessage, and produce duplicate Telegrams in
    # (possibly inverted) arrival order. The lock serializes actual
    # Telegram POST calls across all concurrent trigger fires in the
    # session. Under burst fires this queues sends at ~200ms each,
    # acceptable vs the ordering/dedupe benefit. Epic 4 drift 3 round 2.
    # Lazy-initialized on first acquire because asyncio.Lock() needs a
    # running event loop.
    telegram_send_lock = None  # type: ignore[assignment]


state = State()


# --- Trigger pipeline helpers (Epic 1) ---


def _mint_session_id() -> str:
    """Wall-clock session id, unique enough for logs without a uuid import.
    Format: YYYYMMDDTHHMMSS-NNNN where NNNN is ms mod 10000."""
    now = time.time()
    return time.strftime("%Y%m%dT%H%M%S", time.localtime(now)) + f"-{int(now * 1000) % 10000:04d}"


def _trigger_settings() -> dict:
    """Return the merged settings block. Always returns a dict with every
    key in DEFAULT_TRIGGER_SETTINGS populated — callers can assume lookups
    succeed."""
    merged = dict(DEFAULT_TRIGGER_SETTINGS)
    loaded = state.triggers.get("settings") if state.triggers else None
    if isinstance(loaded, dict):
        merged.update(loaded)
    return merged


def _evict_old_segments(now: float) -> None:
    """Drop segments older than settings.buffer_window_s. O(n) scan — fine
    for a ~120s window at typical Omi segment cadence (a few per second)."""
    window_s = float(_trigger_settings()["buffer_window_s"])
    cutoff = now - window_s
    state.rolling_buffer = [s for s in state.rolling_buffer if s["ts"] >= cutoff]


def _maybe_reset_session(now: float) -> bool:
    """If more than settings.session_idle_timeout_s has elapsed since the
    last segment, mint a new session_id and clear per-session state:
    rolling_buffer, trigger cooldowns, and (once Epic 3 adds it) any
    active listening window. Returns True if a new session was started."""
    idle_timeout = float(_trigger_settings()["session_idle_timeout_s"])
    is_first_segment = state.last_segment_at == 0
    is_idle_gap = (not is_first_segment) and (now - state.last_segment_at) > idle_timeout
    if is_first_segment or is_idle_gap:
        old = state.session_id
        state.session_id = _mint_session_id()
        state.rolling_buffer = []
        reset_trigger_cooldowns(state.cooldown_state)
        # Epic 3: clear any active listening window on session reset.
        # A window that survived a 5-minute idle gap would distill stale
        # content and attribute it to a new conversation.
        state.active_window = None
        if is_idle_gap:
            log.info(
                "Session idle >%.0fs, new session minted: %s (was %s) — buffer + cooldowns + window cleared",
                idle_timeout,
                state.session_id,
                old,
            )
        else:
            log.info("First session minted: %s", state.session_id)
        return True
    return False


def _get_trigger_config_mtime() -> float:
    """Return the mtime of triggers.yaml, or 0.0 if the file is missing."""
    try:
        return os.path.getmtime(TRIGGER_CONFIG_PATH)
    except OSError:
        return 0.0


def _load_trigger_config() -> dict | None:
    """Load triggers.yaml and return the parsed structure. Returns None on
    parse/IO error (caller should keep the previous config). Missing file
    returns an empty-phrase-lists config with default settings — that's a
    valid 'no triggers configured yet' state, not an error."""
    try:
        import yaml  # noqa: PLC0415 (intentional lazy import — only used here)
    except ImportError:
        log.warning("pyyaml not installed — trigger config disabled")
        return {"class_a": [], "class_b": [], "settings": dict(DEFAULT_TRIGGER_SETTINGS)}

    if not os.path.exists(TRIGGER_CONFIG_PATH):
        return {"class_a": [], "class_b": [], "settings": dict(DEFAULT_TRIGGER_SETTINGS)}

    try:
        with open(TRIGGER_CONFIG_PATH) as f:
            raw = yaml.safe_load(f) or {}
    except Exception as e:
        log.warning("Failed to parse %s: %s", TRIGGER_CONFIG_PATH, e)
        return None

    if not isinstance(raw, dict):
        log.warning("Trigger config at %s is not a mapping — ignoring", TRIGGER_CONFIG_PATH)
        return None

    config = {"class_a": [], "class_b": [], "settings": dict(DEFAULT_TRIGGER_SETTINGS)}
    if isinstance(raw.get("class_a"), list):
        config["class_a"] = [p for p in raw["class_a"] if isinstance(p, dict) and p.get("phrase")]
    if isinstance(raw.get("class_b"), list):
        config["class_b"] = [p for p in raw["class_b"] if isinstance(p, dict) and p.get("phrase")]
    if isinstance(raw.get("settings"), dict):
        config["settings"].update(raw["settings"])
    return config


# --- Listening window + distillation helpers (Epic 3) ---

# Pre-trigger context window for distillation: includes segments from the
# last N seconds of the rolling buffer relative to the trigger fire time.
# Backlog US-007: "context payload is last 30s of pre-trigger buffer +
# all listening window content".
PRE_TRIGGER_WINDOW_S = 30.0


def _snapshot_pre_trigger_buffer(now: float) -> list[dict]:
    """Return a copy of rolling_buffer entries with ts within the last
    PRE_TRIGGER_WINDOW_S seconds. Used for both Class A (pre-trigger
    context under the listening window) and Class B (immediate snapshot
    when the direct-invocation trigger fires)."""
    cutoff = now - PRE_TRIGGER_WINDOW_S
    return [dict(seg) for seg in state.rolling_buffer if seg.get("ts", 0) >= cutoff]


def _open_listening_window(now: float, trigger_phrase: str, trigger_class: str) -> None:
    """Open a new Class A listening window, closing any existing one
    first. Called when a Class A trigger fires."""
    if state.active_window is not None:
        # US-007 AC: "Given an existing listening window is open, when a
        # second Class A trigger fires, then the first window closes
        # immediately and distillation runs on what it has"
        log.info(
            "listening_window: closing existing window (new Class A fire) session=%s",
            state.session_id,
        )
        _close_listening_window_and_distill(now, reason="preempted_by_new_trigger")
    state.active_window = {
        "started_at": now,
        "trigger_class": trigger_class,
        "trigger_phrase": trigger_phrase,
        "pre_trigger_buffer": _snapshot_pre_trigger_buffer(now),
        "first_nonuser_segment_at": None,
        "last_nonuser_segment_at": None,
        "accumulated": [],
    }
    log.info(
        "listening_window: opened session=%s phrase=%r pre_buffer=%d",
        state.session_id,
        trigger_phrase,
        len(state.active_window["pre_trigger_buffer"]),
    )


def _listening_window_should_close(now: float) -> tuple[bool, str | None]:
    """Check whether the active listening window should close now. Returns
    (should_close, reason). Reasons: 'hard_cap', 'silence_after_content',
    or None if not closing.

    Content duration is measured as a char-count proxy (~15 chars/second
    of conversational English) rather than wall-clock span between the
    first and last non-user segment. The span measure was badly distorted
    by Omi STT chunking: one uninterrupted 10-second answer delivered as
    a single segment looks like 0s of span, while two 1-second segments
    spread 9s apart look like 9s of span even though the actual speech
    was ~2s. Char count is invariant to chunking. Epic 3 drift 2.
    """
    window = state.active_window
    if window is None:
        return (False, None)
    settings = _trigger_settings()
    max_s = float(settings["listening_window_max_s"])
    silence_s = float(settings["listening_window_silence_s"])
    min_content_s = float(settings["listening_window_min_content_s"])
    # Hard cap
    if (now - float(window["started_at"])) >= max_s:
        return (True, "hard_cap")
    # Early close: must have enough content AND enough silence
    last = window.get("last_nonuser_segment_at")
    if last is None:
        return (False, None)
    accumulated = window.get("accumulated") or []
    total_chars = sum(len((s.get("text") or "")) for s in accumulated)
    content_duration_proxy = total_chars / _CHARS_PER_SECOND_PROXY
    silence_duration = now - float(last)
    if content_duration_proxy >= min_content_s and silence_duration >= silence_s:
        return (True, "silence_after_content")
    return (False, None)


# Conversational English averages ~15 chars per second of speech (Omi STT
# output). Used to proxy "seconds of accumulated content" from a sum of
# segment text lengths, avoiding the STT-chunking-dependent span measure.
_CHARS_PER_SECOND_PROXY = 15.0


def _window_meta_from_snapshot(snapshot: dict) -> dict:
    """Extract the window lifecycle fields for inclusion in the distill
    latency.jsonl record. Kept as a separate helper so all three
    distill-scheduling callsites (watchdog, /segment fast path, Class A
    preempt, /debug/close-listening-window) pass the same shape. Epic 3
    drift 5."""
    return {
        "close_reason": snapshot.get("close_reason"),
        "closed_at": snapshot.get("closed_at"),
        "duration_s": snapshot.get("duration_s"),
        "accumulated_count": snapshot.get("accumulated_count"),
    }


def _mint_trigger_attempt_id() -> str:
    """Unique id for a single trigger fire's end-to-end pipeline. Used
    to join records across distill → match → send → log. Epic 4 drift 4.
    Format: `attempt-<session-short>-<ms>-<counter>` — session-local so
    the id is meaningful in DOGFOOD annotation without a global uuid."""
    now_ms = int(time.time() * 1000)
    sess_short = state.session_id[-8:] if state.session_id else "noses"
    _mint_trigger_attempt_id._counter = getattr(_mint_trigger_attempt_id, "_counter", 0) + 1  # type: ignore[attr-defined]
    return f"attempt-{sess_short}-{now_ms}-{_mint_trigger_attempt_id._counter:03d}"  # type: ignore[attr-defined]


# Dedupe window (seconds): Telegram sends within this horizon with the
# same need_summary hash are suppressed. Guards against boardy-boardy
# double-fires producing back-to-back identical messages. Epic 4 drift 3.
_TELEGRAM_DEDUPE_WINDOW_S = 10.0
_TELEGRAM_DEDUPE_MAX_ENTRIES = 20


def _is_duplicate_recent_send(need_summary: str, match_body: str, now: float) -> bool:
    """Return True if an equivalent Telegram was sent within the dedupe
    window. Prunes expired entries on every call so the list stays small."""
    import hashlib  # noqa: PLC0415

    h = hashlib.md5(
        f"{need_summary}|{match_body[:200]}".encode("utf-8"),
        usedforsecurity=False,
    ).hexdigest()
    cutoff = now - _TELEGRAM_DEDUPE_WINDOW_S
    # Prune expired
    state.recent_telegram_sends = [e for e in state.recent_telegram_sends if e[1] >= cutoff]
    for prev_h, prev_ts in state.recent_telegram_sends:
        if prev_h == h:
            return True
    return False


def _telegram_dedupe_hash(need_summary: str, match_body: str) -> str:
    """Stable hash key for the dedupe cache."""
    import hashlib  # noqa: PLC0415

    return hashlib.md5(
        f"{need_summary}|{match_body[:200]}".encode("utf-8"),
        usedforsecurity=False,
    ).hexdigest()


def _record_telegram_send(need_summary: str, match_body: str, now: float) -> None:
    """Reserve a Telegram hash in the dedupe cache. Called BEFORE the
    actual sendMessage POST, inside the send-lock, so concurrent fires
    see the reservation and dedupe instead of both sending."""
    h = _telegram_dedupe_hash(need_summary, match_body)
    state.recent_telegram_sends.append((h, now))
    # Hard cap so the list can't grow without bound even if dedupe
    # window is set very large.
    if len(state.recent_telegram_sends) > _TELEGRAM_DEDUPE_MAX_ENTRIES:
        state.recent_telegram_sends = state.recent_telegram_sends[-_TELEGRAM_DEDUPE_MAX_ENTRIES:]


def _rollback_telegram_reservation(need_summary: str, match_body: str) -> None:
    """Remove a previously reserved hash from the dedupe cache. Called
    when the actual sendMessage POST failed, so a subsequent fire with
    the same content can retry within the dedupe window. Without this,
    a send that hit an HTTP 500 would still suppress the user's
    follow-up attempt as `duplicate_recent`. Epic 4 drift 3 round 2."""
    h = _telegram_dedupe_hash(need_summary, match_body)
    state.recent_telegram_sends = [e for e in state.recent_telegram_sends if e[0] != h]


def _close_listening_window_and_distill(now: float, reason: str) -> dict | None:
    """Close the active listening window (if any) and schedule a
    distillation task on its content. Returns the snapshotted window dict
    (including duration + reason) or None if no window was active.

    The actual distill runs as a background task so /segment can return
    immediately. The caller should capture the return value and, if
    non-None, call `asyncio.create_task(_run_distill_task(...))` with it.
    """
    window = state.active_window
    if window is None:
        return None
    window_snapshot = {
        "started_at": window["started_at"],
        "closed_at": now,
        "duration_s": round(now - float(window["started_at"]), 2),
        "close_reason": reason,
        "trigger_class": window["trigger_class"],
        "trigger_phrase": window["trigger_phrase"],
        "pre_trigger_buffer": window["pre_trigger_buffer"],
        "accumulated": list(window["accumulated"]),
        "accumulated_count": len(window["accumulated"]),
    }
    state.active_window = None
    log.info(
        "listening_window: closed session=%s reason=%s duration=%.1fs acc=%d",
        state.session_id,
        reason,
        window_snapshot["duration_s"],
        window_snapshot["accumulated_count"],
    )
    return window_snapshot


async def _llm_call_json(prompt: str, timeout: float) -> str:
    """JSON-mode Ollama chat call for distillation. Separate from
    `_llm_call` because distillation requires `format: "json"` (so Gemma
    returns a clean JSON object) and a tighter timeout. Raises on network
    error or timeout — callers are expected to catch and log."""
    import httpx  # noqa: PLC0415

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            f"{OLLAMA_URL}/api/chat",
            json={
                "model": OLLAMA_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "think": False,
                "format": "json",  # Gemma's JSON mode — see US-008 AC
                "options": {"temperature": 0},
                "keep_alive": -1,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        if "message" in data:
            return data["message"]["content"].strip()
        if "choices" in data and data["choices"]:
            return data["choices"][0]["message"]["content"].strip()
        raise ValueError(f"unexpected response shape: {list(data.keys())}")


async def _run_distill_task(
    pre_trigger_buffer: list[dict],
    listening_window_segments: list[dict] | None,
    trigger_class: str,
    trigger_phrase: str,
    session_id: str,
    fired_at: float,
    window_meta: dict | None = None,
    trigger_attempt_id: str | None = None,
) -> None:
    """Run the full trigger pipeline: distill → confidence gate → match
    → attributed Telegram. Logs every outcome to latency.jsonl.

    Epic 3: `window_meta` carries listening-window lifecycle info for
    DOGFOOD annotation. None for Class B; a 4-field dict for Class A.

    Epic 4 drift 4: `trigger_attempt_id` pins every record across
    distill → match → send → suppress → crash so DOGFOOD annotation can
    reconstruct one trigger's path under concurrent fires. If None,
    minted here so the caller can opt out. Every log record in the
    downstream chain includes this field.

    Wrapped in a top-level try/except so a crash inside the task itself
    (not caught by distill()'s own try/except, e.g. a `log_latency` IO
    error) still produces a structured fallback `distill_failed` record
    with `reason: "task_crash"`. Epic 3 drift 4.
    """
    if trigger_attempt_id is None:
        trigger_attempt_id = _mint_trigger_attempt_id()
    try:
        await _run_distill_task_body(
            pre_trigger_buffer,
            listening_window_segments,
            trigger_class,
            trigger_phrase,
            session_id,
            fired_at,
            window_meta,
            trigger_attempt_id,
        )
    except Exception as e:
        err_name = type(e).__name__
        log.exception(
            "distill task crashed: session=%s attempt=%s class=%s phrase=%r",
            session_id,
            trigger_attempt_id,
            trigger_class,
            trigger_phrase,
        )
        # Epic 3 drift 4 fix: bypass log_latency for the task-crash
        # fallback record. log_latency() silently swallows its own IO
        # exceptions, so routing the fallback through it would lose the
        # record on disk-full / permission errors. Epic 3 drift 5: include
        # window_meta fields. Epic 4 drift 4: include trigger_attempt_id.
        fallback_record: dict = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "origin": "trigger",
            "session_id": session_id,
            "trigger_attempt_id": trigger_attempt_id,
            "event": "distill_failed",
            "reason": "task_crash",
            "reason_detail": f"{err_name}: {e}",
            "class": trigger_class,
            "phrase": trigger_phrase,
            "fired_at": fired_at,
        }
        if window_meta is not None:
            fallback_record["close_reason"] = window_meta.get("close_reason")
            fallback_record["closed_at"] = window_meta.get("closed_at")
            fallback_record["duration_s"] = window_meta.get("duration_s")
            fallback_record["accumulated_count"] = window_meta.get("accumulated_count")
        try:
            with open(LOG_PATH, "a") as _f:
                _f.write(json.dumps(fallback_record) + "\n")
        except Exception:
            log.exception(
                "distill task crash fallback DIRECT WRITE to %s also failed",
                LOG_PATH,
            )


async def _run_distill_task_body(
    pre_trigger_buffer: list[dict],
    listening_window_segments: list[dict] | None,
    trigger_class: str,
    trigger_phrase: str,
    session_id: str,
    fired_at: float,
    window_meta: dict | None,
    trigger_attempt_id: str,
) -> None:
    """Inner body of _run_distill_task. Split out so the outer wrapper can
    catch any exception and emit a fallback failure record without the
    try/except cluttering the normal-path logic."""
    from distillation import distill as run_distill  # lazy import

    settings = _trigger_settings()
    timeout_s = float(settings["distill_timeout_s"])
    max_ctx_tokens = int(settings["distill_max_context_tokens"])

    # Epic 4 drift 5: gate distill on warmup completion. A trigger that
    # fires before Gemma warmup completes would hit a cold model and
    # either time out or add 5-6s of cold-load latency to the first real
    # distill. Emit a structured cold_start_not_ready suppression so
    # DOGFOOD can distinguish startup misses from content-gate misses.
    if not state.warmup_complete:
        log_latency(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "origin": "trigger",
                "session_id": session_id,
                "trigger_attempt_id": trigger_attempt_id,
                "event": "suppressed",
                "suppressed_reason": "cold_start_not_ready",
                "class": trigger_class,
                "phrase": trigger_phrase,
                "fired_at": fired_at,
            }
        )
        log.info(
            "distill SKIPPED (cold_start_not_ready): session=%s attempt=%s phrase=%r",
            session_id,
            trigger_attempt_id,
            trigger_phrase,
        )
        return

    # Epic 3 drift 3: an empty Class A listening window (other person
    # never answered during the 45s hard cap) must NOT distill. We would
    # only manufacture a match query from Michael's own question, which
    # is silence-by-default's exact failure mode. Emit a structured
    # `window_empty_no_distill` event so DOGFOOD annotation can count
    # these and tune the prompt / timings.
    if trigger_class == "A" and window_meta is not None:
        accumulated_count = int(window_meta.get("accumulated_count", 0))
        if accumulated_count == 0:
            log_latency(
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "origin": "trigger",
                    "session_id": session_id,
                    "trigger_attempt_id": trigger_attempt_id,
                    "event": "window_empty_no_distill",
                    "class": trigger_class,
                    "phrase": trigger_phrase,
                    "fired_at": fired_at,
                    "close_reason": window_meta.get("close_reason"),
                    "closed_at": window_meta.get("closed_at"),
                    "duration_s": window_meta.get("duration_s"),
                    "accumulated_count": 0,
                }
            )
            log.info(
                "distill SKIPPED (empty window): session=%s attempt=%s phrase=%r close_reason=%s duration=%.1fs",
                session_id,
                trigger_attempt_id,
                trigger_phrase,
                window_meta.get("close_reason"),
                float(window_meta.get("duration_s") or 0.0),
            )
            return

    # Epic 4 drift 2: mark the wall-clock start of the "execution" phase
    # (distill → match → telegram), as distinct from the trigger fire
    # time. For Class A, `fired_at` is when Michael asked the question;
    # the execution phase starts after the listening window closes
    # (effectively: right now). For Class B, `fired_at` ≈ now. The NN11
    # p50 ≤2500ms budget is measured against execution_ms, not
    # total_e2e_ms (which would unfairly include the Class A window).
    execution_start_ts = time.time()

    outcome = await run_distill(
        _llm_call_json,
        state.distill_prompt_template,
        pre_trigger_buffer,
        listening_window_segments,
        trigger_class,
        trigger_phrase,
        timeout_s=timeout_s,
        max_context_tokens=max_ctx_tokens,
    )
    base_record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "origin": "trigger",
        "session_id": session_id,
        "trigger_attempt_id": trigger_attempt_id,
        "class": trigger_class,
        "phrase": trigger_phrase,
        "fired_at": fired_at,
        "execution_start_ts": execution_start_ts,
        "distill_latency_ms": outcome.get("distill_latency_ms"),
    }
    # Epic 3 drift 5: include listening window lifecycle metadata in the
    # distill record so DOGFOOD annotation can distinguish hard-cap from
    # silence-close from preempt-by-new-trigger, and see accumulated_count
    # for correlating "felt like the window was too short" against actual
    # content volume.
    if window_meta is not None:
        base_record["close_reason"] = window_meta.get("close_reason")
        base_record["closed_at"] = window_meta.get("closed_at")
        base_record["duration_s"] = window_meta.get("duration_s")
        base_record["accumulated_count"] = window_meta.get("accumulated_count")

    if outcome["ok"]:
        result = outcome["result"]
        log_latency(
            {
                **base_record,
                "event": "distill_success",
                "match_query": result.get("match_query"),
                "need_source": result.get("need_source"),
                "need_summary": result.get("need_summary"),
                "domain_signals": result.get("domain_signals"),
                "confidence": result.get("confidence"),
                "distill_retried": outcome.get("retried", False),
            }
        )
        log.info(
            "distill: session=%s class=%s phrase=%r latency=%dms source=%s conf=%.2f query=%r",
            session_id,
            trigger_class,
            trigger_phrase,
            outcome["distill_latency_ms"],
            result.get("need_source"),
            float(result.get("confidence", 0.0)),
            (result.get("match_query") or "")[:80],
        )

        # --- Epic 4 (US-010/011/012): confidence gate → match → attributed Telegram ---
        await _run_match_and_send(
            result=result,
            distill_latency_ms=outcome["distill_latency_ms"],
            trigger_class=trigger_class,
            trigger_phrase=trigger_phrase,
            session_id=session_id,
            fired_at=fired_at,
            base_record=base_record,
            execution_start_ts=execution_start_ts,
            trigger_attempt_id=trigger_attempt_id,
        )
    else:
        error = outcome.get("error", "unknown")
        event_name = {
            "timeout": "distill_timeout",
            "json_parse": "distill_failed",
            "schema": "distill_failed",
            "llm_error": "distill_failed",
        }.get(error, "distill_failed")
        # US-008 AC: "a second failure logs {event: 'distill_failed',
        # reason: 'json_parse'}". The canonical field name for the error
        # cause is `reason`, not `distill_error`. Checkpoint 3A blocker 2.
        log_latency(
            {
                **base_record,
                "event": event_name,
                "reason": error,
                "reason_detail": outcome.get("detail"),
            }
        )
        log.warning(
            "distill: session=%s class=%s phrase=%r FAILED (%s, %dms)",
            session_id,
            trigger_class,
            trigger_phrase,
            error,
            outcome.get("distill_latency_ms", 0),
        )


async def _run_match_and_send(
    *,
    result: dict,
    distill_latency_ms: int,
    trigger_class: str,
    trigger_phrase: str,
    session_id: str,
    fired_at: float,
    base_record: dict,
    execution_start_ts: float,
    trigger_attempt_id: str,
) -> None:
    """Epic 4 pipeline: confidence gate → people search → attributed
    Telegram send. Called from `_run_distill_task_body` after a
    successful distill. Silence-by-default applies at every gate:
    low-confidence suppression, no-match suppression, duplicate
    suppression, invalid attribution, and Telegram delivery failures
    are all logged to latency.jsonl but never propagate an error back
    to /segment or crash the task.

    Epic 4 drift fixes applied:
    - Drift 1: strict need_source validation (missing/unknown ->
      suppressed "invalid_need_source"), not a confident fallthrough
    - Drift 2: `execution_ms` separates the distill→telegram cost from
      the Class A listening window duration already baked into
      `total_e2e_ms`. NN11 p50 ≤2500ms is measured against execution_ms.
    - Drift 3: dedupe cache suppresses identical Telegrams within a 10s
      window so boardy-boardy double-fires don't spam the phone
    - Drift 4: `trigger_attempt_id` stamped on every record
    """
    from telegram_client import send_message, format_attributed_message  # lazy

    settings = _trigger_settings()
    confidence_floor = float(settings.get("confidence_floor", 0.55))
    confidence = float(result.get("confidence", 0.0))
    match_query = (result.get("match_query") or "").strip()
    need_summary = (result.get("need_summary") or "").strip()
    need_source_raw = result.get("need_source")

    # --- US-012: confidence gate ---
    if confidence < confidence_floor:
        log_latency(
            {
                **base_record,
                "event": "suppressed",
                "suppressed_reason": "low_confidence",
                "distill_confidence": round(confidence, 3),
                "confidence_floor": confidence_floor,
                "need_summary": need_summary,
                "match_query": match_query,
            }
        )
        log.info(
            "trigger SUPPRESSED (low_confidence): session=%s attempt=%s conf=%.2f floor=%.2f phrase=%r",
            session_id,
            trigger_attempt_id,
            confidence,
            confidence_floor,
            trigger_phrase,
        )
        return

    if not match_query:
        log_latency(
            {
                **base_record,
                "event": "suppressed",
                "suppressed_reason": "empty_query",
                "distill_confidence": round(confidence, 3),
            }
        )
        return

    # --- Epic 4 drift 1: strict need_source validation ---
    # Distillation's schema validator already enforces need_source in
    # {U,A,B}, but we gate again at the Epic 4 layer in case a future
    # refactor of distillation relaxes its validation. A confident
    # "They said: X" header with wrong attribution is worse than silence.
    if need_source_raw not in ("U", "A", "B"):
        log_latency(
            {
                **base_record,
                "event": "suppressed",
                "suppressed_reason": "invalid_need_source",
                "distill_confidence": round(confidence, 3),
                "need_source_raw": need_source_raw,
                "need_summary": need_summary,
                "match_query": match_query,
            }
        )
        log.warning(
            "trigger SUPPRESSED (invalid_need_source): session=%s attempt=%s got=%r phrase=%r",
            session_id,
            trigger_attempt_id,
            need_source_raw,
            trigger_phrase,
        )
        return
    need_source = need_source_raw

    # --- US-010: internal _handle_people_search call (no HTTP, no classify) ---
    # Use need_summary as the `speech` param and match_query as the
    # `search_text`. format_people_match doesn't reference `speech` in
    # its body (US-010 AC #5 traces this).
    # Pass trigger_attempt_id so the people-search log record is
    # joinable with the trigger_match_sent record under concurrent fires.
    try:
        match_response = await _handle_people_search(
            speech=need_summary,
            search_text=match_query,
            extract_ms=float(distill_latency_ms),
            t_start=fired_at,  # AC says t_start=trigger_fire_time
            top_k=3,
            origin="trigger",
            trigger_attempt_id=trigger_attempt_id,
        )
    except Exception as e:
        log.exception(
            "trigger match call failed: session=%s attempt=%s phrase=%r",
            session_id,
            trigger_attempt_id,
            trigger_phrase,
        )
        log_latency(
            {
                **base_record,
                "event": "match_failed",
                "reason": type(e).__name__,
                "reason_detail": str(e)[:200],
                "need_summary": need_summary,
                "match_query": match_query,
                "distill_confidence": round(confidence, 3),
            }
        )
        return

    match_body = match_response.match
    match_score = float(match_response.score or 0.0)

    # --- US-012: match score gate (explicit belt-and-suspenders) ---
    if not match_body or match_score < PEOPLE_THRESHOLD:
        log_latency(
            {
                **base_record,
                "event": "suppressed",
                "suppressed_reason": "low_match_score",
                "distill_confidence": round(confidence, 3),
                "match_score": round(match_score, 3),
                "people_threshold": PEOPLE_THRESHOLD,
                "need_summary": need_summary,
                "match_query": match_query,
            }
        )
        log.info(
            "trigger SUPPRESSED (low_match_score): session=%s attempt=%s score=%.2f threshold=%.2f phrase=%r",
            session_id,
            trigger_attempt_id,
            match_score,
            PEOPLE_THRESHOLD,
            trigger_phrase,
        )
        return

    # --- Epic 4 drift 3 (round 3): atomic check-reserve-send-rollback
    # under a shared asyncio lock. The entire critical section
    # [check dedupe → reserve hash → POST telegram → (on failure)
    # rollback reservation] happens inside the lock so a concurrent
    # coroutine waiting on the lock never observes a stale reservation
    # from a failed send. Without the rollback inside the lock, the
    # sequence would be: A reserves, awaits, fails; A releases lock;
    # B acquires lock, sees A's (not-yet-rolled-back) reservation,
    # suppresses; A rolls back (too late — B already suppressed).
    # Lazy-initialize the lock on first acquire because asyncio.Lock()
    # requires a running event loop.
    import asyncio as _asyncio  # noqa: PLC0415

    if state.telegram_send_lock is None:
        state.telegram_send_lock = _asyncio.Lock()
    send_outcome: dict = {}
    duplicate_suppressed = False
    async with state.telegram_send_lock:
        now_pre_send = time.time()
        # Dedupe check INSIDE the lock, against the current cache
        if _is_duplicate_recent_send(need_summary, match_body, now_pre_send):
            duplicate_suppressed = True
        else:
            # Reserve the hash BEFORE awaiting the POST. A coroutine
            # waiting on the lock will see this hash when it runs its
            # own dedupe check.
            _record_telegram_send(need_summary, match_body, now_pre_send)

            # --- US-011: attributed Telegram ---
            # POST happens under the lock so concurrent fires deliver
            # in well-defined arrival order rather than racing. The
            # try/except around the send is exception-safe cover for
            # the narrow case where send_message() raises (shouldn't
            # happen — telegram_client wraps httpx in its own try —
            # but rolling back on any exception keeps the cache clean
            # for waiting same-content coroutines).
            message_text = format_attributed_message(need_source, need_summary, match_body)
            try:
                send_outcome = await send_message(
                    TELEGRAM_BOT_TOKEN,
                    TELEGRAM_CHAT_ID,
                    message_text,
                    timeout_s=TELEGRAM_TIMEOUT_S,
                )
            except _asyncio.CancelledError:
                _rollback_telegram_reservation(need_summary, match_body)
                raise
            except Exception as send_exc:
                _rollback_telegram_reservation(need_summary, match_body)
                send_outcome = {
                    "ok": False,
                    "error": "send_raised",
                    "latency_ms": int((time.time() - now_pre_send) * 1000),
                    "detail": f"{type(send_exc).__name__}: {send_exc}",
                }
            else:
                # Normal-path rollback for a non-ok send_outcome. The
                # rollback helper is a list filter so calling it twice
                # is idempotent (already covered by the except clauses
                # above if the except ran).
                if not send_outcome.get("ok"):
                    _rollback_telegram_reservation(need_summary, match_body)
    # Lock released here.

    if duplicate_suppressed:
        log_latency(
            {
                **base_record,
                "event": "suppressed",
                "suppressed_reason": "duplicate_recent",
                "distill_confidence": round(confidence, 3),
                "match_score": round(match_score, 3),
                "need_summary": need_summary,
                "match_query": match_query,
                "dedupe_window_s": _TELEGRAM_DEDUPE_WINDOW_S,
            }
        )
        log.info(
            "trigger SUPPRESSED (duplicate_recent): session=%s attempt=%s phrase=%r",
            session_id,
            trigger_attempt_id,
            trigger_phrase,
        )
        return

    t_done = time.time()
    # Epic 4 drift 2: two distinct latency fields.
    # `total_e2e_ms` is wall-clock from trigger fire to send done — for
    # Class A, this includes the entire listening window (15-45s), so
    # it is not a useful performance budget, only a conversation-length
    # measurement. `execution_ms` excludes the listening window and is
    # the NN11 p50 ≤2500ms measurement.
    total_e2e_ms = int((t_done - fired_at) * 1000)
    execution_ms = int((t_done - execution_start_ts) * 1000)

    if send_outcome["ok"]:
        # Note: _record_telegram_send was already called inside the
        # lock above, BEFORE the await, to reserve the hash against
        # concurrent fires. We do NOT re-record here.
        log_latency(
            {
                **base_record,
                "event": "trigger_match_sent",
                "distill_confidence": round(confidence, 3),
                "confidence_floor": confidence_floor,
                "match_score": round(match_score, 3),
                "people_threshold": PEOPLE_THRESHOLD,
                "need_summary": need_summary,
                "match_query": match_query,
                "need_source": need_source,
                "telegram_message_id": send_outcome.get("message_id"),
                "telegram_latency_ms": send_outcome.get("latency_ms"),
                "total_e2e_ms": total_e2e_ms,
                "execution_ms": execution_ms,
                "match_source": match_response.source,
            }
        )
        log.info(
            "trigger MATCH SENT: session=%s attempt=%s phrase=%r exec=%dms e2e=%dms conf=%.2f score=%.2f msg_id=%s",
            session_id,
            trigger_attempt_id,
            trigger_phrase,
            execution_ms,
            total_e2e_ms,
            confidence,
            match_score,
            send_outcome.get("message_id"),
        )
    else:
        # Note: rollback already happened INSIDE the lock above, so a
        # waiting same-content coroutine sees the cleared cache.
        log_latency(
            {
                **base_record,
                "event": "telegram_fail",
                "reason": send_outcome.get("error"),
                "reason_detail": send_outcome.get("detail"),
                "distill_confidence": round(confidence, 3),
                "match_score": round(match_score, 3),
                "need_summary": need_summary,
                "match_query": match_query,
                "telegram_latency_ms": send_outcome.get("latency_ms"),
                "total_e2e_ms": total_e2e_ms,
                "execution_ms": execution_ms,
            }
        )
        log.warning(
            "trigger TELEGRAM FAILED: session=%s attempt=%s phrase=%r reason=%s",
            session_id,
            trigger_attempt_id,
            trigger_phrase,
            send_outcome.get("error"),
        )


# --- Lifespan ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    from sentence_transformers import SentenceTransformer

    log.info("Loading Qwen3-Embedding-0.6B from %s", MODEL_PATH)
    state.model = SentenceTransformer(MODEL_PATH)
    state.device = str(state.model.device)
    dim = state.model.get_embedding_dimension()
    log.info("Qwen3 model loaded on %s (dim=%d)", state.device, dim)

    # Load document index
    if os.path.exists(INDEX_PATH):
        state.index = faiss.read_index(INDEX_PATH)
        log.info("Document index loaded: %d vectors", state.index.ntotal)
    if os.path.exists(METADATA_PATH):
        with open(METADATA_PATH) as f:
            state.metadata = json.load(f)
    if os.path.exists(VECTOR_MAP_PATH):
        with open(VECTOR_MAP_PATH) as f:
            state.vector_map = json.load(f)

    # Load people index
    if os.path.exists(PEOPLE_INDEX_PATH):
        state.people_index = faiss.read_index(PEOPLE_INDEX_PATH)
        log.info("People index loaded: %d vectors", state.people_index.ntotal)
    else:
        log.info("No people index at %s — people FAISS search disabled", PEOPLE_INDEX_PATH)
    if os.path.exists(PEOPLE_METADATA_PATH):
        with open(PEOPLE_METADATA_PATH) as f:
            state.people_metadata = json.load(f)
    if os.path.exists(PEOPLE_VECTOR_MAP_PATH):
        with open(PEOPLE_VECTOR_MAP_PATH) as f:
            state.people_vector_map = json.load(f)

    # Load LinkedIn URL map (additive — pulled from Boardy PG, refreshed by
    # `scripts/export_linkedin_map.py`. Format: {person_id_str: linkedin_url}.
    # Lookup is by person_id from any FAISS or Zilliz hit; missing entries
    # silently fall through with no URL appended.)
    if os.path.exists(LINKEDIN_MAP_PATH):
        with open(LINKEDIN_MAP_PATH) as f:
            state.linkedin_by_pid = json.load(f)
        log.info("LinkedIn URL map loaded: %d entries", len(state.linkedin_by_pid))
    else:
        log.info("No linkedin map at %s — URLs will not be appended", LINKEDIN_MAP_PATH)

    # Connect to Zilliz (with timeout — pymilvus MilvusClient() does a blocking gRPC init
    # that can hang indefinitely on DNS/TLS issues, so never let it block sidecar startup)
    if ZILLIZ_URI and ZILLIZ_TOKEN:

        def _init_milvus():
            from pymilvus import MilvusClient

            return MilvusClient(uri=ZILLIZ_URI, token=ZILLIZ_TOKEN, timeout=5)

        try:
            state.zilliz_client = await asyncio.wait_for(
                asyncio.to_thread(_init_milvus), timeout=8.0
            )
            log.info("Zilliz connected at %s", ZILLIZ_URI[:40])
        except asyncio.TimeoutError:
            log.warning("Zilliz init timed out after 8s — Zilliz search disabled")
        except Exception as e:
            log.warning("Zilliz connection failed: %s", e)
    else:
        log.info("No Zilliz credentials — Zilliz search disabled")

    Path(LOG_PATH).parent.mkdir(parents=True, exist_ok=True)

    # --- Trigger pipeline init (Epic 1) ---
    # Load triggers.yaml; missing file is fine (empty phrase lists, default
    # settings), malformed file logs a warning and starts with defaults.
    loaded_triggers = _load_trigger_config()
    if loaded_triggers is None:
        log.error(
            "Trigger config at %s is malformed — starting with empty config",
            TRIGGER_CONFIG_PATH,
        )
        state.triggers = {"class_a": [], "class_b": [], "settings": dict(DEFAULT_TRIGGER_SETTINGS)}
    else:
        state.triggers = loaded_triggers
    state.trigger_config_mtime = _get_trigger_config_mtime()
    log.info(
        "Trigger config loaded: %d class_a, %d class_b, settings_keys=%d",
        len(state.triggers["class_a"]),
        len(state.triggers["class_b"]),
        len(state.triggers["settings"]),
    )

    # Hot-reload poller for triggers.yaml. Runs as a background task; on
    # mtime change, tries to load the new config and replaces state.triggers
    # if the load succeeds. If the load fails (malformed YAML), the previous
    # config is kept but mtime is updated anyway so we don't re-try every
    # 30s on a persistently broken file (user will see the warning once).
    async def _poll_trigger_config():
        while True:
            try:
                await asyncio.sleep(TRIGGER_CONFIG_POLL_INTERVAL_S)
                current_mtime = _get_trigger_config_mtime()
                if current_mtime == 0.0 or current_mtime == state.trigger_config_mtime:
                    continue
                new_config = _load_trigger_config()
                if new_config is None:
                    log.warning(
                        "Trigger config reload failed at mtime=%f — keeping previous config",
                        current_mtime,
                    )
                    state.trigger_config_mtime = current_mtime
                    continue
                state.triggers = new_config
                state.trigger_config_mtime = current_mtime
                log.info(
                    "Trigger config hot-reloaded (mtime=%f): %d class_a, %d class_b",
                    current_mtime,
                    len(new_config["class_a"]),
                    len(new_config["class_b"]),
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("Trigger config poller error: %s", e)

    asyncio.create_task(_poll_trigger_config())

    # Epic 3 listening-window watchdog. Runs every second, independently
    # of /segment, so the 4s-silence and 45s-hard-cap close conditions
    # fire even when no new segments arrive (e.g. the other person just
    # stops talking mid-window). Without this, a Class A window would
    # only close when a new segment landed, which can be arbitrarily far
    # in the future. Blocker caught by Checkpoint 3A code review.
    async def _watch_listening_window():
        while True:
            try:
                await asyncio.sleep(1.0)
                if state.active_window is None:
                    continue
                now = time.time()
                should_close, reason = _listening_window_should_close(now)
                if not should_close:
                    continue
                snapshot = _close_listening_window_and_distill(now, reason=reason or "unknown")
                if snapshot is None:
                    continue
                asyncio.create_task(
                    _run_distill_task(
                        snapshot["pre_trigger_buffer"],
                        snapshot["accumulated"],
                        snapshot["trigger_class"],
                        snapshot["trigger_phrase"],
                        state.session_id,
                        snapshot["started_at"],
                        _window_meta_from_snapshot(snapshot),
                        _mint_trigger_attempt_id(),
                    )
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("Listening window watchdog error: %s", e)

    asyncio.create_task(_watch_listening_window())

    # Epic 3 (US-008): load the distillation prompt template once at
    # lifespan startup. Cached in state.distill_prompt_template and used
    # by every /segment trigger fire that schedules a distill task. A
    # missing template is fatal — the trigger pipeline depends on it.
    try:
        from distillation import load_prompt_template  # lazy import

        state.distill_prompt_template = load_prompt_template()
        log.info(
            "Distillation prompt template loaded (%d chars)",
            len(state.distill_prompt_template),
        )
    except FileNotFoundError as e:
        log.error("Distillation prompt template not found: %s", e)
        state.distill_prompt_template = ""

    # Warm Gemma so the first real query doesn't eat a ~6s cold-load and
    # blow the 5s classifier timeout. Without this, the first /match of a
    # demo session falls through to type=document and returns the wrong
    # thing. Run fire-and-forget — failure here is not fatal.
    #
    # Epic 3 (US-009): warmup now issues a realistic distillation-shaped
    # JSON-mode call instead of just "ping". This primes Gemma's JSON
    # output path so the first real trigger fire doesn't pay a cold
    # JSON-mode initialization cost on top of the 2.0s distill budget.
    if TOPIC_EXTRACTION:

        async def _warm_gemma():
            t0 = time.time()
            try:
                # Step 1: basic warmup (cheap, covers raw model load)
                await _llm_call("ping", timeout=60.0)
                log.info("Gemma warmed (basic) in %.0fms", (time.time() - t0) * 1000)
                # Step 2: realistic distillation-shaped JSON-mode call.
                # Skip if the prompt template failed to load — in that
                # case the trigger pipeline is already broken and a
                # warmup is moot.
                if not state.distill_prompt_template:
                    log.warning("Gemma warm (distill): skipped — no prompt template")
                    return
                from distillation import build_prompt  # lazy import

                warm_context = (
                    "[U] so what do you do\n"
                    "[S] I build autonomous trading systems\n"
                    "[U] oh that's really cool, what kind of stuff\n"
                    "[S] mostly equities but we're moving into crypto now\n"
                    "[S] and honestly we're looking for seed investors\n"
                    "[S] who understand quant finance at the senior level"
                )
                warm_prompt = build_prompt(
                    state.distill_prompt_template,
                    warm_context,
                    "A",
                    "what do you do",
                )
                t1 = time.time()
                try:
                    await _llm_call_json(warm_prompt, timeout=10.0)
                    log.info(
                        "Gemma warmed (distill JSON) in %.0fms",
                        (time.time() - t1) * 1000,
                    )
                except Exception as e:
                    log.warning(
                        "Gemma warm (distill JSON) failed: %s — first real fire may be slower",
                        e,
                    )
            except Exception as e:
                log.warning("Gemma warm-up failed: %s", e)
            finally:
                # Flip the readiness flag regardless of whether warmup
                # succeeded. If it failed, the first real fire will hit
                # a cold Gemma, which is suboptimal but not silent —
                # the distill path still logs timeouts and errors. The
                # cold_start_not_ready suppression specifically covers
                # the window BEFORE warmup returned, not the "warmup
                # failed" case. Epic 4 drift 5 fix.
                state.warmup_complete = True
                log.info("Gemma warmup phase complete — trigger pipeline ready")

        asyncio.create_task(_warm_gemma())
    else:
        # TOPIC_EXTRACTION disabled — no warmup to wait for, mark ready.
        state.warmup_complete = True

    yield
    log.info("Shutting down sidecar")


app = FastAPI(title="Omi RAG Sidecar", lifespan=lifespan)


# --- LLM helpers ---


async def _llm_call(prompt: str, timeout: float = 5.0) -> str:
    import httpx

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                f"{OLLAMA_URL}/api/chat",
                json={
                    "model": OLLAMA_MODEL,
                    "messages": [{"role": "user", "content": prompt}],
                    "stream": False,
                    "think": False,
                    "options": {"temperature": 0},
                    # Pin Gemma in VRAM forever. Default is 5min — after that
                    # a cold reload takes ~6s, which blows both this function's
                    # 5s timeout AND the plugin's 5s sidecar timeout, causing
                    # fallback to type=document on the first query of any idle
                    # gap. ~2GB VRAM burn is trivial on a 32GB 5090.
                    "keep_alive": -1,
                },
            )
            if resp.status_code == 200:
                data = resp.json()
                if "message" in data:
                    return data["message"]["content"].strip()
                if "choices" in data and data["choices"]:
                    return data["choices"][0]["message"]["content"].strip()
    except Exception as e:
        log.warning("LLM call failed: %s", e)
    return ""


async def extract_and_classify(text: str) -> tuple[str, str]:
    """Extract topic AND classify as 'people' or 'document'. Single LLM call."""
    result = await _llm_call(
        "Analyze this spoken text. Return TWO lines:\n"
        "Line 1: The topic in 5-10 words\n"
        "Line 2: Either 'people' (if they're looking for a person/expert/contact) or 'document' (if they're asking about information/strategy/data)\n\n"
        "Examples:\n"
        "Text: 'looking for someone who can build AI chatbots' → Topic: AI chatbot developer\nType: people\n"
        "Text: 'how should we price the residency rooms' → Topic: residency room pricing strategy\nType: document\n"
        "Text: 'who invests in deep tech startups' → Topic: deep tech startup investor\nType: people\n"
        "Text: 'what did Henrik say about the pricing' → Topic: Henrik feedback on pricing\nType: document\n\n"
        f"Text: '{text}'\n\n"
        "Return ONLY the two lines, nothing else."
    )
    lines = [l.strip() for l in result.split("\n") if l.strip()]
    topic = ""
    query_type = "document"
    for line in lines:
        lower = line.lower()
        if lower.startswith("topic:"):
            topic = line.split(":", 1)[1].strip()
        elif lower.startswith("type:"):
            t = line.split(":", 1)[1].strip().lower()
            if "people" in t or "person" in t:
                query_type = "people"
        elif not topic:
            topic = line.lstrip("0123456789.-) ")
        elif "people" in lower or "person" in lower:
            query_type = "people"
    return topic or text, query_type


async def format_document_match(speech: str, chunk_text: str, source: str) -> str | None:
    result = await _llm_call(
        "You are a real-time knowledge assistant. Someone is speaking and a relevant document was found.\n\n"
        f'They said: "{speech}"\n\n'
        f"Matched document ({source}):\n{chunk_text[:500]}\n\n"
        "Write a single useful one-liner (under 100 chars) connecting what they said to the key insight. "
        "Be specific. No labels or prefixes."
    )
    return result.strip().strip('"') if result else None


async def format_people_match(speech: str, people: list[dict]) -> str | None:
    if not people:
        return None
    profiles = []
    for i, p in enumerate(people[:3], 1):
        name = p.get("name", "")
        if not name:
            continue  # skip Zilliz-only results without name resolution
        parts = [name]
        if p.get("title"):
            parts.append(f"— {p['title']}")
        if p.get("company"):
            parts.append(f"at {p['company']}")
        skills = p.get("skills", [])[:3]
        offers = p.get("offers", [])[:2]
        if offers:
            parts.append(f"| {', '.join(offers)}")
        elif skills:
            parts.append(f"| {', '.join(skills)}")
        # Deterministic LinkedIn URL append (not LLM-generated; safe).
        # Looked up by person_id from the additive map loaded at startup.
        url = state.linkedin_by_pid.get(str(p.get("person_id", "")))
        if url:
            parts.append(f"\n   {url}")
        profiles.append(f"{i}) {' '.join(parts)}")
    return "\n".join(profiles)


# --- Search functions ---


def search_document_faiss(query_vec: np.ndarray, top_k: int = 1) -> tuple[float, int, str]:
    """Search document FAISS index. Returns (score, chunk_idx, strategy)."""
    if state.index is None:
        return 0.0, -1, ""

    search_k = max(top_k * 5, 10)
    scores, indices = state.index.search(query_vec, search_k)

    best_score = 0.0
    best_chunk_idx = -1
    best_strategy = ""
    seen = set()

    for score, vec_idx in zip(scores[0], indices[0]):
        vec_idx = int(vec_idx)
        if vec_idx < 0:
            continue
        if state.vector_map and vec_idx < len(state.vector_map):
            m = state.vector_map[vec_idx]
            chunk_idx, strategy = m["chunk_idx"], m["strategy"]
        else:
            chunk_idx, strategy = vec_idx, "original"
        if chunk_idx in seen:
            continue
        seen.add(chunk_idx)
        if float(score) > best_score:
            best_score = float(score)
            best_chunk_idx = chunk_idx
            best_strategy = strategy
        if len(seen) >= top_k:
            break

    return best_score, best_chunk_idx, best_strategy


def search_people_faiss(query_vec: np.ndarray, top_k: int = 3) -> list[dict]:
    """Search people FAISS index. Returns list of {person meta + score}."""
    if state.people_index is None or state.people_metadata is None:
        return []

    search_k = max(top_k * 10, 30)
    scores, indices = state.people_index.search(query_vec, search_k)

    results = []
    seen_people = set()

    for score, vec_idx in zip(scores[0], indices[0]):
        vec_idx = int(vec_idx)
        if vec_idx < 0:
            continue
        if state.people_vector_map and vec_idx < len(state.people_vector_map):
            m = state.people_vector_map[vec_idx]
            person_idx = m["person_idx"]
        else:
            person_idx = vec_idx

        if person_idx in seen_people:
            continue
        seen_people.add(person_idx)

        if person_idx < len(state.people_metadata):
            meta = state.people_metadata[person_idx].copy()
            meta["score"] = float(score)
            results.append(meta)

        if len(results) >= top_k:
            break

    return results


async def search_people_zilliz(query_text: str, top_k: int = 5) -> list[dict]:
    """Search Boardy's Zilliz offers+needs collections with Qwen3 embeddings.

    Qwen3 is instruction-aware — the query text gets a task prefix on the
    query side only. This matches Boardy production's query-side usage in
    `app/db/graph_queries.py` and what Phase 0/1 eval tested.
    """
    if state.zilliz_client is None or state.model is None:
        return []

    try:
        query_vec = state.model.encode(
            [query_text], normalize_embeddings=True, prompt_name="query"
        ).tolist()

        results = []
        for collection in ["boardy_offers", "boardy_needs"]:
            try:
                hits = await asyncio.to_thread(
                    state.zilliz_client.search,
                    collection_name=collection,
                    data=query_vec,
                    limit=top_k,
                    output_fields=["person_id", "label", "canonical"],
                )
                if hits and hits[0]:
                    for hit in hits[0]:
                        results.append(
                            {
                                "person_id": hit["entity"].get("person_id", ""),
                                "label": hit["entity"].get("label", "")
                                or hit["entity"].get("canonical", ""),
                                "score": float(hit.get("distance", 0)),
                                "source": collection,
                            }
                        )
            except Exception as e:
                log.warning("Zilliz search on %s failed: %s", collection, e)

        # Deduplicate by person_id, keep best score
        seen = {}
        for r in results:
            pid = r["person_id"]
            if pid not in seen or r["score"] > seen[pid]["score"]:
                seen[pid] = r
        return sorted(seen.values(), key=lambda x: -x["score"])[:top_k]

    except Exception as e:
        log.warning("Zilliz search failed: %s", e)
        return []


def merge_people_results(
    faiss_results: list[dict], zilliz_results: list[dict], top_k: int = 3
) -> list[dict]:
    """Merge and deduplicate people results from FAISS and Zilliz."""
    # Build lookup by person_id from FAISS (has full metadata)
    by_person = {}
    for r in faiss_results:
        pid = r.get("person_id", "")
        if pid:
            by_person[pid] = r

    # Merge Zilliz results — add metadata from FAISS if available
    for r in zilliz_results:
        pid = r.get("person_id", "")
        if pid in by_person:
            # Keep the better score
            if r["score"] > by_person[pid].get("score", 0):
                by_person[pid]["score"] = r["score"]
                by_person[pid]["zilliz_label"] = r.get("label", "")
        else:
            # Zilliz-only result — no full metadata, use label as description
            label = r.get("label", "")
            by_person[pid] = {
                "person_id": pid,
                "name": "",  # unknown — will be skipped in formatting if empty
                "score": r["score"],
                "zilliz_label": label,
                "offers": [label] if label else [],
            }

    ranked = sorted(by_person.values(), key=lambda x: -x.get("score", 0))
    return ranked[:top_k]


# --- Helpers ---


def log_latency(entry: dict):
    try:
        with open(LOG_PATH, "a") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as e:
        log.warning("Failed to write latency log: %s", e)


def format_oneliner(metadata_entry: dict, score: float) -> str:
    title = metadata_entry.get("title", "")
    preview = metadata_entry.get("preview", "")
    file_path = metadata_entry.get("file_path", "")
    if file_path:
        parts = file_path.split("/")
        source_tag = (
            parts[1]
            if parts[0] == "reference-hub" and len(parts) > 1
            else parts[-1].replace(".md", "").replace("-", " ").replace("_", " ")
        )
    else:
        source_tag = ""
    text = preview.strip()
    if len(text) > 100:
        text = text[:97] + "..."
    if source_tag and text:
        return f"[{source_tag}] {text}"
    return text or title or file_path


# --- Models ---


class SegmentRequest(BaseModel):
    """Single Omi transcript segment forwarded by the plugin. Mirrors the
    fields Omi exposes per-segment in its webhook payload (speaker labels,
    is_user flag). `timestamp` is the segment's start time in seconds as
    reported by Omi; if not provided, the sidecar uses wall-clock now."""

    text: str
    is_user: bool
    timestamp: float | None = None
    speaker: str | None = None


class MatchRequest(BaseModel):
    text: str
    top_k: int = 1
    threshold: float | None = None


class MatchResponse(BaseModel):
    match: str | None
    match_type: str | None = None  # "document" or "people"
    source: str | None = None
    score: float | None = None
    latency_ms: float | None = None


class SearchRequest(BaseModel):
    text: str
    top_k: int = 6
    min_score: float = 0.30
    source_filter: list[str] | None = None


class SearchResult(BaseModel):
    title: str
    preview: str
    source: str
    source_id: str
    file_path: str
    score: float


class SearchResponse(BaseModel):
    results: list[SearchResult]
    latency_ms: dict


class PeopleSearchRequest(BaseModel):
    text: str
    top_k: int = 3
    min_score: float | None = None  # None → use PEOPLE_THRESHOLD


class PeerCandidate(BaseModel):
    person_id: str
    name: str
    title: str | None = None
    company: str | None = None
    score: float
    match_sources: list[str] = []
    offers: list[str] = []
    skills: list[str] = []
    zilliz_label: str | None = None
    linkedin_url: str | None = None


class PeopleSearchResponse(BaseModel):
    candidates: list[PeerCandidate]
    latency_ms: dict  # {"embed": float, "search": float, "total": float}


class HealthResponse(BaseModel):
    status: str
    index_size: int | None = None
    people_index_size: int | None = None
    device: str | None = None
    model: str | None = None
    model_dim: int | None = None
    zilliz_reachable: bool = False


# --- Endpoints ---


@app.get("/health", response_model=HealthResponse)
async def health():
    if state.model is None:
        return HealthResponse(status="loading")
    return HealthResponse(
        status="ready" if state.index else "no_index",
        index_size=state.index.ntotal if state.index else 0,
        people_index_size=state.people_index.ntotal if state.people_index else 0,
        device=state.device,
        model=os.path.basename(MODEL_PATH),
        model_dim=state.model.get_embedding_dimension() if state.model else None,
        zilliz_reachable=state.zilliz_client is not None,
    )


# --- Trigger pipeline endpoints (Epic 1) ---


@app.post("/segment")
async def ingest_segment(request: Request):
    """Accept a single Omi transcript segment from the plugin. Maintains a
    rolling buffer (eviction per settings.buffer_window_s) and session
    boundary (reset per settings.session_idle_timeout_s). Does not fire any
    match — that's Epic 2+. Returns buffer state for observability.

    Body is parsed manually (instead of via a typed parameter) so that
    malformed payloads return 400 with a logged error, rather than FastAPI's
    default 422. Per US-001 AC: log the error, respond 400, never crash."""
    # Manual parse → 400 on failure, with log line
    try:
        raw = await request.json()
    except json.JSONDecodeError as e:
        log.warning("segment: malformed JSON from %s: %s", request.client, e)
        raise HTTPException(status_code=400, detail="invalid JSON body") from e
    if not isinstance(raw, dict):
        log.warning(
            "segment: expected object, got %s from %s",
            type(raw).__name__,
            request.client,
        )
        raise HTTPException(status_code=400, detail="segment body must be an object")
    try:
        req = SegmentRequest.model_validate(raw)
    except ValidationError as e:
        log.warning("segment: validation failed from %s: %s", request.client, e.errors())
        raise HTTPException(status_code=400, detail="invalid segment payload") from e

    now = time.time()
    _maybe_reset_session(now)
    _evict_old_segments(now)

    # Store wall-clock arrival time as `ts`. This is the field used for
    # buffer eviction (`now - ts >= buffer_window_s`), and it MUST be in the
    # same time base as `time.time()`. Omi's `seg.start` (forwarded as
    # `req.timestamp` by the plugin) is a **relative offset** within the
    # Omi recording session, not a wall-clock epoch — using it here would
    # collapse the buffer to 1 entry because `15.0 < time.time() - 120`
    # evaluates True for any reasonable wall-clock. Omi's reported offset is
    # preserved in `omi_start` for downstream replay ordering if ever needed.
    state.rolling_buffer.append(
        {
            "session_id": state.session_id,
            "ts": now,
            "omi_start": req.timestamp,  # may be None; not used for eviction
            "text": req.text,
            "is_user": req.is_user,
            "speaker": req.speaker or "",
        }
    )
    state.last_segment_at = now

    # Per-segment structured log line — ensures session_id appears in logs
    # for observability (NN9 + US-001 AC "session_id included in log records").
    log.info(
        "segment session=%s is_user=%s buffer_size=%d text_len=%d",
        state.session_id,
        req.is_user,
        len(state.rolling_buffer),
        len(req.text),
    )

    # --- Listening window close check (BEFORE accumulation) ---
    # Epic 3 drift check 3B item 1: a non-user segment arriving on the
    # silence-close boundary must NOT revive a stale window. We check close
    # conditions against the old state first; if the window should already
    # be closed, close it, and the incoming segment then has no active
    # window to accumulate into (it becomes a plain rolling-buffer entry).
    closed_window_snapshot: dict | None = None
    if state.active_window is not None:
        should_close, reason = _listening_window_should_close(now)
        if should_close:
            closed_window_snapshot = _close_listening_window_and_distill(
                now, reason=reason or "unknown"
            )

    # --- Listening window accumulation (Epic 3 / US-007) ---
    # If a Class A listening window is still open after the close check
    # and this is a non-user segment, append it to the window's accumulated
    # content and update the silence timers. is_user segments are NOT added
    # — they represent Michael talking, not the answer to his question.
    if state.active_window is not None and not req.is_user:
        nonuser_entry = {
            "ts": now,
            "text": req.text,
            "is_user": False,
            "speaker": req.speaker or "",
        }
        state.active_window["accumulated"].append(nonuser_entry)
        if state.active_window["first_nonuser_segment_at"] is None:
            state.active_window["first_nonuser_segment_at"] = now
        state.active_window["last_nonuser_segment_at"] = now

    # --- Trigger detection (Epic 2 / US-004, US-005, US-006) ---
    # Run the detector on the just-arrived segment. Fires and cooldown
    # suppressions are logged to latency.jsonl with origin=trigger so
    # DOGFOOD review can filter trigger events from legacy /match entries.
    # Detection does NOT act on fires yet — listening windows (Epic 3),
    # distillation (Epic 3), match call (Epic 4), and Telegram delivery
    # (Epic 4) will hang off of the fire events emitted here.
    segment_for_detect = {
        "text": req.text,
        "is_user": req.is_user,
        "speaker": req.speaker or "",
        "ts": now,
    }
    detect_events = detect_triggers(segment_for_detect, state.triggers, now, state.cooldown_state)
    trigger_fires: list[dict] = []
    # Map detector `kind` → latency.jsonl `event` name. US-004/US-005 ACs
    # require `trigger_fire` / `cooldown_suppressed`; Epic 2 drift check 2B
    # added `blocklist_suppressed` and `substantial_portion_suppressed` so
    # DOGFOOD annotation can distinguish detector-saw-but-filtered from
    # detector-never-matched (NN9 observability).
    _KIND_TO_EVENT = {
        "fire": "trigger_fire",
        "cooldown_suppressed": "cooldown_suppressed",
        "blocklist_suppressed": "blocklist_suppressed",
        "substantial_portion_suppressed": "substantial_portion_suppressed",
    }
    for ev in detect_events:
        kind = ev.get("kind")
        if kind == "fire":
            trigger_fires.append(ev)
            log.info(
                "trigger FIRE session=%s class=%s phrase=%r score=%.1f",
                state.session_id,
                ev.get("class"),
                ev.get("phrase"),
                ev.get("fuzzy_score", 0.0),
            )
        elif kind == "cooldown_suppressed":
            log.info(
                "trigger SUPPRESSED session=%s class=%s phrase=%r reason=%s remaining=%.1fs",
                state.session_id,
                ev.get("class"),
                ev.get("phrase"),
                ev.get("suppressed_reason"),
                ev.get("cooldown_remaining_s", 0.0),
            )
        elif kind in ("blocklist_suppressed", "substantial_portion_suppressed"):
            log.info(
                "trigger FILTERED session=%s kind=%s class=%s phrase=%r reason=%s",
                state.session_id,
                kind,
                ev.get("class"),
                ev.get("phrase"),
                ev.get("suppressed_reason"),
            )
        # Log record shape matches US-004/US-005 acceptance criteria:
        # fires use `event: "trigger_fire"`, suppressions use
        # `event: "cooldown_suppressed"`, and both use top-level `class` and
        # `phrase` fields (not `trigger_class`/`trigger_phrase`).
        event_name = _KIND_TO_EVENT.get(kind, kind or "trigger_unknown")
        log_latency(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "origin": "trigger",
                "event": event_name,
                "session_id": state.session_id,
                "class": ev.get("class"),
                "phrase": ev.get("phrase"),
                "matched_text": ev.get("matched_text"),
                "fuzzy_score": round(float(ev.get("fuzzy_score", 0.0)), 1),
                "suppressed_reason": ev.get("suppressed_reason"),
                "cooldown_remaining_s": ev.get("cooldown_remaining_s"),
                "bypass_cooldown": ev.get("bypass_cooldown"),
                "is_user": req.is_user,
            }
        )

    # --- Epic 3 distillation scheduling ---
    # The distill call runs as a background task so /segment returns fast
    # (plugin has a 5s timeout on the forward call). Two paths:
    #   1. A Class A listening window just closed → distill its snapshot
    #      (pre-trigger buffer + accumulated non-user content).
    #   2. A Class B trigger just fired → snapshot the current rolling
    #      buffer and distill immediately (no listening window — Class B
    #      is the "act now" path, per US-005).
    # Class A fires here handle window open/replace, which may have also
    # enqueued a preempted-window distill via _close_listening_window_*.
    # Each entry: (pre_buf, lw_segs, trigger_class, trigger_phrase,
    # fired_at, window_meta_or_None, trigger_attempt_id). Every fire gets
    # a unique attempt_id at scheduling time so DOGFOOD annotation can
    # join all downstream records under concurrent fires (Epic 4 drift 4).
    distill_tasks: list = []
    # Schedule distill for a window that closed in the pre-detection check.
    if closed_window_snapshot is not None:
        distill_tasks.append(
            (
                closed_window_snapshot["pre_trigger_buffer"],
                closed_window_snapshot["accumulated"],
                closed_window_snapshot["trigger_class"],
                closed_window_snapshot["trigger_phrase"],
                closed_window_snapshot["started_at"],
                _window_meta_from_snapshot(closed_window_snapshot),
                _mint_trigger_attempt_id(),
            )
        )

    # Handle trigger fires: open Class A windows, snapshot+distill for Class B.
    for fire in trigger_fires:
        fire_class = fire.get("class")
        fire_phrase = fire.get("phrase") or ""
        if fire_class == "A":
            # Opening a new window may close an existing one — if so,
            # capture that snapshot and schedule its own distill.
            if state.active_window is not None:
                preempted = _close_listening_window_and_distill(
                    now, reason="preempted_by_new_trigger"
                )
                if preempted is not None:
                    distill_tasks.append(
                        (
                            preempted["pre_trigger_buffer"],
                            preempted["accumulated"],
                            preempted["trigger_class"],
                            preempted["trigger_phrase"],
                            preempted["started_at"],
                            _window_meta_from_snapshot(preempted),
                            _mint_trigger_attempt_id(),
                        )
                    )
            _open_listening_window(now, fire_phrase, "A")
        elif fire_class == "B":
            # Class B: snapshot the last 30s of rolling buffer and distill
            # immediately. No listening window; the need is whatever was
            # most recently expressed per US-005.
            pre_trigger = _snapshot_pre_trigger_buffer(now)
            distill_tasks.append(
                (pre_trigger, None, "B", fire_phrase, now, None, _mint_trigger_attempt_id())
            )

    # Fire-and-forget the distill tasks so /segment can return immediately.
    for pre_buf, lw_segs, tc, tp, fired_at, window_meta, attempt_id in distill_tasks:
        asyncio.create_task(
            _run_distill_task(
                pre_buf,
                lw_segs,
                tc,
                tp,
                state.session_id,
                fired_at,
                window_meta,
                attempt_id,
            )
        )

    return {
        "status": "ok",
        "session_id": state.session_id,
        "buffer_size": len(state.rolling_buffer),
        "trigger_fires": len(trigger_fires),
        "active_window": state.active_window is not None,
        "distill_tasks_scheduled": len(distill_tasks),
    }


@app.post("/debug/reset-cooldowns")
async def debug_reset_cooldowns():
    """Clear trigger-detection cooldown state. Gated by OMI_DEBUG_ENDPOINTS.
    Used by the Epic 2 smoke test to isolate test cases from one another
    without waiting out the full 20s class cooldown between assertions."""
    if not DEBUG_ENDPOINTS:
        raise HTTPException(404, "Not found")
    reset_trigger_cooldowns(state.cooldown_state)
    log.info("debug: cooldowns reset via /debug/reset-cooldowns")
    return {"status": "ok", "cooldown_state": dict(state.cooldown_state)}


@app.post("/debug/close-listening-window")
async def debug_close_listening_window():
    """Force-close the active listening window and schedule a distill task
    on its content. Gated by OMI_DEBUG_ENDPOINTS. Used by the Epic 3 smoke
    test to exercise the window-closure path without waiting out the
    45-second hard cap or contriving exact silence timings.

    Returns the window snapshot (pre_buffer_size + accumulated_count) for
    assertion, or `{window: null}` if no window was active."""
    if not DEBUG_ENDPOINTS:
        raise HTTPException(404, "Not found")
    if state.active_window is None:
        return {"window": None}
    now = time.time()
    snapshot = _close_listening_window_and_distill(now, reason="debug_force_close")
    if snapshot is None:
        return {"window": None}
    asyncio.create_task(
        _run_distill_task(
            snapshot["pre_trigger_buffer"],
            snapshot["accumulated"],
            snapshot["trigger_class"],
            snapshot["trigger_phrase"],
            state.session_id,
            snapshot["started_at"],
            _window_meta_from_snapshot(snapshot),
            _mint_trigger_attempt_id(),
        )
    )
    return {
        "window": {
            "close_reason": snapshot["close_reason"],
            "duration_s": snapshot["duration_s"],
            "trigger_phrase": snapshot["trigger_phrase"],
            "pre_trigger_buffer_size": len(snapshot["pre_trigger_buffer"]),
            "accumulated_count": snapshot["accumulated_count"],
        }
    }


@app.get("/debug/buffer")
async def debug_buffer():
    """Return the current rolling buffer + session state. Gated by
    OMI_DEBUG_ENDPOINTS=true — 404s otherwise because the buffer contains
    private conversation text and the sidecar is tailnet-reachable."""
    if not DEBUG_ENDPOINTS:
        raise HTTPException(404, "Not found")
    # Listening window state is epic 3 — included so the smoke test can
    # assert open/accumulated/close behavior without reaching into private
    # state directly.
    window_snapshot = None
    if state.active_window is not None:
        aw = state.active_window
        window_snapshot = {
            "started_at": aw["started_at"],
            "trigger_class": aw["trigger_class"],
            "trigger_phrase": aw["trigger_phrase"],
            "pre_trigger_buffer_size": len(aw["pre_trigger_buffer"]),
            "first_nonuser_segment_at": aw["first_nonuser_segment_at"],
            "last_nonuser_segment_at": aw["last_nonuser_segment_at"],
            "accumulated_count": len(aw["accumulated"]),
        }
    return {
        "session_id": state.session_id,
        "last_segment_at": state.last_segment_at,
        "buffer_size": len(state.rolling_buffer),
        "buffer": state.rolling_buffer,
        "trigger_config": {
            "class_a_phrases": len(state.triggers.get("class_a", [])),
            "class_b_phrases": len(state.triggers.get("class_b", [])),
            "settings": state.triggers.get("settings", {}),
            "mtime": state.trigger_config_mtime,
        },
        "cooldown_state": dict(state.cooldown_state),
        "active_window": window_snapshot,
    }


@app.post("/match", response_model=MatchResponse)
async def match(req: MatchRequest):
    if state.model is None or state.index is None:
        raise HTTPException(503, "Model or index not loaded")

    t_start = time.time()
    text = req.text.strip()
    if not text:
        return MatchResponse(match=None)

    threshold = req.threshold if req.threshold is not None else MATCH_THRESHOLD

    # Step 1: Extract topic + classify (single LLM call)
    search_text = text
    query_type = "document"
    extract_ms = 0.0
    if TOPIC_EXTRACTION:
        t_extract = time.time()
        search_text, query_type = await extract_and_classify(text)
        extract_ms = (time.time() - t_extract) * 1000
        log.info(
            "Classified in %.0fms: '%s' → topic='%s', type=%s",
            extract_ms,
            text[:40],
            search_text,
            query_type,
        )

    # Step 2: Route to appropriate search
    if query_type == "people":
        return await _handle_people_search(text, search_text, extract_ms, t_start, req.top_k)
    else:
        return await _handle_document_search(text, search_text, extract_ms, t_start, threshold)


async def _handle_people_search(
    speech: str,
    search_text: str,
    extract_ms: float,
    t_start: float,
    top_k: int,
    origin: str = "legacy_match",
    trigger_attempt_id: str | None = None,
) -> MatchResponse:
    """Handle people-type queries: search FAISS + Zilliz, merge, format.

    `origin` disambiguates trigger-pipeline calls from legacy /match
    HTTP calls in latency.jsonl, per US-010 AC + NN9. Defaults to
    "legacy_match" so existing /match callers automatically get the
    right tag.

    `trigger_attempt_id` is Epic 4 drift 4: when called from the
    trigger pipeline, every record stamps this id so DOGFOOD annotation
    can join the people-search record with the downstream
    trigger_match_sent / suppressed records under concurrent fires.
    None for legacy callers.
    """
    t_search = time.time()

    query_vec = state.model.encode([search_text], normalize_embeddings=True, prompt_name="query")
    query_vec = np.array(query_vec, dtype=np.float32)

    # Run FAISS and Zilliz in parallel
    faiss_task = asyncio.to_thread(search_people_faiss, query_vec, top_k * 2)
    zilliz_task = search_people_zilliz(search_text, top_k * 2)
    faiss_results, zilliz_results = await asyncio.gather(faiss_task, zilliz_task)

    search_ms = (time.time() - t_search) * 1000

    # Merge results
    merged = merge_people_results(faiss_results, zilliz_results, top_k=3)

    # Filter by threshold
    merged = [p for p in merged if p.get("score", 0) >= PEOPLE_THRESHOLD]

    if not merged:
        total_ms = (time.time() - t_start) * 1000
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "origin": origin,
            "type": "people",
            "extract_ms": round(extract_ms, 1),
            "search_ms": round(search_ms, 1),
            "total_sidecar_ms": round(total_ms, 1),
            "match_score": 0,
            "query_preview": speech[:60],
            "search_query": search_text[:60],
            "faiss_results": len(faiss_results),
            "zilliz_results": len(zilliz_results),
        }
        if trigger_attempt_id is not None:
            record["trigger_attempt_id"] = trigger_attempt_id
        log_latency(record)
        return MatchResponse(match=None, match_type="people", latency_ms=round(total_ms, 1))

    # Format top 3
    t_format = time.time()
    oneliner = await format_people_match(speech, merged)
    format_ms = (time.time() - t_format) * 1000

    total_ms = (time.time() - t_start) * 1000
    best_score = merged[0].get("score", 0)

    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "origin": origin,
        "type": "people",
        "extract_ms": round(extract_ms, 1),
        "search_ms": round(search_ms, 1),
        "format_ms": round(format_ms, 1),
        "total_sidecar_ms": round(total_ms, 1),
        "match_score": round(best_score, 3),
        "query_preview": speech[:60],
        "search_query": search_text[:60],
        "top_match": merged[0].get("name", "?"),
        "faiss_results": len(faiss_results),
        "zilliz_results": len(zilliz_results),
    }
    if trigger_attempt_id is not None:
        record["trigger_attempt_id"] = trigger_attempt_id
    log_latency(record)

    return MatchResponse(
        match=oneliner,
        match_type="people",
        source="boardy",
        score=round(best_score, 3),
        latency_ms=round(total_ms, 1),
    )


async def _handle_document_search(
    speech: str, search_text: str, extract_ms: float, t_start: float, threshold: float
) -> MatchResponse:
    """Handle document-type queries: search document FAISS, format."""
    t_embed = time.time()
    query_vec = state.model.encode([search_text], normalize_embeddings=True, prompt_name="query")
    query_vec = np.array(query_vec, dtype=np.float32)
    embed_ms = (time.time() - t_embed) * 1000

    t_search = time.time()
    best_score, best_chunk_idx, best_strategy = search_document_faiss(query_vec)
    search_ms = (time.time() - t_search) * 1000

    total_ms = (time.time() - t_start) * 1000

    log_latency(
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "type": "document",
            "extract_ms": round(extract_ms, 1),
            "embed_ms": round(embed_ms, 1),
            "search_ms": round(search_ms, 1),
            "total_sidecar_ms": round(total_ms, 1),
            "match_score": round(best_score, 3),
            "match_strategy": best_strategy,
            "match_source": state.metadata[best_chunk_idx].get("file_path", "")
            if best_chunk_idx >= 0
            else "",
            "query_preview": speech[:60],
            "search_query": search_text[:60] if search_text != speech else "",
        }
    )

    if best_score < threshold or best_chunk_idx < 0:
        return MatchResponse(match=None, match_type="document", latency_ms=round(total_ms, 1))

    meta = state.metadata[best_chunk_idx]

    if TOPIC_EXTRACTION:
        t_format = time.time()
        oneliner = await format_document_match(
            speech, meta.get("preview", ""), meta.get("file_path", "")
        )
        format_ms = (time.time() - t_format) * 1000
        log.info("Formatted in %.0fms: %s", format_ms, oneliner)
        if not oneliner:
            oneliner = format_oneliner(meta, best_score)
    else:
        oneliner = format_oneliner(meta, best_score)

    return MatchResponse(
        match=oneliner,
        match_type="document",
        source=meta.get("file_path"),
        score=round(best_score, 3),
        latency_ms=round(total_ms, 1),
    )


@app.post("/search", response_model=SearchResponse)
async def search(req: SearchRequest) -> SearchResponse:
    """Retrieval endpoint over the document FAISS index with optional
    source filtering. Unlike /match (which formats a one-liner for voice),
    /search returns raw ranked chunks for callers that assemble their own
    prompts (e.g., SQ Content Writer pulling testimonials at draft time).
    """
    if state.model is None or state.index is None:
        raise HTTPException(503, "Model or index not loaded")

    text = req.text.strip()
    if not text:
        return SearchResponse(results=[], latency_ms={"embed": 0.0, "search": 0.0})

    t_embed = time.time()
    query_vec = state.model.encode([text], normalize_embeddings=True, prompt_name="query")
    query_vec = np.array(query_vec, dtype=np.float32)
    embed_ms = (time.time() - t_embed) * 1000

    t_search = time.time()
    if req.source_filter:
        search_k = state.index.ntotal
    else:
        search_k = min(max(req.top_k * 8, 40), state.index.ntotal)
    scores, indices = state.index.search(query_vec, search_k)

    seen_chunks: set[int] = set()
    results: list[SearchResult] = []

    for score, vec_idx in zip(scores[0], indices[0]):
        vec_idx = int(vec_idx)
        if vec_idx < 0 or float(score) < req.min_score:
            continue

        if state.vector_map and vec_idx < len(state.vector_map):
            chunk_idx = state.vector_map[vec_idx].get("chunk_idx", vec_idx)
        else:
            chunk_idx = vec_idx

        if chunk_idx in seen_chunks:
            continue
        seen_chunks.add(chunk_idx)

        if chunk_idx >= len(state.metadata):
            continue
        meta = state.metadata[chunk_idx]

        meta_source = meta.get("source", "")
        if not meta_source:
            fp = meta.get("file_path", "")
            parts = fp.split("/", 2)
            if len(parts) >= 2 and parts[0] == "reference-hub":
                meta_source = parts[1]

        if req.source_filter and meta_source not in req.source_filter:
            continue

        source_id = meta.get("source_id", "")
        if not source_id:
            fp = meta.get("file_path", "")
            parts = fp.split("/", 2)
            if len(parts) >= 3 and parts[0] == "reference-hub":
                source_id = parts[2]

        results.append(
            SearchResult(
                title=meta.get("title", "") or "",
                preview=meta.get("preview", "")[:500],
                source=meta_source,
                source_id=source_id,
                file_path=meta.get("file_path", "") or "",
                score=float(score),
            )
        )

        if len(results) >= req.top_k:
            break

    search_ms = (time.time() - t_search) * 1000
    return SearchResponse(
        results=results,
        latency_ms={"embed": round(embed_ms, 1), "search": round(search_ms, 1)},
    )


@app.post("/search/people", response_model=PeopleSearchResponse)
async def search_people(req: PeopleSearchRequest) -> PeopleSearchResponse:
    """Structured people retrieval — counterpart to /search for documents.

    Skips the /match topic classifier (caller already knows it's a people
    query) and the one-liner formatter (caller assembles its own prompt,
    e.g. SQ Content Writer offering a named-peer intro in a draft email).

    Returns ranked candidates from FAISS + Zilliz merged via
    merge_people_results, with LinkedIn URLs attached from the additive map.
    """
    if state.model is None:
        raise HTTPException(503, "Model not loaded")

    t_start = time.time()
    text = req.text.strip()
    if not text:
        return PeopleSearchResponse(
            candidates=[],
            latency_ms={"embed": 0.0, "search": 0.0, "total": 0.0},
        )

    threshold = req.min_score if req.min_score is not None else PEOPLE_THRESHOLD

    t_embed = time.time()
    query_vec = state.model.encode(
        [text], normalize_embeddings=True, prompt_name="query"
    )
    query_vec = np.array(query_vec, dtype=np.float32)
    embed_ms = (time.time() - t_embed) * 1000

    t_search = time.time()
    faiss_task = asyncio.to_thread(search_people_faiss, query_vec, req.top_k * 2)
    zilliz_task = search_people_zilliz(text, req.top_k * 2)
    faiss_results, zilliz_results = await asyncio.gather(faiss_task, zilliz_task)
    search_ms = (time.time() - t_search) * 1000

    merged = merge_people_results(faiss_results, zilliz_results, top_k=req.top_k)
    merged = [p for p in merged if p.get("score", 0) >= threshold]

    candidates: list[PeerCandidate] = []
    for p in merged[: req.top_k]:
        pid = str(p.get("person_id", ""))
        if not pid or not p.get("name"):
            continue
        candidates.append(
            PeerCandidate(
                person_id=pid,
                name=p.get("name", ""),
                title=p.get("title"),
                company=p.get("company"),
                score=float(p.get("score", 0.0)),
                match_sources=list(p.get("match_sources", []) or []),
                offers=list(p.get("offers", []) or [])[:5],
                skills=list(p.get("skills", []) or [])[:5],
                zilliz_label=p.get("zilliz_label"),
                linkedin_url=state.linkedin_by_pid.get(pid),
            )
        )

    total_ms = (time.time() - t_start) * 1000
    return PeopleSearchResponse(
        candidates=candidates,
        latency_ms={
            "embed": round(embed_ms, 1),
            "search": round(search_ms, 1),
            "total": round(total_ms, 1),
        },
    )


# --- Reindex ---

_reindex_lock = threading.Lock()


@app.post("/reindex")
async def reindex():
    if not _reindex_lock.acquire(blocking=False):
        raise HTTPException(409, "Reindex already in progress")
    try:
        from indexer_v2 import build_index

        build_index(MODEL_PATH, os.path.dirname(INDEX_PATH))
        state.index = faiss.read_index(INDEX_PATH)
        with open(METADATA_PATH) as f:
            state.metadata = json.load(f)
        if os.path.exists(VECTOR_MAP_PATH):
            with open(VECTOR_MAP_PATH) as f:
                state.vector_map = json.load(f)
        return {"status": "ok", "chunks_indexed": state.index.ntotal}
    finally:
        _reindex_lock.release()
