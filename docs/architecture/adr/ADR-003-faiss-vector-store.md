# ADR-003: FAISS for Vector Search

**Date:** 2026-04-06
**Status:** Accepted

## Context

We need a vector store for ~10,000-50,000 document chunks with 768-dimensional embeddings. Options include FAISS, ChromaDB, Qdrant, the existing SQLite content_vectors.db, or Zilliz (already used by Boardy).

Query latency must be under 10ms. The index is read-heavy (queries every few seconds during conversations) with rare writes (re-index when content changes).

## Decision

We will use FAISS with IndexFlatIP (flat inner product search), persisted to disk, loaded into memory at startup.

## Options Considered

### A: FAISS IndexFlatIP (chosen)
- **Pros:** Sub-millisecond search at this scale; zero dependencies beyond faiss-gpu pip package; in-memory = predictable latency; GPU-acceleratable if needed; dead simple API
- **Cons:** No built-in metadata filtering (we store metadata separately); flat index doesn't scale beyond ~1M vectors (irrelevant at our scale)

### B: ChromaDB
- **Pros:** Metadata filtering built-in; Python-native
- **Cons:** Server process overhead; slower than raw FAISS for our scale; adds a dependency we don't need

### C: Existing SQLite content_vectors.db
- **Pros:** Already has some content indexed
- **Cons:** SQLite BLOB scanning for cosine similarity is orders of magnitude slower than FAISS; not designed for vector search

### D: Zilliz Cloud (Boardy's store)
- **Pros:** Already set up; managed service
- **Cons:** Network latency (~50-200ms) defeats the purpose; 384-dim embeddings (our model outputs 768-dim); wrong tool for a local-first system

## Consequences

- **Positive:** Fastest possible search. No external dependencies. Simple to reason about.
- **Negative:** Metadata stored in a separate JSON file (extra file to manage). Re-indexing requires rebuilding the full index.
- **Neutral:** At 50K chunks x 768 dims x 4 bytes = ~150MB in memory — trivial for a machine with a 5090.
