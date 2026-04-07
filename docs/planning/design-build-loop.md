# Design-Build-Loop: Omi Live RAG Agent

**Created**: 2026-04-06
**Status**: BUILD
**Last Updated**: 2026-04-06

---

## 1. ITCH

### The Job to Be Done
> When I am having a real-world conversation with someone, I want to have relevant knowledge, data, and connections surfaced to me silently, so I can be better informed in the moment without breaking the flow.

### Current Workaround
> My current workaround is remembering everything or looking things up after the conversation, which is painful because the moment passes and I lose the context where the information would have been most useful.

### Success Criteria
> I'll know this is solved when I glance at my phone during a natural pause and see a useful one-liner that connects what we're discussing to something in my knowledge base or network.

### Notes
- Frequency: daily conversations with friends, collaborators, potential partners
- Omi wearable device captures audio and transcribes in real-time
- Output modality: Telegram silent messages (no vibration/sound), glance-when-ready
- Message format: one-liner, scannable in 1 second
- Volume: high (every topic shift) — tune down later based on dogfooding

---

## 2. CHALLENGE

### Assumptions Being Made
- [x] Omi's real-time transcript webhook fires fast enough for "live" feel — **mitigated:** log timestamps in v1, fallback to raw audio + own STT if too slow
- [x] Embeddings trained on structured docs will match messy spoken language — **risk acknowledged:** semantic gap between speech and doc titles. Options: LLM topic extraction, conversational paraphrases in training data, or test as-is first
- [x] One-liners will be useful enough to justify the system — **can only validate by dogfooding**

### Simpler Alternatives Considered
| Alternative | Why Not (or Why Maybe) |
|-------------|------------------------|
| Just use Omi's built-in AI chat after conversations | No real-time value; post-conversation only |
| Manually search notes during conversation | Breaks conversational flow |
| Full LLM reasoning per segment | Too slow, too expensive for ambient use |
| Skip leads DB, just do local docs | **Yes — this is v1 scope** |

### Hypothesis
> I believe that embedding live transcript segments and matching against my knowledge base will surface relevant context during real conversations.
> I'll know this is true when at least 1 in 5 Telegram messages during a conversation makes me think "yes, that's useful."

### Kill Criteria
> If after one week of wearing Omi in 5+ real conversations, fewer than 1 in 5 messages are relevant, the approach needs a pivot (likely adding LLM topic extraction pass).

### Decision
- [x] Proceed to BUILD
- [ ] Pivot idea
- [ ] Kill it

---

## 3. BUILD

### What to Build (v1 — minimum testable)

**Architecture:**
```
Omi (wearable, on person)
  → Real-time transcript webhook (HTTPS)
  → OpenClaw plugin (webhook ingress + Telegram output)
    ↕ localhost HTTP
  → Python sidecar (FastAPI on home server, 5090 GPU)
    → Embed transcript with fine-tuned BGE model (~10ms)
    → FAISS search against local vector index (~5ms)
    → Format one-liner
  → Telegram Bot API via OpenClaw (@PF_claw_bot, silent message)
  → Phone
```

**Components:**

| Component | Description |
|-----------|-------------|
| OpenClaw plugin (`omi-transcript`) | Receives Omi webhook at `/hooks/omi`, forwards to Python sidecar, sends Telegram result |
| Python sidecar (`omi-rag-sidecar`) | FastAPI service: loads BGE model on GPU, holds FAISS index in memory, returns one-liner |
| Indexer script | One-time: embed sq-co + reference docs into FAISS index |
| Telegram channel | Dedicated silent thread for RAG outputs |

**Data sources (v1):**
- Fine-tuned BGE embeddings (`~/reference/embedding-finetune/outputs/bge-base-en-v1.5-reference/`)
- sq-co docs (~357 markdown files) — need to embed and index
- Reference hub content (already in `content_vectors.db`) — migrate to FAISS

**Deferred to v2:**
- Boardy leads DB (Postgres/Neo4j/Zilliz) queries
- LLM topic extraction pass for better speech-to-doc matching
- Throttling / relevance threshold tuning
- Conversation session deduplication

**Latency budget:**
| Hop | Estimate |
|-----|----------|
| Omi → server (Tailscale) | ~50-100ms |
| Embed (5090 GPU) | ~10ms |
| FAISS search | ~5ms |
| Telegram send | ~100-200ms |
| **Total** | **~200-400ms** |

### Key Decisions
| Decision | Rationale |
|----------|-----------|
| OpenClaw as server, not standalone FastAPI | Already has Tailscale, Telegram, webhook infra |
| Python sidecar for RAG | Embedding/FAISS need Python + CUDA; OpenClaw is Node.js |
| FAISS over SQLite vector store | In-memory, GPU-accelerated, faster for this scale |
| Skip leads DB in v1 | Reduces complexity; local docs test the core hypothesis |
| No LLM gate in v1 | Keep volume high, tune after dogfooding |
| No throttling in v1 | Want to see raw signal before filtering |

### Build Date
2026-04-06

---

## 4. DOGFOOD

### Dogfood Period
2026-04-06 → ongoing

### Friction Log

| Date | What I Was Doing | What Went Wrong / Felt Off | Severity (1-3) |
|------|------------------|---------------------------|----------------|
| 2026-04-06 | First test conversation | Omi Developer Mode webhook didn't fire during conversation — only after. Had to re-configure. | 3 |
| 2026-04-06 | Speaking near Omi | Real-time webhooks now arriving, but all "No match" — speech too generic | 2 |
| 2026-04-06 | Talking about room pricing | Matched chunk about physical room walls instead of pricing strategy — raw embedding can't handle speech-to-doc semantic gap | 3 |
| 2026-04-06 | Got a match for "builders village" | One-liner was garbage: first 100 chars of a LinkedIn post with no context | 3 |
| 2026-04-06 | After adding Gemma 4 topic extraction + LLM formatting | Outputs now make sense ("Building a live-in residency for AI workers in Singapore") but corpus is too thin — most queries return no match | 2 |

### Categorized Issues

**Quick Fixes (< 30 min)**
- [x] One-liner format was garbage — fixed with LLM formatting via Gemma 4 E2B
- [x] Threshold too low (0.35) returned noise — reset to 0.5

**Worth Doing Eventually**
- [ ] Proper RAG: better chunking, more content sources, structured knowledge graph
- [ ] Boardy leads DB integration (v2 scope)
- [ ] Cloudflare Tunnel URL changes on restart — need permanent domain or named tunnel
- [ ] Deduplicate repeated topic matches across segments in same conversation

**Tolerable (not worth fixing)**
- First Gemma 4 call is slow (~6s cold load) — subsequent calls are ~180ms

**Design Flaw Signals**
- [ ] Raw embedding of speech text produces poor matches — LLM topic extraction is mandatory, not optional
- [ ] Corpus is too thin (603 chunks) and not structured for conversational retrieval — needs proper RAG overhaul

---

## 5. REFLECT

### Usage Reality
- Did I actually use it? [Yes/No/Sometimes]
- How often? [Daily/Weekly/Rarely/Never]

### Hypothesis Validation
- Was the core hypothesis validated? [Yes/No/Partially]
- Evidence: [What happened]

### Decision
- [ ] **Iterate** — Fix top issues, continue dogfooding
- [ ] **Polish** — Core works, ready to add UI/docs/etc.
- [ ] **Pivot** — Rethink the approach (back to CHALLENGE)
- [ ] **Kill** — Not worth continuing
- [ ] **Ship** — Ready for broader use

### Next Steps
1. [Specific action]
2. [Specific action]

---

## Iteration Log

### Iteration 1: [date]
**Phase**: [BUILD/DOGFOOD/REFLECT]
**Changes**: [What changed]
**Result**: [What happened]
