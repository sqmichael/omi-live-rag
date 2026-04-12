# Omi Smart Match — Session 001 Independent Judge Verdict (Triggers Packet)

## Verdict: **NO-GO**

Session 001 does **not** meet the **Done Means** sentence (notably the ≥80% would-forward bar) and fails multiple non‑negotiables on the provided evidence.

---

## Done Means (GO/NO-GO)

**Done Means target:** "Over the DOGFOOD session, Michael would forward at least **80%** of the messages received without any editing."

**Result:** **FAIL**

**Evidence (would-forward rate):**
> "**Would-forward rate:** 1/7 = **14%** (target ≥80%)" (docs/dogfood/session-001-annotated.md)

Also, Session 001 is explicitly labeled pre‑fix:
> "**Sidecar version:** `6fae1a3` (pre-fix; fixes in `b876e1c`)" (docs/dogfood/session-001-annotated.md)

Latency in Session 001 appears within the original "within 5 seconds" expectation for the messages that actually sent:
> "**max** = 2536 ms" (docs/dogfood/session-001-annotated.md)

But the overall "forward-without-editing" outcome is far below the required bar.

---

## Would-forward rate (computed from the annotated session log)

From the "SENT" rows (#1, #2, #3, #9, #10, #12, #15) there are **7** Telegram sends and only **1** marked would-forward (row #2).

**Rate:** **1 / 7 = 14%**

**Evidence (table row showing the only would-forward):**
> "2 … Outcome **SENT** … **would-forward**" (docs/dogfood/session-001-annotated.md)

---

## NN11 latency check from `logs/latency.jsonl` (p50/p95 vs budget)

Note: the provided `logs/latency.jsonl` entries are **not from Session 001** (Session 001 is `20260409T152548-8903`, while the trigger entries shown are session_ids like `20260411T011456-6811`). Example:
> "**Session ID:** `20260409T152548-8903`" (docs/dogfood/session-001-annotated.md)
> ""session_id": "**20260411T011456-6811**" … "origin": "trigger"" (logs/latency.jsonl)

Still, per instruction, computed p50/p95 from the **trigger Class B** entries shown in `logs/latency.jsonl` using `total_e2e_ms` (per NN11 amendment for Class B).

Class B `total_e2e_ms` samples present: **614, 1968, 2470, 1533** ms.

Sorted: 614, 1533, 1968, 2470
- **p50 (median, n=4)** = (1533 + 1968) / 2 = **1750.5 ms**
- **p95 (nearest-rank on n=4)** = 4th = **2470 ms**

**Budget:** p50 ≤ 2500ms, p95 ≤ 4000ms → **PASS** on this provided sample.

---

## "3 bugs found in session 001" — are fixes reflected in *current* config?

Session 001 bugs and claimed fixes are documented here:
> "**Fix applied (commit `b876e1c`)**: `min_matched_chars=10` gate added…" (docs/dogfood/session-001-annotated.md)
> "**Fix applied (commit `b876e1c`)**: Accept "S" … map it to "A" …" (docs/dogfood/session-001-annotated.md)
> "**Fix applied (commit `b876e1c`)**: Distillation prompt … rewritten …" (docs/dogfood/session-001-annotated.md)

**What I can confirm from the provided "current config" (`config/triggers.yaml`):**
- The matched-span-length gate **is present** (but set to 8, not 10):
  > "min_matched_chars: **8**  # minimum matched span length (find me a = 9)" (config/triggers.yaml)

**What I cannot confirm from config alone (and is not proven by the provided evidence bundle):**
- The `need_source "S" → "A"` mapping fix (this is in code/prompt/validator, not YAML). Also, the current `logs/latency.jsonl` shows `need_source: "U"` (not A/B), which looks **in tension** with the judge packet's "need_source: 'A' or 'B'" framing:
  > ""need_source": "**U**"" (logs/latency.jsonl)
- The distillation prompt anti-pattern rewrite (prompt file not provided in the evidence bundle).

---

# Non-Negotiables (NN1–NN11): PASS/FAIL with quoted evidence

## NN1 — Silence by default: **FAIL**
Session 001 produced Telegram sends from **false triggers** driven by short fragments.
> "**False triggers (matched on short fragments): 8**" (docs/dogfood/session-001-annotated.md)
> "1 … Matched Text: **so** … Outcome: **SENT** … False trigger on "so"." (docs/dogfood/session-001-annotated.md)

## NN2 — Fuzzy phrase matching: **PASS**
> "fuzzy_threshold: 85  # **rapidfuzz partial_ratio** minimum for a match" (config/triggers.yaml)

## NN3 — Attribution on every fire: **FAIL**
I do not have any actual Telegram message bodies in the evidence bundle to verify "You said:" / "They said:". Also, the provided trigger logs use `need_source: "U"` rather than the packet's A/B framing.
> "Every Telegram message must name who expressed the need (`You said:` or `They said:`)." (docs/planning/judge-packet-triggers.md)
> ""need_source": "**U**"" (logs/latency.jsonl)

## NN4 — Confidence gate is real: **PASS**
The config defines the floors, and the trigger send log records the gate values alongside a send event.
> "confidence_floor: **0.55**" (config/triggers.yaml)
> "event": "trigger_match_sent" … "distill_confidence": 0.95, "**confidence_floor**": 0.55 … "match_score": 0.618 … "**people_threshold**": 0.45" (logs/latency.jsonl)

## NN5 — Reported speech is filtered: **FAIL**
No smoke-test evidence (0/2 quoted-speech non-triggers) is included in the provided bundle, and no session annotation demonstrates reported-speech rejections.
> "The detector must reject trigger phrases that appear inside quoted/reported speech…" (docs/planning/judge-packet-triggers.md)

## NN6 — Substantial-portion rule enforced: **FAIL**
Session 001 explicitly violated this via short-fragment matches.
> "**False triggers (matched on short fragments): 8**" (docs/dogfood/session-001-annotated.md)
> "rapidfuzz.partial_ratio gives score=100 for "so" … because it finds perfect 2-char substrings." (docs/dogfood/session-001-annotated.md)

## NN7 — Plugin is a dumb pipe: **PASS**
> "Dumb-pipe forwarder… The sidecar owns… Telegram delivery. This plugin does not call /match… and does not send Telegram messages." (plugin/src/index.js)
Additionally, sidecar env missing-credentials errors show Telegram creds are expected server-side:
> "reason_detail": "**TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set**"" (logs/latency.jsonl)

## NN8 — Hot-reloadable trigger config: **PASS**
> "The sidecar **hot-reloads** this file every **30 seconds** by polling mtime." (config/triggers.yaml)

## NN9 — Observable structured `latency.jsonl` with `origin: "trigger"`: **PASS**
The provided `logs/latency.jsonl` contains structured trigger events with `origin: "trigger"` and includes delivery failures.
> ""origin": "**trigger**", "event": "trigger_fire" …" (logs/latency.jsonl)
> ""origin": "trigger" … "event": "**telegram_fail**" … "reason": "missing_credentials" …" (logs/latency.jsonl)

## NN10 — Independent judge runs before ship claim: **PASS**
The judge packet explicitly assigns this judge model/path (and this run is that process).
> "**Judge:** `codex-exec` invoked as `codex exec -m gpt-5.2`." (docs/planning/judge-packet-triggers.md)

## NN11 — Latency budget p50/p95: **PASS (on provided `logs/latency.jsonl` sample)**
From the Class B `total_e2e_ms` values present (614, 1533, 1968, 2470 ms), p50 ≈ 1750.5ms and p95 = 2470ms, within budget.
> "Latency budget… **p50 ≤ 2500ms, p95 ≤ 4000ms** …" (docs/planning/judge-packet-triggers.md)
> ""class": "B" … "total_e2e_ms": **2470**" (logs/latency.jsonl)

---

## Bottom line

**NO-GO** for Session 001 against the frozen judge packet: the **14% would-forward rate** (vs **≥80%**) is a hard fail, and Session 001 shows **short-fragment false-trigger behavior** that violates NN1/NN6. The current `config/triggers.yaml` does reflect a matched-span gate (`min_matched_chars`), but the evidence bundle does not prove the other two post-session fixes (need_source mapping + prompt changes), and the provided `logs/latency.jsonl` is not the Session 001 window.
