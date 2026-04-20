"""
Indexer v2: Multi-strategy RAG indexing for Omi Live RAG.

For each chunk, generates 4 types of searchable vectors:
1. Questions — "What would someone ask that this answers?"
2. Conversational rewrites — chunk rewritten as informal speech
3. Entity-relation triplets — structured facts as short strings
4. Original text — the raw chunk (baseline)

All vectors point back to the same source chunk for answer formatting.

Usage:
    python indexer_v2.py [--model-path PATH] [--output-dir PATH] [--ollama-url URL]
"""

import argparse
import json
import logging
import os
import re
import sqlite3
import struct
import time
import urllib.request
from pathlib import Path

import faiss
import numpy as np

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

DEFAULT_MODEL_PATH = os.environ.get(
    "OMI_MODEL_PATH",
    "Qwen/Qwen3-Embedding-0.6B",
)
DEFAULT_OUTPUT_DIR = os.path.expanduser("~/omi-live-rag/data")
SQCO_DOCS = os.path.expanduser("~/sq-co/docs")
CONTENT_DB = os.path.expanduser("~/reference/embedding-finetune/content-store/content_vectors.db")
# PG content source (preferred over SQLite content_vectors.db)
# Requires: pip install psycopg2-binary
PG_DSN = os.environ.get("BOARDY_PG_DSN", "")
OLLAMA_URL = os.environ.get("OMI_OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("OMI_OLLAMA_MODEL", "gemma4:e2b")


# --- LLM helpers ---


def llm_generate(prompt: str) -> str:
    """Call Ollama chat API with thinking disabled."""
    data = json.dumps(
        {
            "model": OLLAMA_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
        }
    ).encode()
    req = urllib.request.Request(
        f"{OLLAMA_URL}/v1/chat/completions",
        data=data,
        headers={"Content-Type": "application/json"},
    )
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        return json.loads(resp.read())["choices"][0]["message"]["content"].strip()
    except Exception as e:
        log.warning("LLM call failed: %s", e)
        return ""


def generate_questions(chunk_text: str) -> list[str]:
    """Generate 3-5 retrieval questions for a chunk."""
    result = llm_generate(
        "What 3-5 questions would someone ask in casual conversation that this text answers? "
        "Return ONLY the questions, one per line, no numbering or bullets.\n\n"
        f"{chunk_text[:800]}"
    )
    questions = [q.strip().lstrip("0123456789.-) ") for q in result.split("\n") if q.strip()]
    return [q for q in questions if len(q) > 10][:5]


def generate_rewrite(chunk_text: str) -> str:
    """Rewrite a chunk as informal conversational speech."""
    return llm_generate(
        "Rewrite this as casual spoken language, like someone explaining it to a friend over coffee. "
        "Keep all facts and numbers. 2-3 sentences max.\n\n"
        f"{chunk_text[:800]}"
    )


def generate_triplets(chunk_text: str) -> list[str]:
    """Extract entity-relation triplets as short natural language strings."""
    result = llm_generate(
        "Extract key facts from this text as short statements (under 15 words each). "
        "Format: one fact per line. Include names, numbers, prices, dates. "
        "Return ONLY the facts, no commentary.\n\n"
        f"{chunk_text[:800]}"
    )
    triplets = [t.strip().lstrip("0123456789.-) ") for t in result.split("\n") if t.strip()]
    return [t for t in triplets if len(t) > 10][:8]


# --- Semantic chunking ---


def chunk_by_sections(text: str, file_path: str) -> list[dict]:
    """Split markdown by headers (##, ###) instead of fixed character size."""
    lines = text.split("\n")
    chunks = []
    current_title = Path(file_path).stem.replace("-", " ").replace("_", " ").title()
    current_lines = []
    current_level = 0

    def flush():
        content = "\n".join(current_lines).strip()
        if len(content) > 50:
            chunks.append(
                {
                    "text": content,
                    "file_path": file_path,
                    "chunk_index": len(chunks),
                    "title": current_title,
                    "preview": content[:500],
                }
            )

    for line in lines:
        header_match = re.match(r"^(#{1,3})\s+(.+)", line)
        if header_match:
            # Flush previous section
            if current_lines:
                flush()
                current_lines = []
            level = len(header_match.group(1))
            current_title = header_match.group(2).strip()
            current_level = level
            current_lines.append(line)
        else:
            current_lines.append(line)

    # Flush last section
    if current_lines:
        flush()

    # If no headers found, fall back to paragraph chunking
    if not chunks:
        return chunk_by_paragraphs(text, file_path)

    return chunks


def chunk_by_paragraphs(text: str, file_path: str) -> list[dict]:
    """Fallback: chunk by paragraphs with max size."""
    MAX_CHARS = 2000
    paragraphs = text.split("\n\n")
    chunks = []
    current = ""

    for para in paragraphs:
        para = para.strip()
        if not para:
            continue
        if len(current) + len(para) + 2 > MAX_CHARS and current:
            chunks.append(
                {
                    "text": current.strip(),
                    "file_path": file_path,
                    "chunk_index": len(chunks),
                    "title": Path(file_path).stem.replace("-", " ").replace("_", " ").title(),
                    "preview": current.strip()[:500],
                }
            )
            current = para
        else:
            current = current + "\n\n" + para if current else para

    if current.strip():
        chunks.append(
            {
                "text": current.strip(),
                "file_path": file_path,
                "chunk_index": len(chunks),
                "title": Path(file_path).stem.replace("-", " ").replace("_", " ").title(),
                "preview": current.strip()[:500],
            }
        )

    return chunks


def should_use_whole_file(file_path: str) -> bool:
    """Interviews and short docs should be indexed as whole files."""
    return "interviews" in file_path


# --- Document loading ---


def load_sqco_docs() -> list[dict]:
    """Read and semantically chunk all .md files from sq-co/docs."""
    docs_path = Path(SQCO_DOCS)
    if not docs_path.exists():
        log.warning("sq-co docs path not found: %s", SQCO_DOCS)
        return []

    all_chunks = []
    md_files = sorted(docs_path.rglob("*.md"))
    log.info("Found %d markdown files in sq-co/docs", len(md_files))

    for f in md_files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
            if len(text.strip()) < 50:
                continue
            rel_path = str(f.relative_to(docs_path.parent.parent))

            if should_use_whole_file(rel_path):
                chunks = [
                    {
                        "text": text.strip(),
                        "file_path": rel_path,
                        "chunk_index": 0,
                        "title": f.stem.replace("-", " ").replace("_", " ").title(),
                        "preview": text.strip()[:500],
                    }
                ]
            else:
                chunks = chunk_by_sections(text, rel_path)

            for c in chunks:
                c["source_type"] = "sq-co"
            all_chunks.extend(chunks)
        except Exception as e:
            log.warning("Failed to read %s: %s", f, e)

    log.info("Chunked sq-co docs into %d chunks", len(all_chunks))
    return all_chunks


def _load_content_from_pg() -> list[dict] | None:
    """Load content rows from PG content.content_corpus. Returns None if unavailable."""
    if not PG_DSN:
        log.info("BOARDY_PG_DSN not set — skipping PG content source")
        return None

    try:
        import psycopg2
    except ImportError:
        log.info("psycopg2 not available — cannot read from PG")
        return None

    try:
        conn = psycopg2.connect(PG_DSN, connect_timeout=5)
        cur = conn.cursor()
        cur.execute("""
            SELECT source_id, source, title, text, chunk_index
            FROM content.content_corpus
            ORDER BY source, chunk_index
        """)
        rows = cur.fetchall()
        cur.close()
        conn.close()
    except Exception as e:
        log.warning("PG content read failed: %s", e)
        return None

    if not rows:
        log.warning("PG content.content_corpus is empty")
        return None

    records = []
    for source_id, source, title, text, chunk_idx in rows:
        records.append(
            {
                "source_id": source_id or "",
                "source": source or "",
                "title": title or "",
                "text": text or "",
                "chunk_index": chunk_idx or 0,
            }
        )

    log.info("Loaded %d content records from PG", len(records))
    return records


def _load_events_from_pg() -> list[dict]:
    """Load compiled event summaries from PG events table."""
    if not PG_DSN:
        log.info("BOARDY_PG_DSN not set — skipping PG events source")
        return []

    try:
        import psycopg2
    except ImportError:
        log.info("psycopg2 not available — cannot read events from PG")
        return []

    try:
        conn = psycopg2.connect(PG_DSN, connect_timeout=5)
        cur = conn.cursor()
        cur.execute("""
            SELECT id, luma_id, event_name, event_date, summary, topics, outcomes
            FROM events
            WHERE summary IS NOT NULL AND summary != ''
            ORDER BY event_date DESC
        """)
        rows = cur.fetchall()
        cur.close()
        conn.close()
    except Exception as e:
        log.warning("PG events read failed: %s", e)
        return []

    if not rows:
        log.warning("PG events table is empty or has no summaries")
        return []

    chunks = []
    for event_id, luma_id, event_name, event_date, summary, topics, outcomes in rows:
        topics_str = ", ".join(topics) if isinstance(topics, list) else (topics or "")
        text_lines = [f"Event: {event_name}", f"Date: {event_date}", f"Summary: {summary}"]
        if topics_str:
            text_lines.append(f"Topics: {topics_str}")
        if outcomes:
            text_lines.append(f"Outcomes: {outcomes}")

        content = "\n".join(text_lines)

        chunks.append(
            {
                "text": content,
                "file_path": f"events/{luma_id or event_id}",
                "chunk_index": 0,
                "title": event_name,
                "preview": content[:500],
                "source_type": "event",
            }
        )

    log.info("Loaded %d compiled events from PG", len(chunks))
    return chunks


def _load_content_from_sqlite() -> list[dict]:
    """Fallback: load content from legacy content_vectors.db SQLite."""
    if not os.path.exists(CONTENT_DB):
        log.warning("Content DB not found: %s", CONTENT_DB)
        return []

    conn = sqlite3.connect(CONTENT_DB)
    rows = conn.execute("""
        SELECT c.id, c.source, c.title, c.content, c.chunk_index
        FROM content c
    """).fetchall()
    conn.close()

    records = []
    for cid, source, title, content, chunk_idx in rows:
        records.append(
            {
                "source_id": cid or "",
                "source": source or "",
                "title": title or "",
                "text": content or "",
                "chunk_index": chunk_idx or 0,
            }
        )

    log.info("Loaded %d content records from SQLite (legacy fallback)", len(records))
    return records


def load_reference_hub(model) -> tuple[list[dict], np.ndarray]:
    """Load content from PG (preferred) or SQLite (fallback), embed at build time."""
    # Try PG first, fall back to SQLite
    records = _load_content_from_pg()
    if records is None:
        records = _load_content_from_sqlite()

    if not records:
        return [], np.array([])

    # Embed text at build time (replaces pre-computed embeddings from SQLite blobs)
    texts = [r["text"][:500] for r in records]
    log.info("Embedding %d reference hub texts...", len(texts))
    embeddings = model.encode(
        texts,
        batch_size=64,
        show_progress_bar=False,
        normalize_embeddings=True,
        prompt_name="document",
    )
    embeddings = np.array(embeddings, dtype=np.float32)

    metadata = []
    for r in records:
        metadata.append(
            {
                "source_type": "reference-hub",
                "source": r.get("source", ""),
                "source_id": r.get("source_id", ""),
                "file_path": f"reference-hub/{r['source']}/{r['source_id']}",
                "chunk_index": r["chunk_index"],
                "preview": r["text"][:500],
                "title": r["title"] or r["source"] or r["source_id"],
            }
        )

    log.info("Embedded %d reference hub entries", len(metadata))
    return metadata, embeddings


# --- Main build ---


def build_index(model_path: str, output_dir: str):
    """Build multi-strategy FAISS index."""
    t0 = time.time()

    log.info("Loading Qwen3 model from %s", model_path)
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(model_path)
    log.info("Model loaded on %s", model.device)

    # Load sq-co docs with semantic chunking
    sqco_chunks = load_sqco_docs()

    # Load event summaries from PG
    event_chunks = _load_events_from_pg()
    sqco_chunks.extend(event_chunks)

    # Generate multi-strategy search texts for each chunk
    all_search_entries = []  # list of {"text": searchable_text, "chunk_idx": int, "strategy": str}
    chunk_store = []  # list of {"preview": str, "title": str, "file_path": str, ...}

    log.info("Generating multi-strategy search texts for %d chunks...", len(sqco_chunks))

    for i, chunk in enumerate(sqco_chunks):
        chunk_text = chunk["text"]
        chunk_meta = {k: v for k, v in chunk.items() if k != "text"}
        chunk_meta["id"] = len(chunk_store)
        chunk_store.append(chunk_meta)
        chunk_idx = chunk_meta["id"]

        # Strategy 1: Original text (baseline)
        all_search_entries.append(
            {
                "text": chunk_text[:500],
                "chunk_idx": chunk_idx,
                "strategy": "original",
            }
        )

        # Strategy 2: Generated questions
        questions = generate_questions(chunk_text)
        for q in questions:
            all_search_entries.append(
                {
                    "text": q,
                    "chunk_idx": chunk_idx,
                    "strategy": "question",
                }
            )

        # Strategy 3: Conversational rewrite
        rewrite = generate_rewrite(chunk_text)
        if rewrite and len(rewrite) > 20:
            all_search_entries.append(
                {
                    "text": rewrite,
                    "chunk_idx": chunk_idx,
                    "strategy": "rewrite",
                }
            )

        # Strategy 4: Entity-relation triplets
        triplets = generate_triplets(chunk_text)
        for t in triplets:
            all_search_entries.append(
                {
                    "text": t,
                    "chunk_idx": chunk_idx,
                    "strategy": "triplet",
                }
            )

        if (i + 1) % 10 == 0:
            log.info(
                "Processed %d/%d chunks (%d search entries so far)",
                i + 1,
                len(sqco_chunks),
                len(all_search_entries),
            )

    log.info(
        "Generated %d search entries from %d chunks (avg %.1f per chunk)",
        len(all_search_entries),
        len(sqco_chunks),
        len(all_search_entries) / max(len(sqco_chunks), 1),
    )

    # Embed all search texts
    search_texts = [e["text"] for e in all_search_entries]
    log.info("Embedding %d search texts...", len(search_texts))
    search_embeddings = model.encode(
        search_texts,
        batch_size=64,
        show_progress_bar=True,
        normalize_embeddings=True,
        prompt_name="document",
    )
    search_embeddings = np.array(search_embeddings, dtype=np.float32)

    # Load reference hub (pre-computed, no LLM enrichment)
    ref_metadata, ref_embeddings = load_reference_hub(model)
    if ref_embeddings.size > 0:
        norms = np.linalg.norm(ref_embeddings, axis=1, keepdims=True)
        norms[norms == 0] = 1
        ref_embeddings = ref_embeddings / norms

    # Add reference hub chunks to chunk_store
    ref_start_idx = len(chunk_store)
    for m in ref_metadata:
        m["id"] = len(chunk_store)
        chunk_store.append(m)

    # Build mapping: vector index → chunk store index
    vector_to_chunk = []
    all_vectors_list = []

    # sq-co enriched vectors
    for i, entry in enumerate(all_search_entries):
        vector_to_chunk.append(
            {
                "chunk_idx": entry["chunk_idx"],
                "strategy": entry["strategy"],
            }
        )
    all_vectors_list.append(search_embeddings)

    # Reference hub vectors (mapped to their chunk_store entries)
    if ref_embeddings.size > 0:
        for i in range(len(ref_metadata)):
            vector_to_chunk.append(
                {
                    "chunk_idx": ref_start_idx + i,
                    "strategy": "original",
                }
            )
        all_vectors_list.append(ref_embeddings)

    # Build FAISS index
    all_vectors = np.vstack(all_vectors_list).astype(np.float32)
    log.info("Total vectors: %d (dim=%d)", all_vectors.shape[0], all_vectors.shape[1])

    dim = model.get_sentence_embedding_dimension()
    index = faiss.IndexFlatIP(dim)
    index.add(all_vectors)
    log.info("FAISS index built: %d vectors", index.ntotal)

    # Save
    os.makedirs(output_dir, exist_ok=True)
    index_path = os.path.join(output_dir, "faiss.index")
    metadata_path = os.path.join(output_dir, "metadata.json")
    mapping_path = os.path.join(output_dir, "vector_to_chunk.json")

    faiss.write_index(index, index_path)
    with open(metadata_path, "w") as f:
        json.dump(chunk_store, f, indent=2)
    with open(mapping_path, "w") as f:
        json.dump(vector_to_chunk, f)

    elapsed = time.time() - t0
    log.info(
        "Index saved to %s (%d vectors → %d chunks)", index_path, index.ntotal, len(chunk_store)
    )
    log.info("Done in %.1fs", elapsed)

    # Print strategy breakdown
    from collections import Counter

    strats = Counter(e["strategy"] for e in all_search_entries)
    log.info("Strategy breakdown: %s", dict(strats))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build v2 FAISS index for Omi Live RAG")
    parser.add_argument("--model-path", default=DEFAULT_MODEL_PATH)
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR)
    args = parser.parse_args()
    build_index(args.model_path, args.output_dir)
