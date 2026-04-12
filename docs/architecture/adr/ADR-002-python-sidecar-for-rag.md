# ADR-002: Python Sidecar for RAG Compute

**Date:** 2026-04-06
**Status:** Accepted

## Context

The RAG pipeline requires GPU-accelerated embedding inference (sentence-transformers + CUDA) and FAISS vector search. OpenClaw is a Node.js/TypeScript application. We need to decide where the compute lives.

## Decision

We will run a dedicated Python FastAPI service (`omi-rag-sidecar`) on localhost:8042 that handles embedding, search, and one-liner formatting. It loads the BGE model and FAISS index once at startup and holds them in GPU/CPU memory.

## Options Considered

### A: Python sidecar (chosen)
- **Pros:** Native CUDA/PyTorch support; sentence-transformers and FAISS are Python-first; model stays loaded in GPU memory; clean separation of concerns
- **Cons:** Second process to manage; inter-process communication overhead (~1ms)

### B: Node.js with ONNX runtime
- **Pros:** Single process with OpenClaw
- **Cons:** ONNX export of fine-tuned model adds complexity; FAISS has no mature Node.js binding; GPU support in ONNX-node is experimental

### C: Shell out from OpenClaw to Python per request
- **Pros:** No persistent process
- **Cons:** Model load time (~2-5s) per request is a dealbreaker; no GPU memory persistence

## Consequences

- **Positive:** Best latency (model pre-loaded on GPU). Clean Python codebase for the ML stack. Independent scaling and debugging.
- **Negative:** Must manage a second systemd service. OpenClaw plugin depends on sidecar being up.
- **Neutral:** Sidecar is stateless per-request; easy to restart without data loss.
