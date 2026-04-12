# System Architecture: Omi Live RAG Agent

**Last Updated:** 2026-04-06
**Status:** Draft (v1 scope)

---

## Overview

Ambient knowledge surfacing system. An Omi wearable device captures live conversation audio, transcribes it, and pushes transcript segments via webhook to a home server. The server embeds the text, searches a local vector index for relevant knowledge, and delivers one-liner matches as silent Telegram messages.

### Key Constraints

- Latency: < 500ms p95 from webhook arrival to Telegram send
- Compute: 5090 GPU on home server (not portable)
- Network: Omi → internet → Tailscale → home server
- No persistent conversation state in v1
- No LLM in the hot path in v1

---

## Architecture Diagram

```
                        ┌─────────────────────────────────────────────┐
                        │            Home Server (5090 GPU)           │
                        │                                             │
 ┌──────┐   HTTPS POST  │  ┌──────────────┐    localhost    ┌───────────────────┐
 │ Omi  │ ──────────────►│  │  OpenClaw    │ ──────────────► │  Python Sidecar   │
 │Device│  /hooks/omi    │  │  (Node.js)   │  POST :8042    │  (FastAPI)        │
 └──────┘                │  │              │ ◄────────────── │                   │
                        │  │  - webhook rx │  JSON response  │  - BGE model/GPU  │
                        │  │  - auth check │                │  - FAISS index    │
                        │  │  - TG send    │                │  - match logic    │
                        │  └──────┬───────┘                └───────────────────┘
                        │         │                                             │
                        │         │ Telegram Bot API                            │
                        └─────────┼─────────────────────────────────────────────┘
                                  │
                                  ▼
                        ┌──────────────┐
                        │  Telegram    │
                        │  (@PF_claw)  │ ──► Phone (silent msg)
                        └──────────────┘
```

---

## Components

### 1. Omi Device (external)

**Responsibility:** Capture audio, transcribe, push segments.
**Interface:** HTTP POST webhook with JSON payload.
**Data owned:** None (stateless from our perspective).
**Configuration:** Omi app → Developer Mode → Real-time Transcript Webhook URL.

**Payload contract (inbound):**
```json
POST {webhook_url}?uid={user_id}&session_id={session_id}

{
  "segments": [
    {
      "text": "string",
      "speaker": "SPEAKER_00",
      "speaker_id": 0,
      "is_user": true,
      "start": 10.0,
      "end": 15.0
    }
  ],
  "session_id": "string"
}
```

---

### 2. OpenClaw Plugin (`omi-transcript`)

**Responsibility:** Webhook ingress, payload transformation, Telegram delivery.
**Interface:** Receives HTTP POST from Omi, calls sidecar, sends Telegram.
**Dependencies:** OpenClaw runtime, Telegram plugin, Python sidecar.
**Data owned:** None (stateless passthrough, logs only).

**Behavior:**
1. Receive Omi webhook POST
2. Validate request (auth token if Omi sends one)
3. Extract segment texts, concatenate into single query string
4. POST to sidecar at `http://localhost:8042/match`
5. If sidecar returns a match → send silent Telegram message via OpenClaw's Telegram API
6. If no match or sidecar error → log, do nothing
7. Log timestamp at each stage for latency tracking

**Plugin type decision:** See ADR-001.

---

### 3. Python RAG Sidecar (`omi-rag-sidecar`)

**Responsibility:** Embedding, vector search, one-liner formatting.
**Interface:** HTTP API on localhost:8042.
**Dependencies:** sentence-transformers, FAISS, CUDA runtime.
**Data owned:** FAISS index, chunk metadata.

**Endpoints:**

```
GET /health
  Response: {
    "status": "ready" | "loading",
    "index_size": int,
    "device": "cuda" | "cpu",
    "model": "bge-base-en-v1.5-reference"
  }

POST /match
  Request: {
    "text": "transcript segment text",
    "top_k": 1,
    "threshold": 0.5
  }
  Response: {
    "match": "one-liner string" | null,
    "source": "sq-co/docs/business/phase-2.md",
    "score": 0.82,
    "latency_ms": 15
  }

POST /reindex
  Request: {}
  Response: {
    "status": "ok",
    "chunks_indexed": int
  }
```

**Startup sequence:**
1. Load fine-tuned BGE model onto GPU (`~/reference/embedding-finetune/outputs/bge-base-en-v1.5-reference/`)
2. Load FAISS index from disk (`~/omi-live-rag/data/faiss.index`)
3. Load metadata mapping from disk (`~/omi-live-rag/data/metadata.json`)
4. Bind to `localhost:8042`
5. If GPU unavailable → fall back to CPU with warning

**Match logic:**
1. Encode input text with BGE model → 768-dim vector
2. Search FAISS index for top-k nearest neighbors (inner product)
3. If top score < threshold → return null
4. Format one-liner: extract topic keyword from chunk, append snippet
5. Return match + source + score

---

### 4. Indexer Script

**Responsibility:** One-time (re-runnable) batch job to build the FAISS index.
**Interface:** CLI script.
**Dependencies:** sentence-transformers, FAISS, BGE model.

**Data sources:**
| Source | Path | Format |
|--------|------|--------|
| sq-co docs | `~/sq-co/docs/**/*.md` | Markdown |
| Reference hub content | `~/reference/embedding-finetune/content-store/content_vectors.db` | SQLite with pre-computed embeddings |

**Process:**
1. Scan sq-co docs → read each .md file
2. Chunk: 512 tokens, 50 token overlap, preserve paragraph boundaries
3. Embed each chunk with BGE model on GPU
4. Extract existing embeddings from `content_vectors.db`
5. Combine all vectors into single FAISS IndexFlatIP
6. Save index to `~/omi-live-rag/data/faiss.index`
7. Save metadata to `~/omi-live-rag/data/metadata.json`

**Metadata schema per chunk:**
```json
{
  "id": 0,
  "source_type": "sq-co" | "reference-hub",
  "file_path": "sq-co/docs/business/phase-2.md",
  "chunk_index": 3,
  "preview": "First 100 chars of chunk content...",
  "title": "Phase 2 Strategy"
}
```

---

## Data Architecture

### Data Stores

| Store | Engine | Purpose | Location |
|-------|--------|---------|----------|
| FAISS index | FAISS (in-memory, persisted to disk) | Vector similarity search | `~/omi-live-rag/data/faiss.index` |
| Chunk metadata | JSON file (loaded into memory) | Map vector IDs to source info | `~/omi-live-rag/data/metadata.json` |
| Latency logs | JSONL append-only | Performance monitoring | `~/omi-live-rag/logs/latency.jsonl` |

### Data Flow

```
Indexer (batch):
  sq-co .md files ──► chunk ──► embed (BGE/GPU) ──► FAISS index
  content_vectors.db ──► extract ──────────────────► FAISS index

Runtime (per request):
  Omi segment text ──► OpenClaw ──► Sidecar
    ──► embed (BGE/GPU, ~10ms)
    ──► FAISS search (~5ms)
    ──► format one-liner
    ──► return to OpenClaw
    ──► Telegram silent send
```

### No Persistent State in v1

- No conversation tracking across segments
- No deduplication of repeated topics
- No user session state
- Each webhook is processed independently

---

## Integrations

| System | Protocol | Direction | Auth |
|--------|----------|-----------|------|
| Omi Cloud | HTTPS webhook POST | Inbound | Bearer token (if Omi sends one) |
| Telegram Bot API | HTTPS | Outbound | Bot token (existing @PF_claw_bot) |
| Sidecar ↔ OpenClaw | HTTP localhost | Bidirectional | None (localhost only) |

---

## Cross-Cutting Concerns

### Logging

- OpenClaw plugin: log webhook arrival timestamp, sidecar call duration, Telegram send result
- Sidecar: log embed time, search time, match score, total latency
- Format: structured JSON to `~/omi-live-rag/logs/latency.jsonl`

**Latency log entry:**
```json
{
  "ts": "2026-04-06T14:23:01.123Z",
  "session_id": "abc123",
  "webhook_received_ms": 1712412181123,
  "embed_ms": 8,
  "search_ms": 4,
  "total_sidecar_ms": 14,
  "telegram_send_ms": 150,
  "e2e_ms": 180,
  "match_score": 0.82,
  "match_source": "sq-co/docs/business/phase-2.md"
}
```

### Error Handling

| Failure | Behavior |
|---------|----------|
| Sidecar unreachable | OpenClaw logs error, drops request silently |
| FAISS index missing | Sidecar returns 503 on `/match`, 200 on `/health` with `status: "loading"` |
| GPU unavailable | Sidecar falls back to CPU, logs warning |
| Telegram API failure | Log error, do not retry |
| Omi sends empty segments | Skip, return 200 to Omi |
| Malformed Omi payload | Return 400, log warning |

### Configuration

| Setting | Location | Default |
|---------|----------|---------|
| Sidecar port | Env var `OMI_SIDECAR_PORT` | 8042 |
| Match threshold | Env var `OMI_MATCH_THRESHOLD` | 0.5 |
| Top-k results | Env var `OMI_TOP_K` | 1 |
| FAISS index path | Env var `OMI_INDEX_PATH` | `~/omi-live-rag/data/faiss.index` |
| Metadata path | Env var `OMI_METADATA_PATH` | `~/omi-live-rag/data/metadata.json` |
| Telegram chat ID | Env var `OMI_TELEGRAM_CHAT_ID` | (must be set) |
| Log path | Env var `OMI_LOG_PATH` | `~/omi-live-rag/logs/latency.jsonl` |

---

## Deployment

### Infrastructure

Single home server running:
- OpenClaw (existing systemd user service: `openclaw-gateway.service`)
- Python sidecar (new systemd user service: `omi-rag-sidecar.service`)
- Tailscale (existing, serves OpenClaw)

### Network Path

```
Omi device (mobile network)
  → Omi Cloud (processes audio, generates transcript)
  → HTTPS POST to Tailscale hostname (funnel or serve)
  → OpenClaw HTTP server
  → localhost:8042 (sidecar)
```

**Tailscale consideration:** Omi Cloud sends the webhook, not the Omi device directly. This means the webhook URL must be publicly reachable — requires **Tailscale Funnel** (not just Serve, which is tailnet-only). Alternatively, a lightweight reverse proxy with a public domain could work.

### Service Management

```bash
# Sidecar
systemctl --user start omi-rag-sidecar
systemctl --user enable omi-rag-sidecar

# OpenClaw (already running)
systemctl --user restart openclaw-gateway
```

### File Layout

```
~/omi-live-rag/
├── docs/
│   ├── planning/
│   │   ├── design-build-loop.md
│   │   ├── backlog.md
│   │   └── judge-packet.md
│   └── architecture/
│       ├── system.md          ← this file
│       ├── specs/
│       └── adr/
├── sidecar/
│   ├── main.py                ← FastAPI app
│   ├── indexer.py             ← batch index builder
│   ├── requirements.txt
│   └── omi-rag-sidecar.service
├── plugin/
│   ├── openclaw.plugin.json
│   └── src/
│       └── index.js           ← OpenClaw plugin
├── data/
│   ├── faiss.index
│   └── metadata.json
└── logs/
    └── latency.jsonl
```
