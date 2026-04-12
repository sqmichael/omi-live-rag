"""One-time migration: re-embed content_vectors.db from BGE 768-dim to Qwen3 1024-dim."""

import logging
import os
import sqlite3
import struct
import time

import numpy as np

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

DB_PATH = os.path.expanduser("~/reference/embedding-finetune/content-store/content_vectors.db")
MODEL_NAME = os.environ.get("OMI_MODEL_PATH", "Qwen/Qwen3-Embedding-0.6B")


def reembed():
    t0 = time.time()
    from sentence_transformers import SentenceTransformer

    log.info("Loading %s", MODEL_NAME)
    model = SentenceTransformer(MODEL_NAME)
    dim = model.get_sentence_embedding_dimension()
    log.info("Model loaded, dim=%d", dim)

    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("""
        SELECT c.id, c.content, e.rowid as emb_rowid
        FROM content c
        JOIN content_map m ON m.content_id = c.id
        JOIN content_embeddings e ON e.rowid = m.rowid
    """).fetchall()
    log.info("Found %d rows to re-embed", len(rows))

    texts = [(r[0], r[1] or "", r[2]) for r in rows]
    batch_texts = [t[1] for t in texts]

    embeddings = model.encode(
        batch_texts,
        batch_size=32,
        show_progress_bar=True,
        normalize_embeddings=True,
        prompt_name="document",
    )

    updated = 0
    for (cid, _, emb_rowid), emb in zip(texts, embeddings):
        emb_bytes = struct.pack(f"{len(emb)}f", *emb.astype(np.float32))
        conn.execute(
            "UPDATE content_embeddings SET embedding = ? WHERE rowid = ?",
            (emb_bytes, emb_rowid),
        )
        updated += 1

    conn.commit()
    conn.close()

    elapsed = time.time() - t0
    log.info("Re-embedded %d rows to %d-dim in %.1fs", updated, dim, elapsed)

    # Verify
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("""
        SELECT e.embedding FROM content_embeddings e
        JOIN content_map m ON m.rowid = e.rowid LIMIT 1
    """).fetchone()
    conn.close()
    actual_dim = len(row[0]) // 4
    log.info("Verification: first row dim=%d (expected %d)", actual_dim, dim)
    assert actual_dim == dim, f"Dimension mismatch: {actual_dim} != {dim}"
    print("OK")


if __name__ == "__main__":
    reembed()
