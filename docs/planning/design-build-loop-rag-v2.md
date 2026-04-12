# Design-Build-Loop: RAG v2 — Question-Answer Indexing

**Created**: 2026-04-07
**Status**: BUILD
**Last Updated**: 2026-04-07

---

## 1. ITCH

### The Job to Be Done
> When the Omi system finds a match, I want the surfaced content to be actually relevant and useful, so I can get real value from my knowledge base mid-conversation.

### Current Workaround
> Naive 2KB character chunking with raw text embedding, which returns garbage matches because document statements don't match conversational questions.

### Success Criteria
> "How should we price the rooms" matches the financial model section, not the room walls analysis.

---

## 2. CHALLENGE

### Hypothesis
> Pre-generating retrieval questions per chunk and searching against those (instead of raw text) will close the speech-to-document gap.

### Kill Criteria
> If after re-indexing, fewer than 3 out of 5 topic-relevant test queries return a useful match, rethink the approach.

### Decision
- [x] Proceed to BUILD

---

## 3. BUILD

### What to Build
- Update indexer to use Gemma 4 E2B to generate 3-5 retrieval questions per chunk
- Store questions as searchable vectors, linked to source chunks for answers
- Semantic chunking: split by section headers instead of fixed character count
- Use sq-co content audit (docs/research/sq-co-content-audit.md) for chunking strategy per file
