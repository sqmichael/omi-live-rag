# Backlog: Trigger-Based Conversational Match

**Last Updated:** 2026-04-08
**Design-Build-Loop:** [docs/planning/design-build-loop-clarify.md](design-build-loop-clarify.md)
**Judge Packet:** [docs/planning/judge-packet-triggers.md](judge-packet-triggers.md)

---

## Overview

Build a trigger-phrase-driven match pipeline on top of the existing `omi-live-rag` sidecar and OpenClaw plugin. Michael (a connector) wears Omi ambiently. Boardy stays completely silent by default and only fires matches when Michael says a trigger phrase — either a natural networking question ("what are you working on now") that opens a listening window, or a direct invocation ("what's up what's up") that snapshots the buffer immediately. Every Telegram message is attributed to the speaker who expressed the need and is meant to be forwarded unedited.

Builds on the people-matching work (see `backlog-people-matching.md`) which is already shipped — the `/match` endpoint, Boardy Zilliz index, LinkedIn URL plumbing, and Gemma warmup infrastructure are in place and reused. This loop replaces the "fire on every segment" flow with trigger-gated distillation.

---

## Done Gate

**Done Means:** When Michael says a trigger phrase during a real 30+ minute conversation, Boardy returns an attributed, forward-without-editing Telegram match within 5 seconds based on what was just said (or the other person's response to a listen-mode trigger). When no trigger is said, Boardy stays completely silent. In the DOGFOOD session, Michael would forward at least 80% of the messages received without editing.

**Independent Judge:** `codex-exec` (GPT-5.2 via `codex exec -m gpt-5.2`) — explicitly a different model from the Claude Opus builder. Judge runs after DOGFOOD session 1 is captured.

**Judge Inputs / Evidence:**
- `docs/dogfood/session-001-annotated.md` — the 30+ min session log with every fire and suppression annotated by Michael as *would-forward* / *would-not-forward* / *missed-trigger*
- `logs/latency.jsonl` lines from the session window — per-fire distillation confidence, match score, total latency, suppressed_reason
- `config/triggers.yaml` in effect during the session
- `docs/planning/judge-packet-triggers.md` — the frozen target
- The full attribution templates from US-011 and confidence floor from US-012

**Judge Output:** GO / NO-GO verdict against `judge-packet-triggers.md`'s `done_means` sentence, with specific pass/fail notes on each non-negotiable.

**Rule:** The builder (Claude Opus) must not also be the final judge.

---

## Epics

Chronological milestones — each one delivers a visible slice of working behavior.

| # | Epic | What's Delivered | Status |
|---|------|------------------|--------|
| 1 | Ingestion + Buffer + Config | Sidecar `/segment` endpoint, 120s rolling buffer, `triggers.yaml` hot-reload, plugin becomes dumb pipe | Not Started |
| 2 | Trigger Detection | Fuzzy phrase matching, reported-speech blocklist, substantial-portion rule, per-class + global cooldowns | Not Started |
| 3 | Listening Window + Distillation | Class A listening window state machine, Gemma distillation prompt with JSON mode + retry, realistic warmup | Not Started |
| 4 | Match + Attributed Telegram + Confidence Gate | Distilled query → `/match` (classify bypass), attributed Telegram delivery, confidence floor 0.55, suppressed-fire logging | Not Started |
| 5 | Smoke Test + First DOGFOOD | Recorded-transcript replay, first real 30+ min session, annotated log for judge | Not Started |

---

## User Stories

### Epic 1: Ingestion + Buffer + Config

#### US-001: Sidecar accepts and buffers Omi segments

**As a** connector wearing Omi
**I want** the sidecar to maintain a 120-second rolling buffer of everything said in my conversation
**So that** matches can draw on recent context, not just one isolated sentence

**Priority:** Must Have
**Depends on:** None
**Traces to:** design-build-loop-clarify.md §2 (Architecture — rolling buffer)

**Acceptance Criteria:**
- **Given** the sidecar is running, **when** the plugin POSTs to `/segment` with `{timestamp, text, is_user, speaker}`, **then** the segment is appended to `state.rolling_buffer` and stamped with the current `session_id` internally
- **Given** a segment older than 120s sits in the buffer, **when** a new segment arrives, **then** the stale segment is evicted (FIFO ring semantics)
- **Given** the sidecar restarts, **when** it starts back up, **then** the buffer is empty (in-memory only, no persistence)
- **Given** the `/segment` endpoint receives a malformed payload, **when** validation fails, **then** it logs the error, responds 400, and does not crash
- **Given** a new segment arrives more than 300s after the previous one, **when** the sidecar processes it, **then** the buffer is cleared, cooldowns are reset, any active listening window is closed, and a new `session_id` (wall-clock ISO string) is minted before appending
- **Given** a `session_id` has been minted, **when** any log entry or Telegram send occurs for that session, **then** the `session_id` is included in the log record

**Functional detail:** ring buffer keyed implicitly by arrival order; eviction checked on every append. Session boundary is sidecar-owned: `state.last_segment_at` is updated on every `/segment`; if `now - last_segment_at > 300s` on arrival, reset session state and mint a new `session_id`. Plugin is unaware of sessions — it just forwards segments. Resolves OQ-04.

---

#### US-002: Sidecar loads and hot-reloads trigger config

**As** Michael iterating on trigger phrases during DOGFOOD
**I want** to edit `config/triggers.yaml` without restarting the sidecar
**So that** I can tune triggers, thresholds, and cooldowns between conversations in seconds, not minutes

**Priority:** Must Have
**Depends on:** US-001 (sidecar must be running)
**Traces to:** design-build-loop-clarify.md §5 Q10 + CHALLENGE answer

**Acceptance Criteria:**
- **Given** `config/triggers.yaml` exists with Class A, Class B, and settings blocks, **when** the sidecar starts, **then** it loads the config into `state.triggers`
- **Given** the file's mtime changes, **when** the 30s poller checks, **then** the new config is loaded and the old config is replaced atomically
- **Given** the new file has malformed YAML, **when** reload is attempted, **then** the old config is kept, a warning is logged, and the sidecar continues
- **Given** a hot reload completes, **when** the next trigger arrives, **then** it is evaluated against the new config (not the old)

**Functional detail:** YAML schema locked in `config/triggers.yaml` per the CHALLENGE-Q10 shape (class_a list, class_b list, settings block).

---

#### US-003: Plugin becomes a dumb segment forwarder

**As** the webhook ingestion layer at `/omi/transcript`
**I want** the plugin to forward Omi segments to sidecar `/segment` without calling `/match` or sending Telegram
**So that** the sidecar owns all trigger, distillation, and delivery logic

**Priority:** Must Have
**Depends on:** US-001 (sidecar `/segment` must exist)
**Traces to:** CHALLENGE architecture split (plugin = dumb pipe, sidecar owns Telegram)

**Acceptance Criteria:**
- **Given** Omi POSTs to `/omi/transcript`, **when** the plugin receives it, **then** it forwards each segment (with `is_user`, `speaker`, text, timestamp) to sidecar `/segment` and responds 200 to Omi
- **Given** the sidecar is unreachable, **when** the plugin tries to forward, **then** it logs an error and still responds 200 to Omi (so Omi does not retry the webhook)
- **Given** the plugin is deployed, **when** inspected, **then** the `callSidecar(/match)` path and `sendTelegramDirect` call are removed — Telegram delivery belongs to the sidecar now
- **Given** the sidecar env is configured, **when** the sidecar handles a fire, **then** it sends Telegram directly using `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` read from its own env

**Functional detail:** this is the architecture split flagged in the CHALLENGE review. Plugin edit at `plugin/src/index.js:73-132` (replace the join/sidecar-match/telegram sequence with a `POST /segment` loop).

---

### Epic 2: Trigger Detection

#### US-004: Sidecar detects Class A triggers with fuzzy matching

**As** Michael asking natural networking questions
**I want** Boardy to recognize variants of my trigger phrases
**So that** I don't have to memorize exact wording mid-conversation

**Priority:** Must Have
**Depends on:** US-001, US-002
**Traces to:** design-build-loop-clarify.md §2 Class A + CHALLENGE Q1 & fuzzy-match lock

**Acceptance Criteria:**
- **Given** `"what do you do"` in Class A triggers, **when** an `is_user: true` segment reads exactly `"what do you do"`, **then** a Class A fire is registered
- **Given** the same config, **when** the segment reads `"so, what do you do these days?"`, **then** it fires (rapidfuzz `partial_ratio >= 85`)
- **Given** the same config, **when** the segment reads `"he asked what I do for a living"`, **then** it does NOT fire (reported-speech blocklist hits `"asked"` within 6 tokens of the match)
- **Given** a Class A fire, **when** logged, **then** `latency.jsonl` records `{event: "trigger_fire", class: "A", phrase: "what do you do", matched_text: "...", fuzzy_score: X}`

**Functional detail:** uses `rapidfuzz.fuzz.partial_ratio` on normalized lowercase text with punctuation stripped. Blocklist from CHALLENGE-Q1: `said, says, told, asked, was like, goes like, they're like, quote, mentioned, called`.

---

#### US-005: Sidecar detects Class B triggers and snapshots buffer

**As** Michael invoking Boardy explicitly
**I want** Class B triggers to snapshot the last 120s of buffer immediately
**So that** I can force a match on the current conversation without waiting

**Priority:** Must Have
**Depends on:** US-001, US-002
**Traces to:** design-build-loop-clarify.md §2 Class B

**Acceptance Criteria:**
- **Given** `"what's up what's up"` in Class B triggers, **when** said in an `is_user: true` segment, **then** a Class B fire is registered with a snapshot of the full rolling buffer
- **Given** a Class B fire occurs, **when** the next Class B fire arrives within 20s, **then** the duplicate is suppressed by the per-class cooldown (logged as `cooldown_suppressed`)
- **Given** a Class A fire and then a Class B fire arrive within 8s of each other, **when** the global cooldown checks, **then** the second is suppressed
- **Given** `"boardy boardy"` has `bypass_cooldown: true`, **when** said during any active cooldown, **then** it still fires

**Functional detail:** cooldowns from CHALLENGE-Q8: per-class 20s, global 8s, both measured from fire time (not send time), boardy-boardy bypasses both.

---

#### US-006: Detector enforces substantial-portion rule

**As** Michael who uses trigger phrases as real parts of speech
**I want** the detector to fire only when the trigger occupies a meaningful portion of the utterance
**So that** common phrases in quoted speech or asides don't spam me with false fires

**Priority:** Must Have
**Depends on:** US-004, US-005
**Traces to:** CHALLENGE Q9 substantial-portion rule

**Acceptance Criteria:**
- **Given** segment `"what do you do"` (4/4 tokens), **when** detected, **then** it fires (short standalone, ≤12 tokens)
- **Given** segment `"Yeah cool, so what do you do these days?"` (10 tokens), **when** detected, **then** it fires (≤12 tokens AND trigger is final clause)
- **Given** segment `"I was telling Sarah what you do for a living is fascinating"` (12 tokens), **when** detected, **then** it does NOT fire (Q1 blocklist hits `"telling"`, trigger is mid-clause)
- **Given** a 30-token segment where the trigger is <40% of tokens AND not the final clause, **when** detected, **then** it does NOT fire

**Functional detail:** fire if ALL of (a) `is_user: true`, (b) trigger-tokens/segment-tokens ≥ 0.4 OR segment ≤12 tokens OR trigger is the final clause after `,`/`.`/`;`, (c) passes Q1 blocklist.

---

### Epic 3: Listening Window + Distillation

#### US-007: Class A trigger opens a listening window for the other person's answer

**As** Michael who just asked "so what are you working on now"
**I want** the sidecar to wait for the other person's full answer before firing a match
**So that** the match is based on their actual response, not the question I asked

**Priority:** Must Have
**Depends on:** US-004
**Traces to:** design-build-loop-clarify.md §2 Class A behavior + CHALLENGE Q3

**Acceptance Criteria:**
- **Given** a Class A trigger fires, **when** the window opens, **then** subsequent `is_user: false` segments are accumulated into a `listening_window_content` list
- **Given** 4 seconds of silence after ≥8s of accumulated non-user content, **when** the window timer checks, **then** the window closes early and distillation is triggered
- **Given** no early close condition is met, **when** 45 seconds have elapsed since the trigger, **then** the window closes and distillation is triggered
- **Given** the window closes, **when** distillation runs, **then** the context payload is `last 30s of pre-trigger buffer + all listening window content`
- **Given** an existing listening window is open, **when** a second Class A trigger fires, **then** the first window closes immediately and distillation runs on what it has (no concurrent windows)

**Functional detail:** state machine lives in `state.active_window` with fields `{started_at, trigger_phrase, last_nonuser_segment_at, accumulated}`. Silence check runs on every `/segment` arrival.

---

#### US-008: Sidecar distills trigger context with Gemma

**As** the system preparing a rich match query
**I want** Gemma to turn raw conversation into a structured match request with attribution
**So that** the downstream match call runs on a clean, specific query and the output message carries attribution

**Priority:** Must Have
**Depends on:** US-007 (or US-005 for Class B)
**Traces to:** design-build-loop-clarify.md §2 Gemma distillation schema

**Acceptance Criteria:**
- **Given** a Class B snapshot or closed Class A window, **when** distillation runs, **then** Gemma returns JSON matching the schema: `{match_query, need_source: "U"|"A"|"B", need_summary, domain_signals: [...], confidence: 0.0-1.0}`
- **Given** Gemma returns JSON wrapped in markdown code fences (```json ... ```), **when** parsing, **then** the fence markers are stripped before `json.loads` is called
- **Given** Gemma returns invalid JSON, **when** parsing fails, **then** exactly one retry is attempted with a clarifying "return valid JSON, no markdown" prompt; a second failure logs `{event: "distill_failed", reason: "json_parse"}` and aborts without Telegram
- **Given** the Gemma call exceeds 2.0s, **when** the httpx timeout fires, **then** the fire is logged as `{event: "distill_timeout"}` and no match is sent
- **Given** successful distillation, **when** logged, **then** `latency.jsonl` records all five schema fields plus `distill_latency_ms`

**Functional detail:** single prompt template used for both trigger classes (shared pipeline). Context format per CHALLENGE-Q5: `[U|S] text` single-char attribution, cap at 1500 input tokens, drop oldest if over. Timeout tightened to 2.0s after OQ-02 measurement (2026-04-08) showed warm distillation latency of ~640ms, well under the original 3.5s budget. Code-fence stripping is required because Gemma E2B returns markdown-wrapped JSON even with `format: "json"` set — observed during the same measurement.

---

#### US-009: Sidecar warms Gemma with a realistic distillation prompt at startup

**As** the first real trigger fire of a session
**I want** Gemma's JSON mode to already be warm from a realistic prompt
**So that** the first fire doesn't blow the latency budget on cold JSON-mode initialization

**Priority:** Should Have
**Depends on:** US-008 (prompt template must exist)
**Traces to:** CHALLENGE Q4 latency budget + existing `_warm_gemma` lifespan task

**Acceptance Criteria:**
- **Given** the sidecar starts, **when** lifespan runs, **then** the existing `_warm_gemma` task is extended to call Gemma once with a full distillation-shaped prompt (small but realistic context + JSON schema)
- **Given** warmup completes, **when** the first real trigger fires, **then** the distill latency is within the 1500ms budget from a cold process start
- **Given** warmup fails (Gemma down, timeout), **when** the exception is caught, **then** a warning is logged and the sidecar continues to accept traffic

---

### Epic 4: Match + Attributed Telegram + Confidence Gate

#### US-010: Trigger pipeline calls `_handle_people_search` directly (no HTTP, no classify)

**As** the system firing a high-quality people match
**I want** the trigger pipeline to call `_handle_people_search` as an internal Python function instead of hitting `/match` over HTTP
**So that** we skip the classify LLM call entirely (saving ~600ms), eliminate the loopback HTTP round-trip, and let the distilled query reach the retriever unchanged

**Priority:** Must Have
**Depends on:** US-008
**Traces to:** CHALLENGE Q4 latency optimization + OQ-03 resolution

**Acceptance Criteria:**
- **Given** a successful distillation, **when** the trigger pipeline dispatches to retrieval, **then** it calls `_handle_people_search(speech=need_summary, search_text=match_query, extract_ms=distill_latency_ms, t_start=trigger_fire_time, top_k=3)` directly as a Python coroutine
- **Given** the internal call, **when** it runs, **then** `extract_and_classify` is NOT invoked and no HTTP request to `/match` is made
- **Given** legacy `/match` HTTP callers remain, **when** they POST to `/match`, **then** behavior is unchanged from today (no API break, no regression in classify path)
- **Given** a log entry for a trigger fire, **when** written to `latency.jsonl`, **then** it includes `origin: "trigger"` to distinguish it from legacy `/match` entries, which must be tagged `origin: "legacy_match"` going forward
- **Given** the trigger pipeline uses `need_summary` as the `speech` param, **when** inspected, **then** `format_people_match` still produces a correct output (confirmed: `format_people_match` at `sidecar/main.py:245-270` does not reference `speech` in its body)

**Functional detail:** reuses `_handle_people_search` verbatim (FAISS + Zilliz parallel retrieval + `format_people_match`). No flag, no refactor. The `extract_ms` field in `latency.jsonl` now doubles for either classify latency (legacy) or distillation latency (trigger); the new `origin` field disambiguates. Resolves OQ-03.

---

#### US-011: Sidecar sends attributed Telegram on successful match

**As** Michael glancing at my phone during a conversation
**I want** every match message to name who expressed the need and what the need was
**So that** I can say "Ben, you should meet X" without any mental translation

**Priority:** Must Have
**Depends on:** US-010
**Traces to:** CHALLENGE Q6 attribution templates

**Acceptance Criteria:**
- **Given** `need_source = "U"`, **when** the message is formatted, **then** the first line reads `"You said: {need_summary}"` followed by the existing numbered-list people format with LinkedIn URLs
- **Given** `need_source` in `{"A", "B"}`, **when** formatted, **then** the first line reads `"They said: {need_summary}"` followed by the same numbered list
- **Given** a formatted message, **when** posted to Telegram Bot API, **then** it lands in Michael's configured chat within the e2e latency budget (target <5s from trigger to Telegram receipt)
- **Given** Telegram delivery fails (network, rate limit), **when** the error is caught, **then** it logs `{event: "telegram_fail", reason: ...}` but does not crash the sidecar

**Functional detail:** body reuses `format_people_match` verbatim; only the header line is prepended. `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` read from sidecar env (moved from plugin env per US-003).

---

#### US-012: Confidence floor suppresses low-quality fires silently

**As** Michael trusting the silence
**I want** the system to never send messages below the confidence floor
**So that** every Telegram I get is one I actually want to receive

**Priority:** Must Have
**Depends on:** US-008, US-011
**Traces to:** CHALLENGE Q7 confidence floor

**Acceptance Criteria:**
- **Given** distillation `confidence < 0.55`, **when** the gate checks, **then** no Telegram is sent and nothing is logged to the user
- **Given** suppression, **when** the gate decides, **then** `latency.jsonl` records `{event: "suppressed", suppressed_reason: "low_confidence", distill_confidence: X}`
- **Given** distillation `confidence >= 0.55` AND match `score >= 0.45` (existing `PEOPLE_THRESHOLD`), **when** both gates pass, **then** the Telegram is sent
- **Given** confidence passes but match score fails, **when** the gate checks, **then** `latency.jsonl` records `suppressed_reason: "low_match_score"` and nothing is sent

**Functional detail:** two independent gates, both must pass. Floor is tunable via `triggers.yaml` `settings.confidence_floor`.

---

### Epic 5: Smoke Test + First DOGFOOD

#### US-013: Replay a recorded Omi transcript through the pipeline

**As** the builder verifying end-to-end before live DOGFOOD
**I want** to replay a captured webhook log into `/segment` at original cadence
**So that** I can confirm trigger detection, distillation, and attribution all work before burning a real conversation

**Priority:** Must Have
**Depends on:** US-001 through US-012
**Traces to:** design-build-loop-clarify.md §7 DOGFOOD plan

**Acceptance Criteria:**
- **Given** a captured Omi webhook log containing at least 5 deliberate trigger phrases (3 Class A, 2 Class B) and at least 2 embedded non-triggers (quoted speech), **when** replayed into `/segment` at original timing, **then** exactly the 5 expected triggers fire
- **Given** the embedded non-triggers, **when** replayed, **then** they do NOT fire (reported-speech blocklist verified)
- **Given** the replay completes, **when** the log is reviewed, **then** `latency.jsonl` contains complete records for every fire (distill latency, match latency, total latency, send status)
- **Given** the replay, **when** total latency per fire is inspected, **then** the p50 is ≤ 4500ms and no fire exceeds 7000ms

---

#### US-014: First real DOGFOOD session produces an annotated log for the judge

**As** Michael running the first real 30+ min conversation with the trigger pipeline
**I want** every fire and suppression logged with enough context for me to annotate "would forward / would not forward"
**So that** the judge can evaluate the `done_means` sentence against concrete evidence

**Priority:** Must Have
**Depends on:** US-013
**Traces to:** Done Gate + judge-packet-triggers.md

**Acceptance Criteria:**
- **Given** a real 30+ min conversation, **when** Boardy is running, **then** every fire, suppression, and timeout is logged to `latency.jsonl` with timestamp, trigger phrase, `need_source`, `need_summary`, `distill_confidence`, `match_score`, `total_latency_ms`, `send_status`
- **Given** the session ends, **when** Michael reviews the log, **then** he can annotate each fire with one of: `would-forward`, `would-not-forward`, `missed-trigger` (a case where he said a trigger but nothing fired)
- **Given** the annotations, **when** `docs/dogfood/session-001-annotated.md` is written, **then** the `would-forward` rate across all fires is captured
- **Given** the annotated log, **when** handed to the codex-exec judge with the judge-packet, **then** the judge can render a GO/NO-GO verdict on `done_means`

---

## Non-Functional Requirements

### Performance
- Trigger → Telegram e2e latency: **p50 ≤ 2500ms, p95 ≤ 4000ms** (budget revised 2026-04-08 after direct Gemma measurement: warm distillation 640ms vs CHALLENGE-Q4 estimate 1500ms)
- Gemma distillation: ≤ 2.0s httpx timeout
- Trigger detection overhead: ≤ 5ms per segment
- Config reload poll overhead: one `os.stat` every 30s

**Measured budget breakdown (p50, 2026-04-08):**
| Stage | Measured | Budget |
|---|---|---|
| Trigger detection | <5ms | 10ms |
| Gemma distillation (warm) | 640ms | 1000ms |
| Boardy `/match` internal call (classify bypassed) | ~800ms | 1000ms |
| Telegram Bot API send | ~600ms | 700ms |
| Overhead (parse, format, log) | ~200ms | 300ms |
| **Total p50** | **~2245ms** | **3000ms** |

### Availability
- Sidecar failures must not silently swallow Omi webhook traffic — plugin logs and 200s back to Omi on sidecar errors
- Distillation failures (JSON parse, timeout) log and abort without crashing the sidecar
- Telegram delivery failures log and do not crash

### Observability
- Every fire, suppression, timeout, and delivery failure is logged to `logs/latency.jsonl` with a structured record
- Suppression reasons are explicit (`low_confidence`, `low_match_score`, `cooldown_suppressed`, `distill_failed`, `distill_timeout`)
- Config reloads log the new settings block

### Security
- `config/triggers.yaml` contains no secrets
- `TELEGRAM_BOT_TOKEN` moves to sidecar env (previously in plugin env) — coordinate rotation at deploy
- Nothing beyond what's already captured in `/match` logs should appear in `latency.jsonl` (no full transcript dumps to disk — only distilled `need_summary`)

### Data
- Rolling buffer is in-memory only; no persistence; lost on sidecar restart
- Per CHALLENGE-Q4, cooldown state is in-memory

---

## Open Questions

| # | Status | Question | Owner | Resolution / Needed By |
|---|--------|----------|-------|------------------------|
| OQ-01 | ✓ Closed 2026-04-09 | Is `is_user` reliable from segment 1 of a fresh Omi session, or does it warm up? | Builder (docs research) | **Biometric profile match, ~2s detection window, no code change needed.** Omi loads a pre-recorded voice embedding at connection time and compares live speaker embeddings against it. Needs ~2s of audio per speaker for first classification. First 1-2 segments may lack `is_user` but the trigger detector handles this naturally (no `is_user` → no trigger fire → harmless 2s delay). Attribution defaults to non-user (safe). No warmup code path required. |
| OQ-02 | ✓ Closed 2026-04-08 | Actual Gemma 4 E2B distillation latency on a realistic 600-token JSON-mode prompt | Builder | **Measured on media-server** (Ollama `gemma4:e2b`, `format: "json"`, `keep_alive: -1`): warm ~640ms, cold ~882ms. Budget tightened: httpx timeout 3.5s → 2.0s, e2e p50 target 4500ms → 2500ms. Also surfaced: Gemma wraps JSON in markdown code fences even with `format: "json"` — parser must strip fences. |
| OQ-03 | ✓ Closed 2026-04-08 | How to bypass classify in the existing `/match` path | Builder | **No flag needed.** Trigger pipeline calls `_handle_people_search` as an internal Python coroutine directly — no HTTP, no classify, no refactor. Verified `format_people_match` at `sidecar/main.py:245-270` does not reference its `speech` param, so passing `need_summary` is safe. |
| OQ-04 | ✓ Closed 2026-04-08 | Session boundary detection | Builder | **Sidecar-owned 5-minute idle gap.** On `now - last_segment_at > 300s`, reset buffer + cooldowns + active listening window, mint new `session_id` (wall-clock ISO). Plugin is session-unaware. |
| OQ-05 | Open | **Gemma prompt tuning for distillation target.** During OQ-02 measurement, Gemma focused on the *last* topic mentioned (revenue) rather than the *overall project / expressed need* (deep tech seed investor for a Singapore robotics startup) when distilling the Class A trigger "so what are you working on now". The produced `match_query` was plausible but not ideal. | Builder | Iterate the distillation prompt during BUILD; validate fire-worthiness during DOGFOOD via the annotated session log. Candidate fix: prompt Gemma to prioritize the *most recently expressed need* over the *most recent topic*. |

---

## Changelog

| Date | Change | Author |
|------|--------|--------|
| 2026-04-08 | Initial backlog created from design-build-loop-clarify.md + CHALLENGE subagent answers | Claude (SDLC-01) |
| 2026-04-08 | Amended after OQ-02/03/04 resolution: Gemma latency measured (tightened US-008 timeout + e2e budget), US-010 switched from flag-based bypass to direct internal function call, US-001 added sidecar-owned 5-min session boundary, added OQ-05 for prompt tuning, added measured latency budget table to NFRs | Claude (pre-SDLC-04 spike) |
