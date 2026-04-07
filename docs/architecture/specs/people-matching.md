# Feature Spec: People Matching

**Epic:** People matching from Boardy DB
**Status:** Draft
**Date:** 2026-04-07

## Summary

Add a second search path to the sidecar: when conversation speech describes a person type ("looking for a deep tech investor"), query Boardy's people data and return the top 3 matching people with name, role, and why they match.

Two data sources queried in parallel, results merged:
1. **Zilliz Cloud** — search existing 384-dim offer/need embeddings directly (10,448 offers, 666 needs)
2. **Local FAISS** — search pre-built 768-dim profile index from Neo4j exports (3,438 profiles)

## Architecture

```
Speech: "looking for a deep tech investor"
  → Gemma 4 extracts: "deep tech investor"
  → Classifier: is this about a PERSON or a DOCUMENT?
  
  If PERSON:
    ├─ Zilliz path (parallel):
    │   → MiniLM embeds query (384-dim, ~5ms)
    │   → Search boardy_offers + boardy_needs collections
    │   → Returns: person_ids + labels + scores
    │
    ├─ FAISS path (parallel):
    │   → BGE embeds query (768-dim, ~15ms)
    │   → Search faiss_people.index
    │   → Returns: person_ids + profile summaries + scores
    │
    └─ Merge:
        → Deduplicate by person_id
        → Rank by best score across both paths
        → Fetch names from profile metadata
        → Gemma 4 formats top 3 as one-liner
        → Return to OpenClaw → Telegram
  
  If DOCUMENT:
    → Existing document RAG pipeline (unchanged)
```

## Data Flow

### Overnight Indexing (one-time, re-runnable)

```
Neo4j (3,438 rich profiles)
  → Export: name, title, company, skills[], needs[], offers[]
  → Create profile text: "Adrian — CTO. Skills: GenAI, Chatbot Dev. Offers: ecommerce CRM"
  → Generate retrieval questions via Gemma 4 E2B
  → Embed with BGE (768-dim)
  → Save to ~/omi-live-rag/data/faiss_people.index + people_metadata.json
```

### Query-time (per request, <500ms)

```
Extracted topic
  → Classify: person or document? (Gemma 4, ~180ms, done in existing extraction step)
  → If person:
      → asyncio.gather(zilliz_search, faiss_search)
      → Zilliz: MiniLM embed (5ms) + API call (100-150ms) = ~155ms
      → FAISS: BGE embed (15ms) + search (1ms) = ~16ms
      → Merge + format (Gemma 4, ~180ms)
      → Total: ~350ms (Zilliz is the bottleneck, FAISS runs in parallel)
```

## API Contract

### Sidecar /match (updated)

Request unchanged:
```json
POST /match
{"text": "looking for a deep tech investor", "top_k": 3}
```

Response — new `match_type` field:
```json
{
  "match": "Top matches: 1) Alex Chen — VC partner, deep tech focus. 2) Sarah Lim — angel investor, AI/robotics. 3) James Tan — fund manager, hardware startups.",
  "match_type": "people",
  "source": "boardy/zilliz+faiss",
  "score": 0.78,
  "latency_ms": 350
}
```

For document matches (unchanged):
```json
{
  "match": "Revenue target is S$55-63K/month at 85% occupancy.",
  "match_type": "document",
  "source": "sq-co/docs/residence/tender/concept-proposal-draft.md",
  "score": 0.64,
  "latency_ms": 370
}
```

### Sidecar /health (updated)

```json
{
  "status": "ready",
  "index_size": 10516,
  "people_index_size": 27000,
  "device": "cuda:0",
  "model": "bge-base-en-v1.5-reference",
  "miniLM_loaded": true,
  "zilliz_reachable": true
}
```

## Components

### 1. Topic Classifier (update existing extraction)

Current Gemma 4 prompt extracts topic. Add classification:

```
Input: "looking for someone who can build AI chatbots"
Output: {"topic": "AI chatbot developer", "type": "person"}

Input: "how should we price the residency rooms"  
Output: {"topic": "residency room pricing", "type": "document"}
```

Single LLM call — modify the existing extraction prompt to also return type.

### 2. People Exporter (overnight script)

New script: `export_people.py`
- Connects to Neo4j (credentials from ~/boardy/.env)
- Exports all persons with skills/needs/offers
- Creates profile text per person
- Generates retrieval questions via Gemma 4
- Embeds with BGE, builds faiss_people.index

### 3. Zilliz Query Module

New module in sidecar: `zilliz_search.py`
- Loads MiniLM (all-MiniLM-L6-v2) at startup alongside BGE
- Connects to Zilliz Cloud (credentials from env)
- Exposes `search_people_zilliz(query_text, top_k)` → list of {person_id, label, score}
- Uses existing pymilvus patterns from ~/boardy/app/services/vector_store.py

### 4. People Merger

Takes results from Zilliz + FAISS, deduplicates by person_id, ranks by score, returns top-k.

### 5. Formatter Update

Gemma 4 formats top 3 people as a multi-line one-liner for Telegram.

## Dependencies

| Dependency | Location | Needed on media-server? |
|-----------|----------|------------------------|
| Neo4j credentials | ~/boardy/.env (dev-server) | No — export runs on dev-server |
| Zilliz credentials | ~/boardy/.env (dev-server) | Yes — query-time access |
| MiniLM model | HuggingFace (auto-download) | Yes — loaded at sidecar startup |
| pymilvus | pip | Yes — install in sidecar venv |
| Neo4j driver | pip | No — only needed on dev-server for export |

## Configuration (env vars)

```
OMI_ZILLIZ_URI=<from boardy .env>
OMI_ZILLIZ_TOKEN=<from boardy .env>
OMI_PEOPLE_INDEX_PATH=~/omi-live-rag/data/faiss_people.index
OMI_PEOPLE_METADATA_PATH=~/omi-live-rag/data/people_metadata.json
OMI_MINIML_MODEL=sentence-transformers/all-MiniLM-L6-v2
```

## ADR: Two Models, Two Indexes

**Decision:** Run BGE (768-dim) and MiniLM (384-dim) side by side.

**Why not re-embed Zilliz with BGE?** Zilliz has 10,448 offers already embedded with MiniLM. Re-embedding touches Boardy's production pipeline. Not worth it for the demo. Stella migration planned post-demo.

**Why not use MiniLM for everything?** MiniLM scores 41 on MTEB retrieval vs BGE's 53. Document matching quality would regress.

**Consequence:** Two models in GPU memory (~130MB MiniLM + ~440MB BGE = ~570MB). Trivial for a 32GB 5090.

## Latency Budget

| Step | Time | Notes |
|------|------|-------|
| Topic extraction + classification | ~180ms | Single Gemma 4 call (modified prompt) |
| Zilliz search (MiniLM embed + API) | ~155ms | Runs in parallel with FAISS |
| FAISS people search (BGE embed + search) | ~16ms | Runs in parallel with Zilliz |
| Merge + dedup | ~1ms | In-memory |
| Format top 3 (Gemma 4) | ~180ms | One-liner composition |
| **Total** | **~360ms** | Zilliz API is the bottleneck |

## Error Handling

| Failure | Behavior |
|---------|----------|
| Zilliz unreachable | Fall back to FAISS-only results, log warning |
| FAISS people index missing | Fall back to Zilliz-only results |
| No people match above threshold | Fall through to document RAG |
| Classifier unsure | Run both people + document search, return best |
