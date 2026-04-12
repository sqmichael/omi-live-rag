# Design-Build-Loop: Trigger-Based Conversational Match for Omi RAG

**Created**: 2026-04-08
**Status**: ITCH LOCKED — moving to CHALLENGE
**Last Updated**: 2026-04-08

---

## 1. ITCH ✓ LOCKED

### The Job to Be Done
> I am a **connector**. My job is to help the people I meet find matches from my Boardy network. When I'm wearing Omi in a conversation, I want Boardy to quietly ride along on top of how I already talk — listening carefully when I ask natural networking questions ("so what are you working on now", "what brings you here"), and firing matches immediately when I explicitly invoke it ("what's up what's up", "who do I know…"). Every Telegram I receive should be one I deliberately invited and would forward without editing. Silence by default, signal on command.

### Current Workaround
> Today I mentally filter every Telegram Omi sends me:
> - Every raw segment fires `/match` before a sentence is even finished
> - The formatter confidently lists top-3 regardless of absolute score
> - There's no attribution — I have to remember whose need it was for
> - Nothing persists back to Boardy, so every meeting starts cold

### Success Criteria (LOCKED)
> **E'. Trigger-bound success.** When I say a trigger phrase during a real conversation, Boardy returns an attributed match within a few seconds based on what was just said (or is about to be said). When I don't say a trigger, it stays silent. Every message I get is one I deliberately asked for and is useful to forward.
>
> **Trust-the-silence** (B from the earlier menu) is acknowledged as a directional bar we can't fully hit yet — revisit in REFLECT.

---

## 2. ARCHITECTURE (trigger-based)

### The core shift
The match unit is a **conversation**, not a sentence. The trigger is a **natural phrase Michael already says**, not an artificial wake-word. Two trigger classes, one shared pipeline.

### Trigger Class A — "Listen mode" (natural questions to the other person)
When Michael says one of these, the sidecar enters a **listening window** (~30-60s or until the next silence gap). During the window, it accumulates whatever the other person says, then distills that answer via Gemma and fires a match.

Seed phrase list (configurable, not exhaustive):
- *"so what are you working on now"*
- *"what brings you here"*
- *"what do you do"*
- *"tell me about yourself"*
- *"what are you up to these days"*
- *"what's your focus right now"*
- *"what are you excited about"*
- *"what's the latest with you"*
- *"what's your story"*
- *"what are you looking for"*
- *"what do you need"*

### Trigger Class B — "Act mode" (direct invocations aimed at Boardy)
When Michael says one of these, the sidecar **snapshots the rolling buffer immediately** and fires.

Seed phrase list:
- *"what's up what's up"* — broad scan of buffer
- *"let me think who..."*
- *"who do I know..."*
- *"I know someone..."*
- *"find me a..."*
- *"who can I introduce..."*
- *"boardy boardy"* — escape hatch

### Shared pipeline
```
Omi segments ──> sidecar rolling buffer (last ~120s per-segment with is_user, speaker)
                       │
                       ├── trigger detector (scans is_user:true segments only)
                       │
                       ├── Class A hit ──> start listening window ──┐
                       │                                             │
                       ├── Class B hit ──> snapshot buffer now ──────┤
                       │                                             │
                       │                                             ▼
                       │                              Gemma distillation
                       │                              (context + trigger → match_query,
                       │                               need_source, need_summary,
                       │                               domain_signals, confidence)
                       │                                             │
                       │                                             ▼
                       │                                    Boardy /match call
                       │                                             │
                       │                                             ▼
                       │                          Attributed Telegram:
                       │                          "Ben said he needs X → here are 3 people"
                       │                                             │
                       │                                             ▼
                       │                          (if Gemma confidence < floor → silent)
```

### What the Gemma distillation returns
```json
{
  "match_query": "ideal search string for Boardy /match",
  "need_source": "U" | "A" | "B",
  "need_summary": "one-line attribution-ready summary",
  "domain_signals": ["stage", "geography", "tech", "..."],
  "confidence": 0.0-1.0
}
```

### What the rolling buffer stores
Per segment: `(timestamp, text, is_user, speaker)`. Ring buffer, drops segments older than ~120s. No session concept, no silence-based flush for the buffer itself (only for Class A listening windows).

---

## 3. HOW THE ORIGINAL SUB-PROBLEMS COLLAPSE

| Original sub-problem | Status under trigger architecture |
|---|---|
| **1. Diarization (filter by speaker)** | Not a filter. `is_user` is used only for attribution in the output message and to decide which segments the trigger detector scans. |
| **2. Multi-speaker attribution** | Deferred (1:1 is the current scope). |
| **3. Conversation memory (sidecar)** | Solved by the 120s rolling buffer. Cross-session memory (Boardy `layer1_profile` writeback) stays as a separate follow-on loop. |
| **4. Confidence gating / silence** | Silence is achieved primarily by "no trigger = no fire". Residual role: if Gemma's `confidence < floor` after distillation, suppress the send. |
| **Segment debouncing** | No longer a problem. We don't fire on sentences — we fire on triggers. The rolling buffer handles fragmentation naturally. |

---

## 4. EXPLICITLY OUT OF SCOPE FOR THIS LOOP

- Writing session transcripts back to Boardy `person.layer1_profile` (separate loop, depends on person identification)
- Identifying *who* the other speaker is (not needed for the trigger model; would enrich matches if added later)
- 3+ person conversations / multi-speaker attribution
- Interactive clarifying questions (replaced by silence-by-default + user-driven triggers)
- Whisper + pyannote custom diarization (Omi's `is_user` is sufficient)
- Per-trigger prompt templating beyond the initial 2-3 (start minimal, expand after DOGFOOD)

---

## 5. CHALLENGE (starting now)

Goal: before writing a line of code, stress-test the design. Find the things that will break it.

### Questions to answer in CHALLENGE

1. **Trigger false-positive rate.** How often does a natural conversation contain the phrase "what do you do" or "tell me about yourself" *not* directed as a trigger? Can we distinguish "so tell me about yourself" (trigger) from "he said to tell me about yourself" (quoted speech)? — Need empirical test on a real conversation log.

2. **Trigger false-negative rate.** When Michael asks the question slightly differently ("tell me what you're working on" vs "what are you working on"), does the detector miss it? Should matching be fuzzy / embedding-based instead of exact phrase?

3. **Listening window close condition.** Is "30s hard timeout" right, or should we close on first N-second silence gap? What if the other person is mid-thought and pauses?

4. **Gemma latency budget.** Distillation adds a Gemma round-trip on top of the match call. Total end-to-end budget from trigger to Telegram: target <5s. Current Gemma warm latency ~180ms — achievable, but need to verify with realistic context sizes.

5. **Context window sizing.** 120s buffer → how many tokens does that become when formatted for Gemma? Gemma 4 E2B context is small. May need to compact older segments.

6. **Attribution when Michael himself expresses the need.** If Michael says "find me a speaker on X", the trigger is Class B and `need_source = U`. The formatted message should say "You said you need a speaker on X → here are 3 people" not "Ben said…". Need to handle U-attribution cleanly.

7. **What happens when a trigger fires but Gemma confidence is low.** Silent? Send a "nothing confident" acknowledgment? I'd lean silent (matches the trust-the-silence bar), but worth being explicit.

8. **Debouncing triggers themselves.** If Michael says "what's up what's up" and then says it again 3 seconds later, do we fire twice? Probably need a cooldown window per trigger (~15-30s).

9. **Class A triggers that are also common conversational filler.** "What do you do" is asked constantly, including by the other person. Detector must fire only on `is_user: true` AND only when it's a substantial portion of the utterance, not embedded.

10. **Persistence of trigger config.** Where do trigger phrases live? Plugin env? Sidecar config file? User-editable via Telegram command? Start with sidecar config file; Telegram command comes later.

### Decisions needed before BUILD

- [ ] Final list of Class A and Class B triggers (v0 set — can expand in DOGFOOD)
- [ ] Fuzzy vs exact phrase matching for triggers
- [ ] Listening window close condition (time-based vs silence-based vs hybrid)
- [ ] Gemma prompt template — one generic vs per-trigger-class
- [ ] Confidence floor value for silence gate
- [ ] Trigger cooldown window value
- [ ] Where to store rolling buffer + listening window state (sidecar in-memory, keyed by… what? uid_from_plugin?)

---

## 6. BUILD

[Not started — waiting on CHALLENGE answers]

Outline:
1. Rolling 120s buffer in sidecar state
2. Trigger phrase detector (configurable list, standalone-utterance check)
3. Listening window state machine (Class A)
4. Gemma distillation prompt + JSON parse
5. Wire trigger → distill → `/match` → attributed Telegram
6. Confidence floor gate
7. Trigger cooldown

Estimated: ~1 evening once CHALLENGE is answered.

---

## 7. DOGFOOD

[Not started]

Plan: run through a real coffee or event conversation with Boardy ambient. Measure:
- Trigger fire rate (deliberate vs accidental)
- Match quality on each fire (forward-worthy yes/no)
- Latency from trigger to Telegram
- Silence-feels-right vs silence-feels-broken

---

## 8. REFLECT

[Not started]

Questions to revisit:
- Does trust-the-silence (criterion B) feel real after 1-2 weeks of use?
- Which triggers fire most? Least? Delete the dead ones.
- What triggers should I add that I keep wishing for?
- Is this the right place to start on Boardy conversation writeback, or is it still premature?
