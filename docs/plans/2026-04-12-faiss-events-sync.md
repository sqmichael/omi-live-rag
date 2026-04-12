# Event Summary FAISS Synchronization Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use executing-plans to implement this plan task-by-task.

**Goal:** Ensure compiled event summaries from the PostgreSQL `events` table are synced into the FAISS document index, fulfilling ADR-005.

**Architecture:** Update `omi-live-rag/sidecar/indexer_v2.py` to query the PostgreSQL `events` table (using `psycopg2` via the `BOARDY_PG_DSN`), format each event into a cohesive text chunk, and append them to the existing document chunk store. These event chunks will automatically flow through the existing multi-strategy enrichment pipeline (original, generated questions, conversational rewrites, and entity-relation triplets) before being embedded with Qwen3 and saved into `faiss.index`.

**Tech Stack:** Python, PostgreSQL (psycopg2), FAISS, SentenceTransformers, Ollama

---

### Task 1: Add PostgreSQL Event Loading Function

**Files:**
- Modify: `omi-live-rag/sidecar/indexer_v2.py`

**Step 1: Write minimal implementation**

Locate `def _load_content_from_pg() -> list[dict] | None:` and add a new function below it to load events:

```python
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
        text_lines = [
            f"Event: {event_name}",
            f"Date: {event_date}",
            f"Summary: {summary}"
        ]
        if topics_str:
            text_lines.append(f"Topics: {topics_str}")
        if outcomes:
            text_lines.append(f"Outcomes: {outcomes}")
            
        content = "\n".join(text_lines)
        
        chunks.append({
            "text": content,
            "file_path": f"events/{luma_id or event_id}",
            "chunk_index": 0,
            "title": event_name,
            "preview": content[:500],
            "source_type": "event"
        })

    log.info("Loaded %d compiled events from PG", len(chunks))
    return chunks
```

**Step 2: Update Main Build Flow**

In the `build_index` function, after loading the sq-co docs:

```python
    # Load sq-co docs with semantic chunking
    sqco_chunks = load_sqco_docs()
```

Append the event chunks:
```python
    # Load event summaries from PG
    event_chunks = _load_events_from_pg()
    sqco_chunks.extend(event_chunks)
```

**Step 3: Run test to verify it passes**

Run: `cd /home/michael/omi-live-rag/sidecar && set -a && source .env && set +a && uv run python indexer_v2.py`
Expected: PASS with logs showing "Loaded 1 compiled events from PG" and FAISS index successfully rebuilt with the new strategy texts included.

**Step 4: Commit**

```bash
git add omi-live-rag/sidecar/indexer_v2.py
git commit -m "feat: indexer_v2 loads compiled events from postgres for FAISS indexing"
```

---

### Task 2: Verify Nightly Rebuild Script (No Code Change)

**Files:**
- Check: `omi-live-rag/scripts/nightly_faiss_rebuild.sh`

**Step 1: Check Nightly Pipeline**
Confirm that `nightly_faiss_rebuild.sh` executes `indexer_v2.py` and provides the necessary `BOARDY_PG_DSN` variable. Since `BOARDY_PG_DSN` is already explicitly exported at the top of the script (line 18), no modifications are needed. The daily event pipeline will compile events to Postgres, and the 11pm `nightly_faiss_rebuild.sh` will seamlessly index them into FAISS.