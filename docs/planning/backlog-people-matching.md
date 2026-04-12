# Backlog: People Matching

**Last Updated:** 2026-04-07
**Architecture Spec:** [docs/architecture/specs/people-matching.md](../architecture/specs/people-matching.md)

---

## Done Gate

**Done Means:** When I say "looking for a deep tech investor" while wearing Omi, Alexis shows me 3 real people from my Boardy network with their names and why they match, within 2 seconds.

**Independent Judge:** GPT-5.4 (via `codex exec -m gpt-5.4`)

**Judge Inputs / Evidence:**
- 3 test queries spoken via Omi, each returning top 3 people matches in Telegram
- Latency log showing e2e < 2 seconds for people matches
- At least 2 of 3 test queries return people that a human would agree are relevant
- System correctly classifies "looking for an investor" as a people query and "how should we price rooms" as a document query

---

## Epics

| # | Epic | What's Delivered | Status |
|---|------|------------------|--------|
| 1 | People Export & Index | Neo4j profiles exported, enriched with questions, embedded into FAISS | Not Started |
| 2 | Dual Search & Classify | Sidecar classifies speech as people/document, queries both Zilliz + FAISS for people | Not Started |
| 3 | Live Demo | Omi → speech → people matches → Telegram with top 3 names | Not Started |

---

## User Stories

### Epic 1: People Export & Index

#### US-101: Export profiles from Neo4j

**As a** system
**I want** all rich profiles (name, title, skills, needs, offers) exported from Neo4j to JSON
**So that** they can be indexed for local search

**Acceptance Criteria:**
- [ ] Script connects to Neo4j using credentials from ~/boardy/.env
- [ ] Exports all persons with at least one skill, need, or offer (~3,438)
- [ ] Output: JSON file with person_id, name, title, company, skills[], needs[], offers[]
- [ ] Runs on dev-server (where Neo4j credentials live)

**Priority:** Must Have

---

#### US-102: Generate searchable text and questions per profile

**As a** system
**I want** each profile converted to searchable text with retrieval questions
**So that** conversational speech matches against people profiles

**Acceptance Criteria:**
- [ ] Profile text format: "Name — Title at Company. Skills: X, Y, Z. Needs: A. Offers: B, C"
- [ ] Gemma 4 E2B generates 3-5 retrieval questions per profile
- [ ] Questions are conversational: "Who can help with chatbot development?" not "What are the person's offers?"
- [ ] Runs on media-server GPU

**Priority:** Must Have

---

#### US-103: Build FAISS people index

**As a** system
**I want** profile texts + questions embedded into faiss_people.index
**So that** the sidecar can search people locally

**Acceptance Criteria:**
- [ ] FAISS IndexFlatIP with 768-dim BGE embeddings
- [ ] ~3,438 profiles × ~8 vectors each = ~27,000 vectors
- [ ] Metadata includes person_id, name, title, skills, offers for formatting
- [ ] Index persists at ~/omi-live-rag/data/faiss_people.index

**Priority:** Must Have

---

### Epic 2: Dual Search & Classify

#### US-201: Classify speech as people or document query

**As a** the sidecar
**I want** to determine if the user is asking about a person or a document
**So that** the right search path is triggered

**Acceptance Criteria:**
- [ ] "looking for a deep tech investor" → type: people
- [ ] "how should we price the rooms" → type: document
- [ ] "tell me about the residency program" → type: document
- [ ] "who can build AI chatbots" → type: people
- [ ] Classification happens in the existing Gemma 4 extraction call (no extra LLM call)

**Priority:** Must Have

---

#### US-202: Zilliz people search

**As a** the sidecar
**I want** to search Boardy's Zilliz offers/needs collections
**So that** pre-embedded people data is used for matching

**Acceptance Criteria:**
- [ ] MiniLM loaded at sidecar startup (~22M params, ~130MB)
- [ ] Embeds query at 384-dim, searches boardy_offers + boardy_needs
- [ ] Returns person_id, label, score for top matches
- [ ] Zilliz credentials loaded from env vars
- [ ] Falls back gracefully if Zilliz is unreachable

**Priority:** Must Have
**Dependencies:** Zilliz credentials on media-server

---

#### US-203: FAISS people search + merge

**As a** the sidecar
**I want** to search the local people FAISS index in parallel with Zilliz
**So that** both data sources contribute to matching

**Acceptance Criteria:**
- [ ] Searches faiss_people.index using BGE embeddings
- [ ] Runs in parallel with Zilliz search via asyncio
- [ ] Results merged: deduplicate by person_id, rank by best score
- [ ] Top 3 returned with name, title, and match reason

**Priority:** Must Have
**Dependencies:** US-103

---

#### US-204: Format top 3 people for Telegram

**As a** the user
**I want** people matches formatted as a readable multi-line message
**So that** I can glance at my phone and see who matches

**Acceptance Criteria:**
- [ ] Format: "1) Name — Role. Reason.\n2) Name — Role. Reason.\n3) Name — Role. Reason."
- [ ] Each line under 60 chars
- [ ] Gemma 4 writes the reason based on matched skills/offers
- [ ] If fewer than 3 matches above threshold, show only those

**Priority:** Must Have

---

### Epic 3: Live Demo

#### US-301: End-to-end people matching via Omi

**As a** the user wearing Omi
**I want** to say "looking for a deep tech investor" and see 3 matching people on Telegram
**So that** the demo works

**Acceptance Criteria:**
- [ ] Omi webhook → OpenClaw → sidecar → people search → Telegram
- [ ] 3 test queries each return relevant people
- [ ] Latency under 2 seconds end-to-end
- [ ] Document queries still work alongside people queries

**Priority:** Must Have
**Dependencies:** All above

---

## Non-Functional Requirements

### Performance
- People search (Zilliz + FAISS + merge): < 200ms
- Full pipeline (extraction + search + format): < 500ms sidecar, < 2s e2e
- Two models in GPU memory: BGE (440MB) + MiniLM (130MB) = 570MB

### Data
- People index rebuilt on-demand (not continuous sync)
- No personal data stored beyond name, title, skills, needs, offers
- Layer 3 (encrypted vulnerable data) never exported or indexed

---

## Open Questions

- [ ] How often should the people index be rebuilt? Weekly? On-demand? — Owner: Michael
- [ ] Should the classifier fall through to both searches if unsure? — Owner: start with yes

---

## Changelog

| Date | Change | Author |
|------|--------|--------|
| 2026-04-07 | Initial backlog from architecture spec | Claude Opus |
