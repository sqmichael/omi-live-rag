# sq-co Content Audit for RAG

Last updated: 2026-04-07

## Summary

- **Total files cataloged:** 77 markdown files
- **HIGH RAG value:** 27 files
- **MEDIUM RAG value:** 38 files  
- **LOW RAG value:** 12 files
- **Skip (data/auto-generated):** ~50+ JSON batch files

## HIGH RAG VALUE

### Strategic & Business Direction

| File | Coverage | Content Type | Chunk Strategy |
|------|----------|--------------|----------------|
| `business/final/SQ-Collective-Master-Strategy.md` | Complete strategic thesis, 90-day phases (Control, Cash Engine, Scale), operating model, risk register | Strategy, decision | By section (9) |
| `business/final/SQ-Collective-Strategic-Report-2026-02-25.md` | Executive summary, diagnosis, positioning, phase details, monetization, partner strategy (Lionel, Ryan, Rovik, Eric), risk mitigation | Strategy, decision | By section (11) |
| `business/phase-1/00-summary.md` | Phase 1 deliverables overview | Strategy | By deliverable (5) |
| `business/phase-1/01-positioning.md` | Core positioning statement | Strategy | Whole file |
| `business/phase-1/02-partner-policy.md` | Partner tiering (space_only, co_delivery, growth_partner), commercial terms, approval workflow | Strategy, financial | By tier |
| `business/phase-1/03-openclaw-offer-stack.md` | Pricing: Install Clinic (USD 2,500), Managed Service (USD 6,000/mo), Training (USD 1,200) | Financial, pricing | By offer (3) |
| `business/phase-3/04-partner-tiering-model.md` | Partner tiering definitions, upgrade/downgrade triggers | Strategy | By tier |

### Residency Program

| File | Coverage | Content Type | Chunk Strategy |
|------|----------|--------------|----------------|
| `residence/tender/concept-proposal-draft.md` | 362 Holland Road proposal: operator profile, 10-12 residents + 4-6 fellows, spatial concept, financial model (S$43-64K/mo revenue, S$429K CAPEX, 25-35% margin) | Strategy, financial | By section (7) |
| `residence/tender/room-allocation-plan.md` | 10 master rooms (S$3,500-4,500), 8 singles (S$2,500), 12 capsule beds (S$1,200/bed), 2 pods (S$2,000). Total: 32 beds, S$75-78K/mo | Financial | By room tier |
| `residence/tender/analysis-log.md` | Tender analysis: spatial context, financial comparison, interview insights, evaluation scoring, decisions made/pending | Financial, decision | By section (6) |
| `residence/comparable-residency-programs.md` | 14 programs benchmarked: Network School, EF, SPC, Recurse, Launch House, HF0 etc. Pricing, models, gaps | Research | By program (14) |
| `residence/alternative-business-models-research.md` | Alternative revenue streams, sustainability factors | Research | By model type |
| `residence/interviews/2026-04-02-terrence.md` | Between-jobs builder, "intensive build + monetization in 1-2 months," cost sensitive | Customer insight | Whole file |
| `residence/interviews/2026-04-02-hansel.md` | Venture builder, WTP max S$2K/mo, needs single room + privacy | Customer insight | Whole file |
| `residence/interviews/2026-04-02-henrik.md` | 12-year founder, wants part-time flexible model, concerned about community quality | Customer insight | Whole file |
| `residence/interviews/2026-04-02-umang.md` | Software engineer, budget-conscious (S$10/day), barrier: 9-to-5 job | Customer insight | Whole file |
| `residence/tender/coliwoo-market-data.md` | Coliwoo 14 properties, Bukit Timah Fire Station comp: S$3,650-4,500/mo | Market research | By property |
| `plans/2026-04-06-residency-pricing-poll.md` | WTP survey plan: extract Boardy contacts, segment by ICP, 5-question survey | Process | By task (5) |

### AI Products

| File | Coverage | Content Type | Chunk Strategy |
|------|----------|--------------|----------------|
| `business/ai-kaki/ai-kaki-v1-report.md` | AI salon for business operators, NOT a workshop. "Better filter" for AI usefulness | Product, strategy | By section (7) |
| `business/ai-guild/v1-institutional-spec.md` | Applied AI Builders credential. 5 rubric pillars: Craft, Execution, Judgment, Impact, Trust | Product, strategy | By section |

### Brand & Messaging

| File | Coverage | Content Type | Chunk Strategy |
|------|----------|--------------|----------------|
| `brand/01-sq-brand-voice-messaging-framework.md` | Brand voice: raw, empowering, fun, gritty. Elevator pitch, tagline, personality, CTAs | Brand | By section |
| `brand/00-sq-collective-brand-design-guide.md` | Design system: SVG noise, Swiss grid, typography, 5 visual archetypes | Brand, design | By pattern |

### Operations

| File | Coverage | Content Type | Chunk Strategy |
|------|----------|--------------|----------------|
| `business/phase-2/01-openclaw-demand-funnel.md` | Complete funnel: entry channels → CTA → conversion targets (35%, 50%, 30%, 40%) | Process, strategy | By checkpoint |

## Conversational Use Cases

- **"Who are the target residents?"** → Interviews + tender concept
- **"What's the pricing model?"** → Room allocation + Coliwoo comparables + tender financial model
- **"How do we capture value from partnerships?"** → Partner policy + tiering + strategic report
- **"What's OpenClaw and how do we convert leads?"** → Offer stack + demand funnel
- **"Why is AI Kaki different from a workshop?"** → AI Kaki v1 report
- **"What disqualifies someone from the AI Guild?"** → Guild spec

## Chunking Recommendations

- **Strategic docs:** By major section header (not subsection)
- **Interviews:** Whole file — each is a complete customer story
- **Offer/pricing:** By tier or offer type
- **Tender proposal:** By major section (large file, coarse chunks)
- **Phase docs:** By deliverable or objective
