# Boardy DB Integration for RAG

Last updated: 2026-04-07

## Summary

Three-tier DB, all queryable in <200ms. Existing code in ~/boardy/ covers all query patterns — need only a thin routing layer.

**Dimension mismatch:** Zilliz uses 384-dim (all-MiniLM-L6-v2), our RAG uses 768-dim (BGE fine-tuned). Need to use MiniLM for Zilliz queries or re-embed.

## Query Strategy by Mention Type

| Mention Type | Primary DB | Query Pattern | Latency | Reusable Code |
|--------------|-----------|---------------|---------|---------------|
| Person name/email | PostgreSQL | Direct index lookup | <50ms | `person.py` → `get_person_by_email()` |
| Company | PG + Neo4j | Sector lookup + company node | <100ms | Direct SQL + Cypher |
| Skill | Neo4j | `(:Skill {name})<-[:HAS_SKILL]-(p)` | <50ms | `graph_queries.py` |
| Sector | PostgreSQL | `layer1_profile['sector']` (indexed) | <100ms | Direct SQL |
| Need/gap | Zilliz | Embed query, search needs collection | 100-150ms | `vector_store.py` → `search_offers_for_needs()` |
| Offer | Zilliz | Embed query, search offers collection | 100-150ms | `vector_store.py` → `search_needs_for_offers()` |
| Topic expert | Neo4j + Zilliz | 2-hop graph + embedding rerank | 150-200ms | Combine existing |

## PostgreSQL

- **Connection:** `DATABASE_URL` env var, asyncpg driver
- **Key table:** `persons` — email (unique indexed), full_name, layer1_profile (JSONB: role, company, sector, skills), layer2_profile (JSONB: challenges, needs, goals)
- **Also:** `conversations` (transcripts), `intros` (matches with consent)
- **Scripts:** `show_one.py`, `check_stamps.py`, `debug_names.py`

## Neo4j

- **Connection:** AuraDB SaaS, `NEO4J_URI`/`USER`/`PASSWORD` env vars
- **Node types:** Person, Company, Skill, Sector, Location, Role, Topic, Need, Offer, Motivation, Event
- **Key relationships:** HAS_SKILL, AT_COMPANY, IN_SECTOR, HAS_NEED, HAS_OFFER, KNOWS, ATTENDED
- **Useful Cypher patterns:**
  - People by skill: `MATCH (p)-[:HAS_SKILL]->(s:Skill {name: $skill}) RETURN p LIMIT 5`
  - People in sector: `MATCH (p)-[:IN_SECTOR]->(s:Sector {name: $sector}) RETURN p LIMIT 5`
  - Shared topics: 2-hop through Topic nodes
- **Code:** `graph_queries.py` (1800+ lines, all patterns built)

## Zilliz

- **Connection:** Zilliz Cloud Serverless, `ZILLIZ_URI`/`TOKEN` env vars
- **Collections:** boardy_needs, boardy_offers, boardy_focus, boardy_interests, boardy_events (all 384-dim cosine)
- **Batch limit:** 10 vectors per search request
- **Code:** `vector_store.py` — `search_offers_for_needs()`, `search_needs_for_offers()`, `search_events()`

## Integration Approach

Build ~200 lines of routing code in the sidecar that:
1. Takes extracted topic/entity from Gemma 4
2. Classifies mention type (person, skill, sector, need)
3. Routes to appropriate DB
4. Returns formatted context for the one-liner

All query functions already exist in ~/boardy/app/ — just import and call.
