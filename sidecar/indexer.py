"""
Indexer: embed sq-co docs + reference hub content into a unified FAISS index.

Usage:
    python indexer.py [--model-path PATH] [--output-dir PATH]

Sources:
    1. ~/sq-co/docs/**/*.md — markdown documents, chunked and embedded
    2. ~/reference/embedding-finetune/content-store/content_vectors.db — pre-computed 1024-dim embeddings
"""

import argparse
import json
import logging
import os
import sqlite3
import struct
import time
from pathlib import Path

import faiss
import numpy as np

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

DEFAULT_MODEL_PATH = os.environ.get("OMI_MODEL_PATH", "Qwen/Qwen3-Embedding-0.6B")
DEFAULT_OUTPUT_DIR = os.path.expanduser("~/omi-live-rag/data")
SQCO_DOCS = os.path.expanduser("~/sq-co/docs")
CONTENT_DB = os.path.expanduser("~/reference/embedding-finetune/content-store/content_vectors.db")

CHUNK_SIZE = 512  # tokens (approximate via chars / 4)
CHUNK_OVERLAP = 50
CHUNK_CHAR_SIZE = CHUNK_SIZE * 4  # rough char approximation
CHUNK_CHAR_OVERLAP = CHUNK_OVERLAP * 4


def chunk_text(text: str, file_path: str) -> list[dict]:
    """Split text into overlapping chunks, preserving paragraph boundaries where possible."""
    chunks = []
    paragraphs = text.split("\n\n")
    current = ""
    chunk_idx = 0

    for para in paragraphs:
        para = para.strip()
        if not para:
            continue

        if len(current) + len(para) + 2 > CHUNK_CHAR_SIZE and current:
            chunks.append(
                {
                    "text": current.strip(),
                    "file_path": file_path,
                    "chunk_index": chunk_idx,
                    "preview": current.strip()[:500],
                }
            )
            chunk_idx += 1
            # Keep overlap from end of current chunk
            overlap_start = max(0, len(current) - CHUNK_CHAR_OVERLAP)
            current = current[overlap_start:] + "\n\n" + para
        else:
            current = current + "\n\n" + para if current else para

    if current.strip():
        chunks.append(
            {
                "text": current.strip(),
                "file_path": file_path,
                "chunk_index": chunk_idx,
                "preview": current.strip()[:500],
            }
        )

    return chunks


def load_sqco_docs() -> list[dict]:
    """Read all .md files from sq-co/docs and chunk them."""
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
            rel_path = str(f.relative_to(docs_path.parent.parent))  # relative to ~/sq-co
            chunks = chunk_text(text, rel_path)
            for c in chunks:
                c["source_type"] = "sq-co"
                c["title"] = f.stem.replace("-", " ").replace("_", " ").title()
            all_chunks.extend(chunks)
        except Exception as e:
            log.warning("Failed to read %s: %s", f, e)

    log.info("Chunked sq-co docs into %d chunks", len(all_chunks))
    return all_chunks


def load_reference_hub(model) -> tuple[list[dict], np.ndarray]:
    """Load pre-computed embeddings from content_vectors.db."""
    if not os.path.exists(CONTENT_DB):
        log.warning("Content DB not found: %s", CONTENT_DB)
        return [], np.array([])

    conn = sqlite3.connect(CONTENT_DB)
    rows = conn.execute("""
        SELECT c.id, c.source, c.title, c.content, c.chunk_index,
               e.embedding
        FROM content c
        JOIN content_map m ON m.content_id = c.id
        JOIN content_embeddings e ON e.rowid = m.rowid
    """).fetchall()
    conn.close()

    metadata = []
    embeddings = []

    for row in rows:
        cid, source, title, content, chunk_idx, emb_blob = row
        dim = len(emb_blob) // 4  # float32 = 4 bytes
        if dim != model.get_sentence_embedding_dimension():
            log.warning(
                "Skipping embedding %s: expected %d dims, got %d",
                cid,
                model.get_sentence_embedding_dimension(),
                dim,
            )
            continue
        vec = np.array(struct.unpack(f"{dim}f", emb_blob), dtype=np.float32)
        embeddings.append(vec)
        metadata.append(
            {
                "source_type": "reference-hub",
                "file_path": f"reference-hub/{source}/{cid}",
                "chunk_index": chunk_idx or 0,
                "preview": (content or "")[:500],
                "title": title or source or cid,
            }
        )

    log.info("Loaded %d pre-computed embeddings from reference hub", len(embeddings))
    if embeddings:
        return metadata, np.stack(embeddings)
    return metadata, np.array([])


def build_index(model_path: str, output_dir: str):
    """Build unified FAISS index from all sources."""
    t0 = time.time()

    # Load the model
    log.info("Loading Qwen3 model from %s", model_path)
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(model_path)
    device = str(model.device)
    log.info("Model loaded on %s", device)

    # Source 1: sq-co docs — chunk and embed
    sqco_chunks = load_sqco_docs()
    sqco_texts = [c["text"] for c in sqco_chunks]

    sqco_embeddings = np.array([], dtype=np.float32).reshape(
        0, model.get_sentence_embedding_dimension()
    )
    if sqco_texts:
        log.info("Embedding %d sq-co chunks...", len(sqco_texts))
        sqco_embeddings = model.encode(
            sqco_texts,
            batch_size=64,
            show_progress_bar=True,
            normalize_embeddings=True,
            prompt_name="document",
        )
        sqco_embeddings = np.array(sqco_embeddings, dtype=np.float32)

    # Source 2: reference hub — pre-computed embeddings
    ref_metadata, ref_embeddings = load_reference_hub(model)

    # Normalize reference embeddings (Qwen3 uses normalized, but verify)
    if ref_embeddings.size > 0:
        norms = np.linalg.norm(ref_embeddings, axis=1, keepdims=True)
        norms[norms == 0] = 1
        ref_embeddings = ref_embeddings / norms

    # Merge
    all_metadata = []
    all_embeddings_list = []

    if sqco_embeddings.size > 0:
        # Strip 'text' from metadata before saving (save space)
        for c in sqco_chunks:
            meta = {k: v for k, v in c.items() if k != "text"}
            meta["id"] = len(all_metadata)
            all_metadata.append(meta)
        all_embeddings_list.append(sqco_embeddings)

    if ref_embeddings.size > 0:
        for m in ref_metadata:
            m["id"] = len(all_metadata)
            all_metadata.append(m)
        all_embeddings_list.append(ref_embeddings)

    if not all_embeddings_list:
        log.error("No content to index!")
        return

    all_vectors = np.vstack(all_embeddings_list).astype(np.float32)
    log.info("Total vectors: %d (dim=%d)", all_vectors.shape[0], all_vectors.shape[1])

    # Build FAISS index (Inner Product = cosine similarity for normalized vectors)
    index = faiss.IndexFlatIP(model.get_sentence_embedding_dimension())
    index.add(all_vectors)
    log.info("FAISS index built: %d vectors", index.ntotal)

    # Save
    os.makedirs(output_dir, exist_ok=True)
    index_path = os.path.join(output_dir, "faiss.index")
    metadata_path = os.path.join(output_dir, "metadata.json")

    faiss.write_index(index, index_path)
    with open(metadata_path, "w") as f:
        json.dump(all_metadata, f, indent=2)

    elapsed = time.time() - t0
    log.info("Index saved to %s (%d vectors)", index_path, index.ntotal)
    log.info("Metadata saved to %s (%d entries)", metadata_path, len(all_metadata))
    log.info("Done in %.1fs", elapsed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build FAISS index for Omi Live RAG")
    parser.add_argument("--model-path", default=DEFAULT_MODEL_PATH, help="Path to embedding model")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR, help="Output directory")
    args = parser.parse_args()
    build_index(args.model_path, args.output_dir)
