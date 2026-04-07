# Judge Packet: People Matching

**Last Updated:** 2026-04-07
**Status:** Frozen

## Done Means

When I say "looking for a deep tech investor" while wearing Omi, Alexis shows me 3 real people from my Boardy network with their names and why they match, within 2 seconds.

## Original Intent

- "I am saying things like 'looking for an investor that invests in deep tech' and we are able to go to boardy db and pull out top matches based on semantics to surface the top 3 matches"
- Demo scenario: live conversation, real-time people surfacing
- Must work alongside existing document RAG (not replace it)

## Non-Negotiables

- Returns real people names from Boardy's 3,438+ rich profiles
- Top 3 matches, ranked by relevance
- End-to-end latency under 2 seconds (speech → Telegram)
- Correctly distinguishes people queries from document queries
- Does not expose Layer 3 (encrypted) data — only name, title, skills, offers

## Allowed Flex

- Exact Telegram message format can vary
- Zilliz vs FAISS weighting is tunable
- Number of retrieval questions per profile can vary
- Threshold for "relevant match" is tunable

## Scope Exclusions

- Re-embedding Zilliz with stella (post-demo)
- Continuous sync from Boardy DB (manual rebuild for now)
- Full hybrid 5-signal matching from Boardy's graph_queries.py (too complex for v1)
- Intro/consent tracking

## Source Priority

1. This judge packet
2. Architecture spec (docs/architecture/specs/people-matching.md)
3. Backlog (docs/planning/backlog-people-matching.md)

## Required Evidence

- 3 test queries via Omi, each returning people matches in Telegram screenshot
- Latency log showing e2e < 2 seconds
- Relevance check: human rates at least 2 of 3 queries as returning relevant people
- Classifier correctly routes "looking for investor" → people and "how to price rooms" → document
- Health endpoint shows both indexes loaded + Zilliz reachable

## Assigned Independent Judge

- Judge: GPT-5.4 (via `codex exec -m gpt-5.4`)
- Builder must not be this judge: Yes
- Judge receives: this packet + evidence artifacts
- Judge evaluates against: Done Means + Non-Negotiables

## Change Log

| Date | Change | Why | Approved By |
|------|--------|-----|-------------|
| 2026-04-07 | Initial packet frozen | End of SDLC-01 | Michael (pending) |
