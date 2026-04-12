"""
Telegram Bot API client for the Omi RAG sidecar (Epic 4 / US-011).

Moved from the plugin per US-003 (plugin is a dumb pipe, sidecar owns the
full trigger-to-delivery pipeline). Single function: async `send_message`
that posts a text message to a chat via the Bot API. Failures are logged
but do not raise — the caller (typically `_run_distill_task_body`)
treats Telegram as a best-effort side effect and continues.

Env:
  TELEGRAM_BOT_TOKEN — bot token from @BotFather (required)
  TELEGRAM_CHAT_ID   — destination chat id (required)

These were previously plugin env; they live on the sidecar host now. The
move was explicitly planned in the Epic 1 judge packet. During deployment,
both variables MUST be set on the sidecar before removing them from the
plugin env, to avoid a window where neither side holds the token.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)


TELEGRAM_API_BASE = "https://api.telegram.org"


async def send_message(
    bot_token: str,
    chat_id: str,
    text: str,
    timeout_s: float = 5.0,
    disable_web_page_preview: bool = True,
) -> dict[str, Any]:
    """POST a Telegram Bot API sendMessage. Returns a result dict:

      {"ok": True, "message_id": N, "latency_ms": M}
      {"ok": False, "error": "missing_credentials" | "http_<code>" | "network" | "timeout" | "bad_response",
       "latency_ms": M, "detail": str}

    Never raises. The caller is expected to log the result to
    latency.jsonl as a `telegram_ok` or `telegram_fail` event.

    `disable_web_page_preview=True` keeps LinkedIn URLs from auto-rendering
    a large preview card below the match — the numbered list format
    already links them inline so the preview is just noise.
    """
    import time  # noqa: PLC0415 (lazy so import-time is free)

    t0 = time.time()

    if not bot_token or not chat_id:
        return {
            "ok": False,
            "error": "missing_credentials",
            "latency_ms": 0,
            "detail": "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set",
        }

    try:
        import httpx  # noqa: PLC0415
    except ImportError as e:
        # Distinct from "network" so DOGFOOD annotation can tell
        # "httpx not installed on the sidecar host" from "Telegram
        # unreachable". Caught by Checkpoint 4A non-blocker.
        return {
            "ok": False,
            "error": "missing_dependency",
            "latency_ms": 0,
            "detail": f"httpx import failed: {e}",
        }

    url = f"{TELEGRAM_API_BASE}/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": disable_web_page_preview,
    }

    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post(url, json=payload)
    except httpx.TimeoutException as e:
        latency_ms = int((time.time() - t0) * 1000)
        log.warning("telegram send timed out after %dms: %s", latency_ms, e)
        return {"ok": False, "error": "timeout", "latency_ms": latency_ms, "detail": str(e)}
    except httpx.HTTPError as e:
        latency_ms = int((time.time() - t0) * 1000)
        log.warning("telegram send network error after %dms: %s", latency_ms, e)
        return {"ok": False, "error": "network", "latency_ms": latency_ms, "detail": str(e)}

    latency_ms = int((time.time() - t0) * 1000)

    if resp.status_code != 200:
        # Telegram returns 4xx with a JSON body like {ok: false, description: "..."}
        try:
            body = resp.json()
        except Exception:
            body = {"description": resp.text[:200]}
        log.warning(
            "telegram send HTTP %s after %dms: %s",
            resp.status_code,
            latency_ms,
            body.get("description", body),
        )
        return {
            "ok": False,
            "error": f"http_{resp.status_code}",
            "latency_ms": latency_ms,
            "detail": str(body.get("description", body))[:200],
        }

    try:
        body = resp.json()
    except Exception as e:
        return {
            "ok": False,
            "error": "bad_response",
            "latency_ms": latency_ms,
            "detail": f"non-JSON 200 response: {e}",
        }
    if not body.get("ok"):
        return {
            "ok": False,
            "error": "bad_response",
            "latency_ms": latency_ms,
            "detail": str(body)[:200],
        }
    result = body.get("result") or {}
    return {
        "ok": True,
        "message_id": result.get("message_id"),
        "latency_ms": latency_ms,
    }


def format_attributed_message(
    need_source: str,
    need_summary: str,
    match_body: str,
) -> str:
    """Build the attributed Telegram text. Per US-011 AC:

      need_source = "U"  → "You said: {need_summary}\\n\\n{match_body}"
      need_source in {"A", "B"} → "They said: {need_summary}\\n\\n{match_body}"

    `match_body` is the output of `format_people_match(speech, people)`
    (the existing numbered list). This function only prepends the header
    line so a future change to `format_people_match` doesn't require
    editing the attribution layer.
    """
    if need_source == "U":
        header = f"You said: {need_summary}"
    else:
        # "A" = the other person, "B" = both / Class B snapshot — both
        # map to "They said:" per US-011.
        header = f"They said: {need_summary}"
    return f"{header}\n\n{match_body}".strip()
