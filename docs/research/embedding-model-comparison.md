# Embedding Model Comparison for RAG

Last updated: 2026-04-07

## Recommendation: stella_en_400M_v5 (1024 dims)

- MTEB Retrieval: 56.7 nDCG@10 (vs 41 for MiniLM, 53.3 for BGE-base)
- 435M params, ~25ms on 5090
- Matryoshka dims (can truncate to 768/512)
- Handles conversational-to-structured matching well

## Comparison

| Model | Dims | MTEB Retrieval | Params | GPU Latency | Notes |
|-------|------|---------------|--------|-------------|-------|
| all-MiniLM-L6-v2 | 384 | ~41 | 22M | ~5ms | Current Zilliz model. Fast but weak. |
| BGE-base-en-v1.5 | 768 | ~53.3 | 109M | ~15ms | Current FAISS model (fine-tuned to 94% top-1) |
| BGE-large-en-v1.5 | 1024 | ~54.3 | 335M | ~30ms | Marginal gain over base |
| nomic-embed-text-v2-moe | 768 | ~55.5 | 475M (305M active) | ~25ms | Runner-up. Native Ollama. |
| **stella_en_400M_v5** | **1024** | **~56.7** | **435M** | **~25ms** | **Recommended.** |
| GTE-large-en-v1.5 | 1024 | ~57.9 | 434M | ~35ms | Strong but limited runtime support |

## Migration Plan

- Phase 1 (demo): Use existing MiniLM for Zilliz, BGE for FAISS. Two models.
- Phase 2 (post-demo): Re-embed everything with stella. Unify to one model.
- Re-embedding Zilliz requires a batch job through Boardy's pipeline.
