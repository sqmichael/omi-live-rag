# Backlog: Omi Live RAG Agent

**Last Updated:** 2026-04-06
**Design-Build-Loop:** [docs/planning/design-build-loop.md](design-build-loop.md)

---

## Overview

Ambient knowledge surfacing during real-world conversations. Omi wearable captures speech, transcript segments hit a local RAG pipeline via OpenClaw, relevant one-liners are pushed silently to Telegram. See design-build-loop for full ITCH/CHALLENGE context.

---

## Done Gate

**Done Means:** While wearing Omi in a real conversation, relevant one-liner messages appear silently in my Telegram within 1 second of a topic being discussed, sourced from my knowledge base.

**Independent Judge:** GPT-5.4 (via `codex exec -m gpt-5.4`) — different model from the builder (Claude Opus).

**Judge Inputs / Evidence:**
- End-to-end latency logs (timestamp at Omi webhook arrival → Telegram send confirmation)
- Screenshot of Telegram thread showing messages received during a real conversation
- Relevance sample: 10 consecutive messages reviewed, each rated relevant/irrelevant
- FAISS index stats (document count, embedding dimensions)
- Sidecar health check response

**Rule:** The builder must not also be the final judge for done.

---

## Epics

| # | Epic | What's Delivered | Status |
|---|------|------------------|--------|
| 1 | Index & Search | sq-co + reference docs embedded in FAISS, queryable from Python | Not Started |
| 2 | RAG Sidecar | FastAPI service on GPU that accepts text, returns best match as one-liner | Not Started |
| 3 | OpenClaw Integration | Plugin receives Omi webhook, calls sidecar, sends silent Telegram message | Not Started |
| 4 | Live Wire | Omi configured, end-to-end working with real conversation | Not Started |

---

## User Stories

### Epic 1: Index & Search

#### US-001: Embed sq-co documents into FAISS index

**As a** system
**I want** all markdown documents in ~/sq-co/docs/ embedded and stored in a FAISS index
**So that** they can be searched by semantic similarity at query time

**Acceptance Criteria:**
- [ ] Given the sq-co docs directory, when the indexer runs, then all .md files are chunked, embedded with the fine-tuned BGE model, and stored in a FAISS index
- [ ] Given the FAISS index exists, when queried with a text string, then the top-N most similar chunks are returned with scores and source file paths
- [ ] Given a chunk, when retrieved, then it includes metadata: source file path, chunk index, first 100 chars of content

**Priority:** Must Have
**Dependencies:** Fine-tuned BGE model at `~/reference/embedding-finetune/outputs/bge-base-en-v1.5-reference/`

**Functional Details:**
- **Trigger:** Manual script execution (`python indexer.py`)
- **Inputs:** All `.md` files under `~/sq-co/docs/` + existing content in `~/reference/embedding-finetune/content-store/content_store.jsonl`
- **Process:** Read files → chunk (512 tokens, 50 token overlap) → embed with BGE model on GPU → build FAISS index → save to disk
- **Outputs:** FAISS index file + metadata JSON mapping chunk IDs to source/content
- **Error Cases:** File read errors logged and skipped; empty files skipped

**Technical Notes:**
- Use sentence-transformers to load the fine-tuned model
- FAISS IndexFlatIP (inner product, since BGE uses normalized embeddings = cosine similarity)
- Persist index to `~/omi-live-rag/data/faiss.index` and metadata to `~/omi-live-rag/data/metadata.json`

---

#### US-002: Merge reference hub content into unified index

**As a** system
**I want** the existing reference hub content vectors merged into the same FAISS index as sq-co
**So that** all knowledge is searchable from a single index

**Acceptance Criteria:**
- [ ] Given the content store at `~/reference/embedding-finetune/content-store/content_vectors.db`, when the indexer runs, then those embeddings are included in the FAISS index alongside sq-co docs
- [ ] Given a query, when searching the unified index, then results can come from either sq-co or reference hub sources

**Priority:** Must Have
**Dependencies:** US-001

**Technical Notes:**
- Existing embeddings in content_vectors.db are from the same BGE model (verify dimension match: should be 768)
- Extract embeddings from SQLite BLOB column, merge into FAISS index
- Metadata must distinguish source: `sq-co` vs `reference-hub`

---

### Epic 2: RAG Sidecar

#### US-003: FastAPI sidecar accepts text and returns best match

**As a** calling service (OpenClaw plugin)
**I want** to POST a transcript segment to the sidecar and receive back a one-liner match
**So that** the RAG logic is encapsulated in a single service

**Acceptance Criteria:**
- [ ] Given the sidecar is running, when a POST request with `{"text": "..."}` hits `/match`, then a JSON response with `{"match": "one-liner string", "source": "file.md", "score": 0.85}` is returned
- [ ] Given a transcript segment with no relevant match (score below threshold), when queried, then `{"match": null}` is returned
- [ ] Given a request, when processed, then response time is under 50ms (excluding network)

**Priority:** Must Have
**Dependencies:** US-001, US-002

**Functional Details:**
- **Trigger:** HTTP POST to `localhost:8042/match`
- **Inputs:** `{"text": "transcript segment text", "top_k": 1}`
- **Process:** Embed text with BGE model → search FAISS index → if top score > threshold → format one-liner from chunk content + source → return
- **Outputs:** `{"match": "You mentioned X — see: [snippet]", "source": "sq-co/docs/business/phase-2.md", "score": 0.82}` or `{"match": null}`
- **Error Cases:** Model not loaded → 503; malformed request → 400

**Technical Notes:**
- Model and FAISS index loaded once at startup, held in memory
- Port 8042 (arbitrary, localhost only)
- One-liner format: `"[topic keyword] — [relevant snippet, max 80 chars] (source)"`

---

#### US-004: Sidecar loads model and index on startup

**As a** system operator
**I want** the sidecar to load the BGE model onto GPU and the FAISS index into memory at startup
**So that** query latency is minimal with no cold starts

**Acceptance Criteria:**
- [ ] Given the sidecar starts, when the lifespan handler completes, then the BGE model is loaded on CUDA and the FAISS index is in memory
- [ ] Given the model is loaded, when a health check hits `/health`, then `{"status": "ready", "index_size": N, "device": "cuda"}` is returned
- [ ] Given the GPU is unavailable, when startup is attempted, then it falls back to CPU with a warning log

**Priority:** Must Have
**Dependencies:** US-001

---

### Epic 3: OpenClaw Integration

#### US-005: OpenClaw plugin receives Omi transcript webhook

**As a** the Omi device
**I want** to POST real-time transcript segments to OpenClaw's webhook endpoint
**So that** the system can process my live speech

**Acceptance Criteria:**
- [ ] Given Omi is configured with the webhook URL, when a transcript segment is generated, then OpenClaw receives the POST at the configured path
- [ ] Given the webhook payload contains `{"segments": [...]}`, when received, then each segment's text is extracted and forwarded to the sidecar
- [ ] Given the webhook receives a request, when processed, then the arrival timestamp is logged for latency tracking

**Priority:** Must Have
**Dependencies:** Tailscale serve on OpenClaw, Omi Developer Mode webhook config

**Functional Details:**
- **Trigger:** Omi real-time transcript webhook POST
- **Inputs:** Omi payload: `{"segments": [{"text": "...", "speaker": "SPEAKER_00", "is_user": true, "start": 10.0, "end": 15.0}], "session_id": "..."}`
- **Process:** Extract segment texts → concatenate into single string → POST to sidecar `/match` → if match returned → send Telegram
- **Outputs:** Telegram silent message or nothing
- **Error Cases:** Sidecar unreachable → log error, skip; Omi sends empty segments → skip

**Technical Notes:**
- Plugin type: OpenClaw hook or plugin (determine during build based on what fits better)
- Webhook path: to be determined during OpenClaw plugin setup
- Must handle Omi's auth token in webhook header for validation

---

#### US-006: Plugin sends silent Telegram message with match result

**As a** the user (Michael)
**I want** relevant RAG matches delivered as silent Telegram messages to a dedicated chat
**So that** I can glance at them without disrupting my conversation

**Acceptance Criteria:**
- [ ] Given the sidecar returns a match, when the plugin sends it, then a Telegram message appears in the designated chat with `disable_notification: true`
- [ ] Given the message content, when displayed, then it is a single line readable in under 1 second
- [ ] Given multiple matches in rapid succession, when sent, then each is a separate message (no batching)

**Priority:** Must Have
**Dependencies:** US-005, US-003, OpenClaw Telegram bot (@PF_claw_bot)

**Functional Details:**
- **Trigger:** Sidecar returns a non-null match
- **Inputs:** `{"match": "one-liner", "source": "file.md", "score": 0.82}`
- **Outputs:** Telegram message: the one-liner text only (no metadata in v1)
- **Error Cases:** Telegram API failure → log, do not retry

---

### Epic 4: Live Wire

#### US-007: Configure Omi device with webhook URL

**As a** the user
**I want** Omi Developer Mode configured to send real-time transcripts to my OpenClaw endpoint
**So that** the pipeline is connected end-to-end

**Acceptance Criteria:**
- [ ] Given Omi app Developer Mode is enabled, when the webhook URL is set to the OpenClaw Tailscale endpoint, then transcript segments are POSTed during conversations
- [ ] Given the webhook is configured, when I speak near the Omi device, then segments appear in the sidecar logs within 2 seconds

**Priority:** Must Have
**Dependencies:** US-005, Tailscale funnel or public endpoint

---

#### US-008: End-to-end latency validation

**As a** the user
**I want** to verify that the full pipeline (speech → Telegram) completes within 1 second
**So that** the experience feels real-time

**Acceptance Criteria:**
- [ ] Given a real conversation with Omi, when a topic is discussed, then the Telegram message arrives within 1 second of the transcript segment hitting the server
- [ ] Given 10 consecutive webhook arrivals, when timed, then p95 latency from webhook arrival to Telegram send confirmation is under 500ms

**Priority:** Must Have
**Dependencies:** US-003, US-005, US-006, US-007

**Functional Details:**
- **Trigger:** Manual test: have a real conversation wearing Omi
- **Inputs:** Live speech
- **Process:** Full pipeline
- **Outputs:** Telegram messages + latency log file at `~/omi-live-rag/logs/latency.jsonl`

---

## Non-Functional Requirements

### Performance
- Sidecar query response: < 50ms (local, excluding network)
- End-to-end pipeline (webhook arrival → Telegram sent): < 500ms p95
- FAISS index size: support up to 50,000 chunks without degradation

### Reliability
- Sidecar runs as systemd user service, auto-restarts on crash
- OpenClaw plugin failure must not affect other OpenClaw functionality

### Data
- No conversation audio or transcript text is persisted beyond the current request
- FAISS index and metadata stored at `~/omi-live-rag/data/`
- Latency logs stored at `~/omi-live-rag/logs/`

---

## Open Questions

- [ ] What relevance score threshold should trigger a Telegram message? Start with 0.5, tune during dogfooding — Owner: Michael
- [ ] Does Omi Developer Mode webhook require auth token validation? — Owner: verify during US-007
- [ ] Should segments from all speakers be processed, or only non-user speech? — Owner: Michael (start with all speakers)
- [ ] Tailscale serve vs funnel for Omi webhook — serve requires Omi on same tailnet, funnel is public — Owner: verify Omi's network path

---

## Changelog

| Date | Change | Author |
|------|--------|--------|
| 2026-04-06 | Initial backlog created from design-build-loop | Claude Opus |
