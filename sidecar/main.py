"""
Omi RAG Sidecar — FastAPI service for real-time transcript matching.

Two search paths:
  1. Document RAG — searches sq-co docs + reference hub via FAISS (768-dim BGE)
  2. People matching — searches Boardy profiles via local FAISS (768-dim BGE) + Zilliz (384-dim MiniLM)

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
    os.path.expanduser("~/reference/embedding-finetune/outputs/bge-base-en-v1.5-reference"),
)
INDEX_PATH = os.environ.get("OMI_INDEX_PATH", os.path.expanduser("~/omi-live-rag/data/faiss.index"))
METADATA_PATH = os.environ.get("OMI_METADATA_PATH", os.path.expanduser("~/omi-live-rag/data/metadata.json"))
VECTOR_MAP_PATH = os.environ.get("OMI_VECTOR_MAP_PATH", os.path.expanduser("~/omi-live-rag/data/vector_to_chunk.json"))

PEOPLE_INDEX_PATH = os.environ.get("OMI_PEOPLE_INDEX_PATH", os.path.expanduser("~/omi-live-rag/data/faiss_people.index"))
PEOPLE_METADATA_PATH = os.environ.get("OMI_PEOPLE_METADATA_PATH", os.path.expanduser("~/omi-live-rag/data/people_metadata.json"))
PEOPLE_VECTOR_MAP_PATH = os.environ.get("OMI_PEOPLE_VECTOR_MAP_PATH", os.path.expanduser("~/omi-live-rag/data/people_vector_map.json"))
LINKEDIN_MAP_PATH = os.environ.get("OMI_LINKEDIN_MAP_PATH", os.path.expanduser("~/omi-live-rag/data/linkedin_urls.json"))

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
    model = None  # BGE 768-dim
    miniLM = None  # MiniLM 384-dim (for Zilliz)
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
        if is_idle_gap:
            log.info(
                "Session idle >%.0fs, new session minted: %s (was %s) — buffer + cooldowns cleared",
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


# --- Lifespan ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    from sentence_transformers import SentenceTransformer

    # Load BGE model
    log.info("Loading BGE model from %s", MODEL_PATH)
    state.model = SentenceTransformer(MODEL_PATH)
    state.device = str(state.model.device)
    log.info("BGE model loaded on %s", state.device)

    # Load Qwen3-Embedding-0.6B for Zilliz queries (Boardy production,
    # post-cutover 2026-04-07). Variable still named `miniLM` for
    # compatibility with the healthcheck field — rename separately if
    # needed. Qwen3 is instruction-aware; the prompt is applied on the
    # query side only in `search_people_zilliz`.
    try:
        log.info("Loading Qwen3-Embedding-0.6B for Zilliz queries...")
        state.miniLM = SentenceTransformer("Qwen/Qwen3-Embedding-0.6B")
        log.info("Qwen3 loaded (dim=%d)", state.miniLM.get_sentence_embedding_dimension())
    except Exception as e:
        log.warning("Qwen3 load failed (Zilliz search disabled): %s", e)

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

    # Warm Gemma so the first real query doesn't eat a ~6s cold-load and
    # blow the 5s classifier timeout. Without this, the first /match of a
    # demo session falls through to type=document and returns the wrong
    # thing. Run fire-and-forget — failure here is not fatal.
    if TOPIC_EXTRACTION:
        async def _warm_gemma():
            t0 = time.time()
            try:
                await _llm_call("ping", timeout=60.0)
                log.info("Gemma warmed in %.0fms", (time.time() - t0) * 1000)
            except Exception as e:
                log.warning("Gemma warm-up failed: %s", e)
        asyncio.create_task(_warm_gemma())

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
                return resp.json()["message"]["content"].strip()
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
        f"They said: \"{speech}\"\n\n"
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
    if state.zilliz_client is None or state.miniLM is None:
        return []

    # Same prompt as Boardy's LocalProvider default + Phase 0/1 meta.json
    QWEN_QUERY_INSTRUCTION = (
        "Instruct: Given a person's networking need, retrieve offers from "
        "other people that could fulfill the need.\nQuery: "
    )

    try:
        prompted = QWEN_QUERY_INSTRUCTION + query_text
        query_vec = state.miniLM.encode([prompted], normalize_embeddings=True).tolist()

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
                        results.append({
                            "person_id": hit["entity"].get("person_id", ""),
                            "label": hit["entity"].get("label", "") or hit["entity"].get("canonical", ""),
                            "score": float(hit.get("distance", 0)),
                            "source": collection,
                        })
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


def merge_people_results(faiss_results: list[dict], zilliz_results: list[dict], top_k: int = 3) -> list[dict]:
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
        source_tag = parts[1] if parts[0] == "reference-hub" and len(parts) > 1 else parts[-1].replace(".md", "").replace("-", " ").replace("_", " ")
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


class HealthResponse(BaseModel):
    status: str
    index_size: int | None = None
    people_index_size: int | None = None
    device: str | None = None
    model: str | None = None
    miniLM_loaded: bool = False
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
        miniLM_loaded=state.miniLM is not None,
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
    detect_events = detect_triggers(
        segment_for_detect, state.triggers, now, state.cooldown_state
    )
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

    return {
        "status": "ok",
        "session_id": state.session_id,
        "buffer_size": len(state.rolling_buffer),
        "trigger_fires": len(trigger_fires),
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


@app.get("/debug/buffer")
async def debug_buffer():
    """Return the current rolling buffer + session state. Gated by
    OMI_DEBUG_ENDPOINTS=true — 404s otherwise because the buffer contains
    private conversation text and the sidecar is tailnet-reachable."""
    if not DEBUG_ENDPOINTS:
        raise HTTPException(404, "Not found")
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
        log.info("Classified in %.0fms: '%s' → topic='%s', type=%s", extract_ms, text[:40], search_text, query_type)

    # Step 2: Route to appropriate search
    if query_type == "people":
        return await _handle_people_search(text, search_text, extract_ms, t_start, req.top_k)
    else:
        return await _handle_document_search(text, search_text, extract_ms, t_start, threshold)


async def _handle_people_search(
    speech: str, search_text: str, extract_ms: float, t_start: float, top_k: int
) -> MatchResponse:
    """Handle people-type queries: search FAISS + Zilliz, merge, format."""
    t_search = time.time()

    # Embed with BGE for FAISS people search
    query_vec = state.model.encode([search_text], normalize_embeddings=True)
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
        log_latency({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "type": "people",
            "extract_ms": round(extract_ms, 1),
            "search_ms": round(search_ms, 1),
            "total_sidecar_ms": round(total_ms, 1),
            "match_score": 0,
            "query_preview": speech[:60],
            "search_query": search_text[:60],
            "faiss_results": len(faiss_results),
            "zilliz_results": len(zilliz_results),
        })
        return MatchResponse(match=None, match_type="people", latency_ms=round(total_ms, 1))

    # Format top 3
    t_format = time.time()
    oneliner = await format_people_match(speech, merged)
    format_ms = (time.time() - t_format) * 1000

    total_ms = (time.time() - t_start) * 1000
    best_score = merged[0].get("score", 0)

    log_latency({
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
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
    })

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
    query_vec = state.model.encode([search_text], normalize_embeddings=True)
    query_vec = np.array(query_vec, dtype=np.float32)
    embed_ms = (time.time() - t_embed) * 1000

    t_search = time.time()
    best_score, best_chunk_idx, best_strategy = search_document_faiss(query_vec)
    search_ms = (time.time() - t_search) * 1000

    total_ms = (time.time() - t_start) * 1000

    log_latency({
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "type": "document",
        "extract_ms": round(extract_ms, 1),
        "embed_ms": round(embed_ms, 1),
        "search_ms": round(search_ms, 1),
        "total_sidecar_ms": round(total_ms, 1),
        "match_score": round(best_score, 3),
        "match_strategy": best_strategy,
        "match_source": state.metadata[best_chunk_idx].get("file_path", "") if best_chunk_idx >= 0 else "",
        "query_preview": speech[:60],
        "search_query": search_text[:60] if search_text != speech else "",
    })

    if best_score < threshold or best_chunk_idx < 0:
        return MatchResponse(match=None, match_type="document", latency_ms=round(total_ms, 1))

    meta = state.metadata[best_chunk_idx]

    if TOPIC_EXTRACTION:
        t_format = time.time()
        oneliner = await format_document_match(speech, meta.get("preview", ""), meta.get("file_path", ""))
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
