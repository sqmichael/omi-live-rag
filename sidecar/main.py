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
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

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

ZILLIZ_URI = os.environ.get("OMI_ZILLIZ_URI", os.environ.get("ZILLIZ_URI", ""))
ZILLIZ_TOKEN = os.environ.get("OMI_ZILLIZ_TOKEN", os.environ.get("ZILLIZ_TOKEN", ""))

MATCH_THRESHOLD = float(os.environ.get("OMI_MATCH_THRESHOLD", "0.5"))
PEOPLE_THRESHOLD = float(os.environ.get("OMI_PEOPLE_THRESHOLD", "0.45"))
OLLAMA_URL = os.environ.get("OMI_OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("OMI_OLLAMA_MODEL", "gemma4:e2b")
TOPIC_EXTRACTION = os.environ.get("OMI_TOPIC_EXTRACTION", "true").lower() == "true"
LOG_PATH = os.environ.get("OMI_LOG_PATH", os.path.expanduser("~/omi-live-rag/logs/latency.jsonl"))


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
    zilliz_client = None  # Zilliz/Milvus client
    device = "cpu"


state = State()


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
