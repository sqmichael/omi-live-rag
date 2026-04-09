"""
Distillation module for the Omi RAG trigger pipeline (Epic 3).

Converts raw rolling-buffer + listening-window segments into structured
match queries for the downstream people-matcher. Single prompt template
(`prompts/distillation_v1.txt`), Gemma E2B via Ollama JSON mode, one
retry on parse failure, 2.0s httpx timeout.

Design constraints (from backlog US-008 + judge packet NN11):
  - Context format: `[U] text` for is_user=True, `[S] text` for is_user=False
  - 1500-token cap on context (drop oldest segments if over)
  - JSON schema: {match_query, need_source, need_summary, domain_signals, confidence}
  - Gemma E2B wraps JSON in markdown fences even with format:"json", so
    strip fences before json.loads (observed during OQ-02 spike)
  - One retry on parse failure with "return valid JSON, no markdown"
    re-prompt. A second failure logs distill_failed and aborts.
  - 2.0s timeout matches the budget tightened after OQ-02 measured warm
    distillation at ~640ms on a 600-token prompt

This module does NO IO beyond the llm_call callable passed in. The caller
(sidecar/main.py) is responsible for:
  - building the prompt context from state.rolling_buffer and
    state.active_window
  - running distill() as a background task so /segment returns fast
  - logging the result to latency.jsonl
  - scheduling the downstream match call (Epic 4)
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)


# Rough char→token approximation: Gemma tokenizes ~4 chars per token on
# English prose. Converting 1500 tokens → 6000 chars avoids a tiktoken
# dependency for a non-critical cap. The 1500 cap is itself a safety margin
# — Gemma E2B's context is ~8k — so a 20% approximation error is fine.
_CHARS_PER_TOKEN = 4


# Expected JSON schema fields. `parse_distill_response` rejects any
# response missing a required field or with a wrong type.
_REQUIRED_FIELDS: tuple[tuple[str, type | tuple[type, ...]], ...] = (
    ("match_query", str),
    ("need_source", str),
    ("need_summary", str),
    ("domain_signals", list),
    ("confidence", (int, float)),
)
_VALID_NEED_SOURCES: frozenset[str] = frozenset({"U", "A", "B", "S"})


def load_prompt_template(prompts_dir: str | None = None) -> str:
    """Load the distillation prompt template. Default: sibling `prompts/`
    directory of this file."""
    if prompts_dir is None:
        prompts_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts")
    path = os.path.join(prompts_dir, "distillation_v1.txt")
    with open(path) as f:
        return f.read()


def format_context(
    pre_trigger_segments: list[dict],
    listening_window_segments: list[dict] | None,
    max_tokens: int = 1500,
) -> str:
    """Format a list of segments into the `[U|S] text` context string.

    `pre_trigger_segments` are the rolling-buffer entries leading up to the
    trigger. `listening_window_segments` (optional, Class A only) are the
    non-user segments accumulated after the trigger fired; they are appended
    in order.

    If the total formatted context exceeds `max_tokens * _CHARS_PER_TOKEN`
    characters, oldest pre-trigger segments are dropped first (listening
    window is preserved). Returns the formatted string.
    """
    pre = list(pre_trigger_segments)
    lw = list(listening_window_segments or [])

    def _fmt(seg: dict) -> str:
        tag = "[U]" if seg.get("is_user") else "[S]"
        text = (seg.get("text") or "").strip()
        return f"{tag} {text}"

    cap_chars = max_tokens * _CHARS_PER_TOKEN
    lw_lines = [_fmt(s) for s in lw]
    lw_text = "\n".join(lw_lines)
    lw_len = len(lw_text) + (1 if lw_text else 0)  # +1 for the joining newline

    # Budget for pre-trigger lines = cap - (listening window + headers).
    pre_budget = cap_chars - lw_len
    if pre_budget <= 0:
        # Listening window alone already fills the budget — keep only the
        # listening window (best effort; oldest-first truncation of LW itself).
        return _truncate_oldest(lw_lines, cap_chars)

    pre_lines = [_fmt(s) for s in pre]
    pre_trimmed = _truncate_oldest(pre_lines, pre_budget)
    parts = [p for p in (pre_trimmed, lw_text) if p]
    return "\n".join(parts)


def _truncate_oldest(lines: list[str], cap_chars: int) -> str:
    """Join lines with newlines, dropping from the front until total length
    is within cap_chars. Returns the joined string."""
    if not lines:
        return ""
    # Start with all lines, drop from the front.
    kept = list(lines)
    while kept and (sum(len(l) for l in kept) + len(kept) - 1) > cap_chars:
        kept.pop(0)
    return "\n".join(kept)


def build_prompt(
    template: str,
    context: str,
    trigger_class: str,
    trigger_phrase: str,
) -> str:
    """Substitute context + trigger into the prompt template. Uses simple
    `.format()` on the three placeholders — the template must not contain
    other stray `{...}` outside of the JSON schema example block (which uses
    `{{...}}` to escape)."""
    return template.format(
        context=context,
        trigger_class=trigger_class,
        trigger_phrase=trigger_phrase,
    )


def strip_code_fences(raw: str) -> str:
    """Strip a leading ```json or ``` and a trailing ``` from the LLM
    response. Whitespace-tolerant. If there are no fences, returns the
    original string unchanged.

    Gemma E2B returns markdown-wrapped JSON even when `format: "json"` is
    set on the Ollama request — this was observed during the OQ-02 latency
    spike on 2026-04-08. Without this strip, `json.loads` raises
    JSONDecodeError on the leading backtick."""
    s = raw.strip()
    if not s:
        return s
    # Match ``` optionally followed by a language tag (e.g. json) and a newline,
    # then capture everything up to the closing ```
    fence_re = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)
    m = fence_re.match(s)
    if m:
        return m.group(1).strip()
    return s


def parse_distill_response(raw: str) -> dict[str, Any] | None:
    """Strip code fences, parse JSON, validate schema. Returns the parsed
    dict on success, or None on any failure (with a log line). Callers
    should treat None as 'retry once, then abort'."""
    stripped = strip_code_fences(raw)
    if not stripped:
        log.warning("distill: empty response after fence strip")
        return None
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError as e:
        log.warning("distill: JSON parse failed: %s (raw[:200]=%r)", e, stripped[:200])
        return None
    if not isinstance(data, dict):
        log.warning("distill: response is not a JSON object: %r", type(data).__name__)
        return None
    for field, expected_type in _REQUIRED_FIELDS:
        if field not in data:
            log.warning("distill: missing required field %r (keys=%r)", field, list(data.keys()))
            return None
        if not isinstance(data[field], expected_type):
            log.warning(
                "distill: field %r has wrong type %s (expected %r)",
                field,
                type(data[field]).__name__,
                expected_type,
            )
            return None
    # Normalize need_source: strip whitespace, uppercase, map Gemma's [S]
    # speaker label echo to the canonical "A" value. Do this BEFORE validation
    # so that "s", " S ", "[S]" all resolve correctly.
    raw_source = str(data.get("need_source", "")).strip().upper()
    if raw_source in ("S", "[S]"):
        raw_source = "A"
    data["need_source"] = raw_source
    if data["need_source"] not in _VALID_NEED_SOURCES:
        log.warning("distill: need_source %r not in %s", data["need_source"], _VALID_NEED_SOURCES)
        return None
    confidence = float(data["confidence"])
    if not (0.0 <= confidence <= 1.0):
        log.warning("distill: confidence %r out of [0,1]", confidence)
        return None
    # Normalize confidence to a plain float so downstream code doesn't trip
    # on JSON's int/float ambiguity.
    data["confidence"] = confidence
    return data


async def distill(
    llm_call_json: Callable[[str, float], Awaitable[str]],
    template: str,
    pre_trigger_segments: list[dict],
    listening_window_segments: list[dict] | None,
    trigger_class: str,
    trigger_phrase: str,
    timeout_s: float = 2.0,
    max_context_tokens: int = 1500,
) -> dict[str, Any]:
    """Run the full distillation pipeline: format context, build prompt,
    call Gemma, parse, retry once on parse failure, return structured result.

    The `llm_call_json` callable must accept (prompt, timeout) and return
    the raw model text. It is expected to raise on timeout or network error
    — distill() catches and returns a `{"error": ...}` dict.

    Returns one of:
      {"ok": True, "result": {match_query, need_source, need_summary,
         domain_signals, confidence}, "distill_latency_ms": N,
         "retried": bool}
      {"ok": False, "error": "timeout", "distill_latency_ms": N}
      {"ok": False, "error": "json_parse", "distill_latency_ms": N}
      {"ok": False, "error": "schema", "distill_latency_ms": N}
      {"ok": False, "error": "llm_error", "distill_latency_ms": N, "detail": str}

    The caller logs one latency.jsonl record from this result.
    """
    t0 = time.time()
    context = format_context(
        pre_trigger_segments,
        listening_window_segments,
        max_tokens=max_context_tokens,
    )
    prompt = build_prompt(template, context, trigger_class, trigger_phrase)
    raw: str = ""
    retried = False
    try:
        raw = await llm_call_json(prompt, timeout_s)
    except Exception as e:  # includes httpx.ReadTimeout, ConnectError, etc.
        # Distinguish timeout from other errors so the log is actionable.
        # The import-level `TimeoutError` covers asyncio; httpx raises
        # `ReadTimeout` which subclasses `TimeoutError` in newer httpx but
        # we check by name to be safe across versions.
        err_name = type(e).__name__
        latency_ms = int((time.time() - t0) * 1000)
        if "Timeout" in err_name or isinstance(e, TimeoutError):
            log.warning("distill: LLM call timed out after %dms (%s)", latency_ms, err_name)
            return {"ok": False, "error": "timeout", "distill_latency_ms": latency_ms}
        log.warning("distill: LLM call failed: %s (%s) after %dms", e, err_name, latency_ms)
        return {
            "ok": False,
            "error": "llm_error",
            "distill_latency_ms": latency_ms,
            "detail": f"{err_name}: {e}",
        }

    parsed = parse_distill_response(raw)
    if parsed is None:
        # Retry ONCE with a clarifying "no markdown" re-prompt. The retry
        # budget is strictly the REMAINING time from the overall timeout,
        # with a small floor (50ms) to avoid rejecting near-zero retries
        # outright. Checkpoint 3A non-blocker fix: the previous 0.3s floor
        # could push total distill time past the configured timeout_s
        # contract (e.g. 1.9s first call + 0.3s retry = 2.2s > 2.0s
        # budget). Respect the overall cap.
        retried = True
        elapsed = time.time() - t0
        remaining = timeout_s - elapsed
        retry_budget = max(0.05, remaining)
        retry_prompt = (
            prompt
            + "\n\nIMPORTANT: Your previous response was not valid JSON. "
            "Return ONLY the JSON object with the fields shown above. "
            "Do NOT include markdown code fences, explanations, or any prose."
        )
        try:
            raw2 = await llm_call_json(retry_prompt, retry_budget)
        except Exception as e:
            latency_ms = int((time.time() - t0) * 1000)
            err_name = type(e).__name__
            if "Timeout" in err_name or isinstance(e, TimeoutError):
                log.warning(
                    "distill: retry timed out after %dms total (%s)", latency_ms, err_name
                )
                return {"ok": False, "error": "timeout", "distill_latency_ms": latency_ms}
            log.warning(
                "distill: retry LLM call failed: %s (%s) after %dms total",
                e,
                err_name,
                latency_ms,
            )
            return {
                "ok": False,
                "error": "llm_error",
                "distill_latency_ms": latency_ms,
                "detail": f"{err_name}: {e}",
            }
        parsed = parse_distill_response(raw2)
        if parsed is None:
            latency_ms = int((time.time() - t0) * 1000)
            log.warning("distill: JSON parse failed after retry (total %dms)", latency_ms)
            return {
                "ok": False,
                "error": "json_parse",
                "distill_latency_ms": latency_ms,
            }

    latency_ms = int((time.time() - t0) * 1000)
    return {
        "ok": True,
        "result": parsed,
        "distill_latency_ms": latency_ms,
        "retried": retried,
    }
