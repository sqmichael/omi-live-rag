# Judge Packet: Omi Live RAG Agent

**Last Updated:** 2026-04-06
**Status:** Frozen

## Done Means

While wearing Omi in a real conversation, relevant one-liner messages appear silently in my Telegram within 1 second of a topic being discussed, sourced from my knowledge base.

## Original Intent

- "I am talking to a friend in real life, and I am connected to the Omi device, it surfaces ideas or data that is relevant to the topic we are discussing, and pushes it to Telegram"
- Ambient knowledge assistant — non-intrusive, glance-when-ready
- Optimize for latency and intelligence

## Non-Negotiables

- Messages arrive silently (no notification sound/vibration)
- One-liner format, readable in 1 second
- End-to-end latency under 1 second (webhook arrival → Telegram sent)
- Uses the fine-tuned BGE embedding model (not a generic model)
- Runs on home server with 5090 GPU, accessible while mobile
- Integrates through OpenClaw (not a standalone service)

## Allowed Flex

- One-liner format/template can vary as long as it's scannable in 1 second
- Relevance threshold is tunable
- FAISS vs other vector store is an implementation choice
- Sidecar port number is arbitrary
- Chunking strategy (size, overlap) can be adjusted for quality

## Scope Exclusions

- Boardy leads DB integration (deferred to v2)
- LLM quality gate / topic extraction (deferred)
- Throttling or rate limiting
- Conversation session deduplication
- Audio processing (Omi handles STT)
- Any UI beyond Telegram messages

## Source Priority

1. This judge packet (frozen target)
2. Design-build-loop document (`docs/planning/design-build-loop.md`)
3. Backlog acceptance criteria (`docs/planning/backlog.md`)
4. Conversation history from the design session

## Required Evidence

- Sidecar `/health` endpoint returns `{"status": "ready"}` with CUDA device and index size
- Latency log (`~/omi-live-rag/logs/latency.jsonl`) showing p95 < 500ms over 10+ requests
- Screenshot of Telegram thread with messages received during a real or simulated conversation
- Relevance spot-check: 10 consecutive messages, each annotated as relevant/irrelevant by the user
- FAISS index contains embeddings from both sq-co docs and reference hub content

## Assigned Independent Judge

- Judge: GPT-5.4 (via `codex exec -m gpt-5.4`)
- Builder must not be this judge: Yes
- Judge receives: this packet + evidence artifacts listed above
- Judge evaluates against: Done Means sentence + Non-Negotiables

## Change Log

| Date | Change | Why | Approved By |
|------|--------|-----|-------------|
| 2026-04-06 | Initial packet frozen | End of SDLC-01 | Michael (pending) |
