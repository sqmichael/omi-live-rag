# Judge Packet: Trigger-Based Conversational Match

**Last Updated:** 2026-04-08
**Status:** Frozen
**Backlog:** [docs/planning/backlog-triggers.md](backlog-triggers.md)
**Design-Build-Loop:** [docs/planning/design-build-loop-clarify.md](design-build-loop-clarify.md)

---

## Done Means

When Michael says a trigger phrase during a real 30+ minute conversation, Boardy returns an attributed, forward-without-editing Telegram match within 5 seconds — based on what was just said (Class B) or on the other person's response to a listen-mode question (Class A). When Michael does not say a trigger, Boardy stays completely silent. Over the DOGFOOD session, Michael would forward at least **80%** of the messages received without any editing.

---

## Original Intent

- **The itch (2026-04-08):** Michael wearing Omi in real conversations was seeing a constant stream of mediocre auto-fired matches, producing more mental overhead than value. Success criterion locked as **E'. Trigger-bound success** in `design-build-loop-clarify.md`.
- **The reframe:** Michael is a **connector**, not a seeker. The match signal is almost always the *other* person's expressed need. He occasionally self-queries too ("I need a speaker on X"). Speaker filtering is *not* a gate — `is_user` is used only for attribution in the outgoing message.
- **The pivot:** the match unit is a **conversation**, not a sentence. Trigger phrases (natural networking questions + explicit invocations) decide *when* to match. Gemma distillation decides *what* to match on. Confidence decides whether to send at all.
- **The personality:** silence by default, signal on command. Every Telegram should be deliberately invited.

---

## Non-Negotiables

1. **Silence by default.** When no trigger phrase is said, the sidecar must not send any Telegram message. Zero spontaneous fires from raw segment flow.
2. **Fuzzy phrase matching.** Triggers must tolerate natural variations in how Michael says them ("so what are you working on" ≈ "tell me what you're working on"). Exact string match is explicitly rejected.
3. **Attribution on every fire.** Every Telegram message must name who expressed the need (`You said:` or `They said:`). No unattributed match dumps.
4. **Confidence gate is real.** Below the locked floor (0.55 for distillation confidence, 0.45 for match score), the sidecar must stay silent — no "I couldn't find anything" acknowledgments.
5. **Reported speech is filtered.** The detector must reject trigger phrases that appear inside quoted/reported speech ("he asked what I do for a living" must not fire).
6. **Substantial-portion rule enforced.** A trigger must be a meaningful portion of the utterance, not a buried fragment.
7. **Plugin is a dumb pipe.** The plugin no longer calls `/match` or sends Telegram — the sidecar owns the full trigger-to-delivery pipeline. Telegram bot token moves to sidecar env.
8. **Hot-reloadable trigger config.** Michael must be able to edit `config/triggers.yaml` and see the new config take effect within 30 seconds without a sidecar restart.
9. **Observable.** Every fire, suppression, timeout, and delivery failure must produce a structured `latency.jsonl` record sufficient for post-hoc annotation. Trigger-pipeline entries must be tagged `origin: "trigger"` to distinguish them from legacy `/match` entries (`origin: "legacy_match"`).
10. **Independent judge runs before any ship claim.** The Claude Opus builder is explicitly not the judge.
11. **Latency budget (explicit).** Trigger → Telegram e2e latency: **p50 ≤ 2500ms, p95 ≤ 4000ms**, measured via `latency.jsonl` over the DOGFOOD session window. Budget was tightened from the implicit "within 5 seconds" sentence in Done Means after direct Gemma distillation measurement on 2026-04-08 showed warm latency of ~640ms.

---

## Allowed Flex

- **Trigger phrase list v0 contents.** The initial Class A and Class B phrases in `triggers.yaml` are a starting set; they can be tuned in DOGFOOD and during REFLECT.
- **Fuzzy threshold value.** `rapidfuzz.partial_ratio >= 85` is the starting threshold; can be tuned per phrase via `fuzzy_threshold` in `triggers.yaml`.
- **Listening window timings.** The 45s cap / 4s silence / 8s min triple is a v0 set; tunable in DOGFOOD via `triggers.yaml` settings block.
- **Confidence floor value.** 0.55 is a v0 guess; tunable after the first DOGFOOD session by reviewing suppressed fires.
- **Cooldown values.** 20s per-class / 8s global are starting points; adjust based on real usage patterns.
- **Gemma prompt wording.** The distillation prompt can be iterated freely so long as the returned JSON schema matches the contract in US-008.
- **Context window format.** Single-char `[U|S]` attribution vs full speaker labels — builder's call so long as total input stays under 1500 tokens.
- **How the session log gets annotated** (inline markdown, separate CSV, Telegram-replies-as-annotations) — builder picks a method, judge cares only that the `would-forward` rate is clearly countable.

---

## Scope Exclusions

Explicitly **not** part of this loop's done definition:

- **Person identification.** Knowing *who* the other speaker is (by name, Boardy person_id) is out of scope. `need_source: "A"` or `"B"` is sufficient.
- **Cross-session memory.** Writing IRL conversation transcripts back into Boardy `person.layer1_profile` is a separate loop.
- **Multi-speaker (3+) attribution.** Only 1:1 conversations are in scope for this loop.
- **Interactive clarifying questions.** The design explicitly chose silence-on-low-confidence over "can you say more about what you need?".
- **Custom diarization.** Omi's built-in `is_user` flag is the source of truth. No Whisper+pyannote.
- **Telegram UI/buttons for post-hoc tagging or feedback.** Iteration happens via `triggers.yaml` edits and session log annotation, not Telegram interactions.
- **Persistent rolling buffer.** In-memory only; sidecar restart wipes it.
- **Warmup tuning for `is_user` reliability in first seconds of a session.** Tracked in OQ-01, to be investigated during BUILD but not a blocker for done.

---

## Source Priority

When the builder must decide a detail not covered above, resolve conflicts in this order:

1. **This judge packet** — the frozen target.
2. **`docs/planning/design-build-loop-clarify.md`** — the ITCH/architecture doc. In particular §1 (success criterion E') and §2 (trigger classes + pipeline).
3. **`docs/planning/backlog-triggers.md`** — user stories and acceptance criteria.
4. **The CHALLENGE subagent answer summary** (embedded in `design-build-loop-clarify.md` comment thread / backlog rationale) — concrete values for timeouts, thresholds, cooldowns.
5. **The existing `sidecar/main.py` conventions** — when picking patterns for new code (lifespan setup, `_llm_call`, `State` class, `latency.jsonl` logging).
6. **Builder judgment** on purely internal implementation details (variable names, function decomposition, exact log field ordering).

If the ITCH doc and the backlog disagree, the ITCH doc wins. If this judge packet and any other doc disagree, this packet wins — and an amendment must be recorded in the change log below.

---

## Required Evidence

The judge must inspect:

1. **`docs/dogfood/session-001-annotated.md`** — the 30+ min DOGFOOD session log, with every fire, suppression, and missed-trigger annotated by Michael as one of `would-forward` / `would-not-forward` / `missed-trigger`. The `would-forward` rate across fires must be computable from this file.
2. **`logs/latency.jsonl`** — the structured log lines from the session window. Must contain records for every fire with: `timestamp, event, trigger_phrase, trigger_class, need_source, need_summary, distill_confidence, match_score, distill_latency_ms, match_latency_ms, total_latency_ms, send_status`. Suppression records must include `suppressed_reason`.
3. **`config/triggers.yaml`** — the config in effect during the session, including the trigger phrase list, fuzzy thresholds, confidence floor, listening window timings, and cooldowns.
4. **Smoke test evidence from US-013** — the recorded-transcript replay run showing 5/5 expected triggers fired and 0/2 quoted-speech non-triggers fired, with p50 latency ≤ 4500ms.
5. **Architecture verification:** `plugin/src/index.js` diff showing the plugin now forwards to `/segment` and no longer calls `/match` or Telegram directly. `sidecar/main.py` diff showing the `/segment` endpoint, rolling buffer, trigger detector, distillation pipeline, and Telegram send path.
6. **This judge packet** — the frozen target the verdict is measured against.

---

## Assigned Independent Judge

- **Judge:** `codex-exec` invoked as `codex exec -m gpt-5.2`. This is explicitly GPT-5.2 via OpenAI Codex, a different model family from the Claude Opus builder.
- **Why this judge:** SDLC-01 requires an independent model. The user's global CLAUDE.md (`~/.claude/orchestrator/MODELS.md` + business-routing) designates `codex-exec` as the code-review delegate. It's available and distinct.
- **Builder-must-not-judge rule:** Confirmed. The Claude Opus instance that writes the code must not render the GO/NO-GO verdict on `done_means`. A Claude Opus instance may *run* the codex-exec call, but the verdict comes from GPT-5.2.
- **Judge invocation contract:**
  ```
  codex-exec "Read docs/planning/judge-packet-triggers.md, docs/dogfood/session-001-annotated.md,
              logs/latency.jsonl (last session window), and config/triggers.yaml in effect.
              Verify every non-negotiable in the judge packet is satisfied by the evidence.
              Output a structured verdict: GO or NO-GO, with per-non-negotiable pass/fail notes
              and specific quoted evidence for each decision. Include the computed would-forward
              rate and whether it meets the 80% floor in the Done Means sentence."
  ```
- **Judge output location:** `docs/dogfood/session-001-judge-verdict.md`
- **Fallback judge:** if `codex-exec` is unavailable (rate-limited, API down), fall back to `gemini-query` with `gemini-2.5-pro`. Never fall back to another Claude instance.

---

## Change Log

| Date | Change | Why | Approved By |
|------|--------|-----|-------------|
| 2026-04-08 | Initial packet frozen | SDLC-01 run, captures the trigger-based conversational match loop from design-build-loop-clarify.md with CHALLENGE answers locked | Michael (user sign-off locked E' criterion) |
| 2026-04-08 | Added non-negotiable #11 (explicit latency budget p50 ≤ 2500ms, p95 ≤ 4000ms) and tagged #9 with required `origin` field | OQ-02 resolution: direct Gemma distillation measurement on media-server produced warm latency of 640ms, enabling an explicit budget instead of the implicit "within 5 seconds" from Done Means. OQ-03 resolution introduces `origin` field to distinguish trigger entries from legacy `/match` entries in `latency.jsonl` | Michael (apply-updates instruction) |
| 2026-04-09 | **NN11 amendment: per-class metric split.** The original NN11 wording ("Trigger → Telegram e2e latency: p50 ≤ 2500ms, p95 ≤ 4000ms") pre-dated the Class A listening window design. For Class A, the listening window is 15-45s by design (US-007) — user-driven conversation time — and cannot be compressed to fit under 2500ms. Amended NN11 is measured as two separate budgets both at p50 ≤ 2500ms and p95 ≤ 4000ms: **Class B fires** use `total_e2e_ms` (literal trigger-to-Telegram, no listening window involved), **Class A fires** use `execution_ms` (the distill → match → Telegram phase after the listening window closes, stamped from `execution_start_ts` in `_run_distill_task_body`). Class A `total_e2e_ms` is reported informationally in `latency.jsonl` but NOT gated. Epic 5 drift check 5B (GPT-5.4) flagged the single-field `execution_ms` gate as a metric redefinition; this amendment formalizes the split. | Epic 5 drift check + builder recommendation |
