# Build Plan: Trigger-Based Conversational Match

**Last Updated:** 2026-04-08
**Status:** Queued — awaiting Session 1 kickoff
**Backlog:** [backlog-triggers.md](backlog-triggers.md)
**Judge Packet:** [judge-packet-triggers.md](judge-packet-triggers.md)
**Design-Build-Loop:** [design-build-loop-clarify.md](design-build-loop-clarify.md)

---

## Context for a fresh session

If you are Claude Code and this is your first message in a resumed session, read in this order:
1. This file (`build-plan.md`) — the execution model and current session pointer
2. `judge-packet-triggers.md` — the frozen target
3. `backlog-triggers.md` — the user stories + acceptance criteria you're building against
4. `design-build-loop-clarify.md` — the why, for context
5. `sidecar/main.py` and `plugin/src/index.js` — the existing code you're extending

Then find the first session in the queue below whose status is NOT `done` and resume from its `next action`.

---

## Execution Model

**Multi-session, 5 build sessions, 2 checkpoint gates between each.** Each build session implements one epic from `backlog-triggers.md`. After each build session, before starting the next:

1. **Checkpoint A — Codex Code Review.** Run `codex exec -m gpt-5.2` against the diff for the session. Feed it: the diff, the epic's acceptance criteria from the backlog, the relevant non-negotiables from the judge packet. Output: `docs/reviews/epic-{N}-codex-review.md` with pass/fail notes per file, suggested fixes, and a severity rating (blocker / non-blocker). Fix all **blocker** items before proceeding. Non-blockers can be deferred to a polish pass.

2. **Checkpoint B — Implementation-Drift Check.** Use the `implementation-drift` skill. Compare the implementation against the epic's user stories, the acceptance criteria, and the matching non-negotiables from `judge-packet-triggers.md`. The drift checker runs as a subagent (independent model) and asks: *did the build drift from the frozen intent?* Output: `docs/reviews/epic-{N}-drift-check.md`. If the drift check flags any non-negotiable as *drifted*, STOP and re-align before the next epic.

**Gate order is strict:** Build → Codex Review → Drift Check → (fix blockers) → next Build. Do not start a new epic with unresolved blockers from the prior epic.

**Final gate:** after Epic 5 (DOGFOOD) completes its checkpoints, the independent judge (codex-exec -m gpt-5.2) runs against the full judge packet using the DOGFOOD annotated log, latency.jsonl, triggers.yaml, and the assembled evidence. Output: `docs/dogfood/session-001-judge-verdict.md` with GO/NO-GO.

---

## Commit / branch hygiene

- One feature branch for the whole build: `feature/trigger-pipeline`
- One commit per user story (not per epic), to keep the diff reviewable
- Commit messages: `feat(trigger-pipeline): {US-XXX title}` with body referencing the acceptance criteria
- Do NOT push until after Epic 5 final judge GO verdict
- Do NOT merge to main until the judge verdict is GO

---

## Session Queue

Legend: `pending` | `in_progress` | `review-pending` | `drift-pending` | `blocked` | `done`

---

### Session 1 — Epic 1: Ingestion + Buffer + Config

**Status:** pending
**Stories:** US-001, US-002, US-003
**Estimated size:** small-medium

**Scope:**
- Add sidecar `/segment` POST endpoint accepting `{timestamp, text, is_user, speaker}`
- Add `RollingBuffer` + `session_id` + session reset (300s idle) to `State` class
- Add `config/triggers.yaml` loader with 30s mtime polling hot-reload
- Rewrite `plugin/src/index.js:50-117` to forward segments to `/segment` instead of calling `/match` or sending Telegram
- Add `pyyaml` to sidecar dependencies
- Move Telegram env (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`) from plugin env to sidecar env (coordinate with deployment)

**Files touched (expected):**
- `sidecar/main.py` (new endpoint, State fields, config loader)
- `plugin/src/index.js` (rewrite webhook handler)
- `config/triggers.yaml` (new file — v0 trigger list)
- `sidecar/requirements.txt` (add pyyaml, rapidfuzz)

**Done When (acceptance summary):**
- Plugin forwards a sample Omi payload to `/segment` and receives 200
- `/segment` returns 200 for valid payloads, 400 for malformed
- Rolling buffer fills, evicts entries >120s, resets on 300s idle with new `session_id`
- `triggers.yaml` loads at startup; edit + save triggers a reload within 30s; malformed YAML keeps old config
- `/match` HTTP endpoint still works as before (no regression)
- Smoke test: POST 5 fake segments, verify buffer content via a debug endpoint or log

**Judge packet ties:** non-negotiables 7 (plugin is dumb pipe), 8 (hot-reloadable config), 9 (observable — log every reload)

**Next action after Epic 1 build completes:** kick off Checkpoint 1A (codex review).

---

### Checkpoint 1A — Codex Review of Epic 1

**Status:** pending (blocked by Epic 1 build)

**Command template:**
```bash
cd ~/omi-live-rag
git diff main...feature/trigger-pipeline -- sidecar/main.py plugin/src/index.js config/triggers.yaml sidecar/requirements.txt \
  | codex exec -m gpt-5.2 "Review this diff for Epic 1 of the trigger-pipeline build.
Context: docs/planning/backlog-triggers.md US-001, US-002, US-003.
Non-negotiables to verify: 7 (plugin dumb pipe), 8 (hot-reloadable config), 9 (observable).
Rate each finding as blocker/non-blocker. Output structured markdown with pass/fail per file."
```

**Output:** `docs/reviews/epic-1-codex-review.md`

**Next action:** if any blockers, fix them in a follow-up commit on the same branch, then re-run Checkpoint 1A. Otherwise proceed to Checkpoint 1B.

---

### Checkpoint 1B — Implementation-Drift Check for Epic 1

**Status:** pending (blocked by Checkpoint 1A)

**Method:** invoke the `implementation-drift` skill. Prompt the drift subagent with:
- `backlog-triggers.md` US-001/US-002/US-003 acceptance criteria
- `judge-packet-triggers.md` non-negotiables 7, 8, 9
- The Epic 1 diff
- The question: *did the implementation drift from the frozen target? List every drift with severity.*

**Output:** `docs/reviews/epic-1-drift-check.md`

**Gate:** if any non-negotiable is flagged `drifted`, STOP, fix the drift, re-run Checkpoint 1B. Otherwise proceed to Session 2.

---

### Session 2 — Epic 2: Trigger Detection

**Status:** pending (blocked by Checkpoint 1B)
**Stories:** US-004, US-005, US-006
**Estimated size:** medium

**Scope:**
- Trigger detector module (pure function over `(segment, triggers, last_fire_state)`)
- Fuzzy matching via `rapidfuzz.fuzz.partial_ratio` with per-phrase threshold default 85
- Reported-speech blocklist (6-token lookbehind, Q1 word list)
- Substantial-portion rule (≥40% tokens OR ≤12 tokens OR final-clause)
- Per-class 20s + global 8s cooldowns, `boardy boardy` bypass
- Fire logging to `latency.jsonl` with `origin: "trigger_detect"` (no match yet — just fire events)

**Files touched (expected):**
- `sidecar/main.py` (integrate detector into `/segment` flow)
- `sidecar/trigger_detector.py` (new module)
- `config/triggers.yaml` (expand v0 list with Class A + Class B seed phrases from `design-build-loop-clarify.md` §2)

**Done When:**
- Replay of a canned webhook log with 5 deliberate triggers + 2 quoted-speech non-triggers: 5/5 fire, 0/2 false-fire
- Cooldowns enforced: second identical Class B within 20s is suppressed
- `boardy boardy` bypasses cooldowns as configured
- `latency.jsonl` contains fire/suppression records with class, phrase, fuzzy score, reason

**Judge packet ties:** non-negotiables 1 (silence default), 2 (fuzzy matching), 5 (reported speech filtered), 6 (substantial-portion)

**Next action after Epic 2 build completes:** kick off Checkpoint 2A.

---

### Checkpoint 2A — Codex Review of Epic 2

**Status:** pending (blocked by Session 2 build)
**Output:** `docs/reviews/epic-2-codex-review.md`
**Non-negotiables to verify:** 1, 2, 5, 6

---

### Checkpoint 2B — Implementation-Drift Check for Epic 2

**Status:** pending (blocked by Checkpoint 2A)
**Output:** `docs/reviews/epic-2-drift-check.md`
**Non-negotiables to verify:** 1, 2, 5, 6

---

### Session 3 — Epic 3: Listening Window + Distillation

**Status:** pending (blocked by Checkpoint 2B)
**Stories:** US-007, US-008, US-009
**Estimated size:** medium-large

**Scope:**
- Class A listening window state machine (45s cap / 4s silence after 8s accumulated content / one active window at a time)
- Gemma distillation prompt template (context formatted as `[U|S] text`, 1500 token cap)
- JSON-mode call with `format: "json"`, `keep_alive: -1`, 2.0s httpx timeout
- Code-fence stripping before `json.loads` (Gemma wraps even with `format: "json"`)
- One retry on parse failure with clarifying "no markdown" re-prompt
- Extend `_warm_gemma` in lifespan to call with a realistic distillation-shaped prompt
- Schema validation for `{match_query, need_source, need_summary, domain_signals, confidence}`
- Prompt tuning hook: track OQ-05 (last-topic vs expressed-need framing)

**Files touched (expected):**
- `sidecar/main.py` (listening window state, lifespan warmup extension)
- `sidecar/distillation.py` (new module — prompt, parse, retry)
- `sidecar/prompts/distillation_v1.txt` (new — prompt template, versioned)

**Done When:**
- Class A trigger opens window, accumulates `is_user:false` segments, closes on 4s silence after 8s of content OR at 45s hard cap
- Distillation returns valid JSON on success; retries once on parse fail; times out cleanly at 2s
- Fenced JSON is stripped correctly (`` ```json `` prefix, `` ``` `` suffix, whitespace-tolerant)
- Warmup runs at lifespan start with a realistic prompt (not just ping)
- Logs include `distill_latency_ms` and full schema fields

**Judge packet ties:** non-negotiables 1 (silence default for no-window), 11 (latency budget — distillation stage)

**Next action:** Checkpoint 3A.

---

### Checkpoint 3A — Codex Review of Epic 3

**Status:** pending
**Output:** `docs/reviews/epic-3-codex-review.md`
**Non-negotiables to verify:** 1, 11 + OQ-05 progress

---

### Checkpoint 3B — Implementation-Drift Check for Epic 3

**Status:** pending
**Output:** `docs/reviews/epic-3-drift-check.md`
**Non-negotiables to verify:** 1, 11

---

### Session 4 — Epic 4: Match + Attributed Telegram + Confidence Gate

**Status:** pending (blocked by Checkpoint 3B)
**Stories:** US-010, US-011, US-012
**Estimated size:** medium

**Scope:**
- Internal call to `_handle_people_search(speech=need_summary, search_text=match_query, extract_ms=distill_ms, t_start, top_k=3)` (OQ-03 resolution — NO HTTP, NO classify, NO flag)
- Telegram client in sidecar (move from plugin): bot token + chat id from sidecar env, direct Telegram Bot API call
- Attribution templates: `"You said: {need_summary}"` for `need_source = "U"`; `"They said: {need_summary}"` for `"A"/"B"`
- Body reuses `format_people_match` verbatim (US-011 AC #5)
- Confidence floor 0.55 on distillation confidence (silent suppression)
- Existing match score floor `PEOPLE_THRESHOLD = 0.45` also applies (both gates must pass)
- Add `origin: "trigger" | "legacy_match"` to every `latency.jsonl` record
- Suppression records: `{event: "suppressed", suppressed_reason: "low_confidence" | "low_match_score"}`
- Remove Telegram code from `plugin/src/index.js` entirely

**Files touched (expected):**
- `sidecar/main.py` (pipeline orchestration, Telegram sender, log schema update)
- `sidecar/telegram_client.py` (new — sidecar-owned Telegram sender)
- `plugin/src/index.js` (remove `sendTelegramDirect`, remove `TELEGRAM_*` env vars)

**Done When:**
- End-to-end smoke test: fire a Class B trigger, verify attributed Telegram delivered within e2e budget
- Below-floor distillation confidence: zero Telegram sent, `latency.jsonl` has `suppressed_reason: "low_confidence"`
- Below-floor match score: zero Telegram sent, `latency.jsonl` has `suppressed_reason: "low_match_score"`
- `need_source = U` uses "You said:" prefix; `A`/`B` uses "They said:"
- Legacy `/match` HTTP path still works unchanged
- All trigger-pipeline records tagged `origin: "trigger"`

**Judge packet ties:** non-negotiables 3 (attribution), 4 (confidence gate), 7 (plugin dumb pipe — finalize), 9 (observable — origin field), 11 (latency budget — end-to-end)

**Next action:** Checkpoint 4A.

---

### Checkpoint 4A — Codex Review of Epic 4

**Status:** pending
**Output:** `docs/reviews/epic-4-codex-review.md`
**Non-negotiables to verify:** 3, 4, 7, 9, 11

---

### Checkpoint 4B — Implementation-Drift Check for Epic 4

**Status:** pending
**Output:** `docs/reviews/epic-4-drift-check.md`
**Non-negotiables to verify:** 3, 4, 7, 9, 11

---

### Session 5 — Epic 5: Smoke Test + First DOGFOOD

**Status:** pending (blocked by Checkpoint 4B)
**Stories:** US-013, US-014
**Estimated size:** small-medium

**Scope:**
- Build a transcript replay harness (script) that POSTs recorded Omi webhook segments into `/segment` at original timing
- Capture a real 30-minute conversation via Omi (this is a human task — Michael wears Omi)
- Post-session: annotate each fire and suppression in `docs/dogfood/session-001-annotated.md` as `would-forward` | `would-not-forward` | `missed-trigger`
- Compute would-forward rate; verify ≥80% for done
- Verify p50 latency ≤ 2500ms from `latency.jsonl`
- Capture the `triggers.yaml` in effect to the session folder

**Files touched (expected):**
- `scripts/replay_transcript.py` (new — replay harness)
- `docs/dogfood/session-001-annotated.md` (new — the session log)
- `docs/dogfood/session-001-triggers.yaml` (snapshot of config in effect)

**Done When:**
- Replay harness runs against a captured webhook log and verifies 5/5 expected triggers fire, 0/2 quoted-speech non-triggers fire, latencies captured
- Real 30+ min session completed and annotated
- Would-forward rate ≥ 80%
- p50 latency ≤ 2500ms
- All evidence assembled for final judge run

**Judge packet ties:** non-negotiables 1, 3, 4, 9, 11 (all observable ones); required evidence items 1-6

**Next action:** Checkpoint 5A.

---

### Checkpoint 5A — Codex Review of Epic 5

**Status:** pending
**Output:** `docs/reviews/epic-5-codex-review.md`
**Non-negotiables to verify:** required evidence completeness, 9, 11

---

### Checkpoint 5B — Implementation-Drift Check for Epic 5

**Status:** pending
**Output:** `docs/reviews/epic-5-drift-check.md`
**Non-negotiables to verify:** ALL 11 (this is the last drift check before the final judge)

---

### Final Gate — Independent Judge

**Status:** pending (blocked by Checkpoint 5B)

**Command template:**
```bash
codex exec -m gpt-5.2 "Read:
- docs/planning/judge-packet-triggers.md (the frozen target)
- docs/dogfood/session-001-annotated.md (the DOGFOOD session log)
- logs/latency.jsonl (filter to session window)
- docs/dogfood/session-001-triggers.yaml (config in effect)
- docs/reviews/epic-{1..5}-codex-review.md and epic-{1..5}-drift-check.md

Verify every non-negotiable in the judge packet is satisfied by the evidence.
Output a structured verdict: GO or NO-GO with per-non-negotiable pass/fail notes
and specific quoted evidence. Include the computed would-forward rate and
whether it meets the 80% floor from Done Means."
```

**Output:** `docs/dogfood/session-001-judge-verdict.md`

**Fallback judge:** if codex-exec is unavailable, fall back to `gemini-query "..." "gemini-2.5-pro"`. Never fall back to another Claude instance (judge packet rule).

**Post-verdict:**
- GO → merge `feature/trigger-pipeline` to main, update judge packet change log with the verdict reference
- NO-GO → address the specific failures, document amendments in judge packet change log, re-run the relevant epic + checkpoints + final gate

---

## Rollback Plan

If an epic build goes badly wrong (not just blocker findings — genuinely broken direction):
1. Create a rollback commit on `feature/trigger-pipeline` (do NOT force-reset the branch)
2. Capture what went wrong in `docs/reviews/epic-{N}-postmortem.md`
3. Re-run Session {N} with the postmortem as context
4. Do NOT skip checkpoints on the retry

If the broader design is wrong (not just one epic):
1. Stop the build
2. Re-open ITCH in `design-build-loop-clarify.md`
3. Amend `judge-packet-triggers.md` with a change log entry
4. Restart SDLC-01 validation before resuming SDLC-04

---

## Open Risks

- **OQ-01 `is_user` reliability** — still open, revisit during Session 5 DOGFOOD
- **OQ-05 Gemma prompt tuning** — last-topic vs expressed-need framing surfaced during OQ-02 spike. Track during Session 3 distillation prompt development and Session 5 DOGFOOD review
- **Telegram env split** — moving `TELEGRAM_BOT_TOKEN` from plugin to sidecar is a deployment-time change; must coordinate to avoid a window with neither side holding the token
- **Codex / drift-check availability** — if codex-exec is rate-limited between sessions, fall back to gemini-2.5-pro for reviews but NOT for the final judge (or document a signed amendment in judge packet before doing so)

---

## Changelog

| Date | Change | Author |
|------|--------|--------|
| 2026-04-08 | Plan queued for execution; 5 build sessions + 10 checkpoints + final gate; dependencies wired in task list | Claude (pre-SDLC-04) |
