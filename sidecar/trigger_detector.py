"""
Trigger detector for the Omi RAG pipeline (Epic 2).

Pure functions over a single segment + the loaded triggers config + cooldown
state. Returns a list of fire/suppression events. The caller is responsible
for logging events and acting on fires — this module does no IO and does not
mutate anything except the cooldown state dict that was explicitly passed in.

Detection pipeline per segment (is_user: true only):
  1. Fuzzy match each configured phrase against the normalized segment text
     using rapidfuzz.fuzz.partial_ratio_alignment. Threshold default 85
     (per-phrase override via `fuzzy_threshold` in triggers.yaml).
  2. Reported-speech filter: reject if any of a blocklist of reporting verbs
     appears in the 6 normalized tokens immediately before the match span.
  3. Substantial-portion rule (any of A/B/C satisfies):
     A) match covers >= settings.substantial_portion_ratio of segment tokens
     B) segment has <= settings.short_standalone_tokens tokens total
     C) match ends within 3 characters of the end of the normalized segment
        (treated as "final clause" — fuzzier than a strict punctuation scan
        but simpler and robust to Omi's inconsistent punctuation)
  4. Cooldowns: per-class (20s) + global (8s) suppressions. A phrase with
     `bypass_cooldown: true` in triggers.yaml skips both.

One fire per segment: Class A is checked before Class B; the first matching
phrase wins and detection stops. This prevents a single segment from firing
multiple triggers.

Epic 2 scope: this module produces events but does not distill or match.
Epics 3/4 consume these events to drive listening windows, Gemma
distillation, and attributed Telegram delivery.
"""

from __future__ import annotations

import re
from typing import Any

try:
    from rapidfuzz.fuzz import partial_ratio_alignment
except ImportError:  # pragma: no cover — production deploys always install rapidfuzz
    partial_ratio_alignment = None  # type: ignore[assignment]


# Reporting verbs and phrases that strongly indicate quoted/reported speech.
# Applied as a lookbehind filter: if any of these appears within 6 tokens
# before the trigger match, the match is rejected. Single words are checked
# against the token set; multi-word phrases are checked as substrings of the
# joined lookbehind string.
REPORTED_SPEECH_WORDS: frozenset[str] = frozenset(
    {
        "said", "says", "told", "telling", "tells",
        "asked", "quote", "mentioned", "called",
    }
)
# Note: bare "tell" is intentionally NOT included. "Tell me, what do you do?"
# is a natural networking question; blocking it would create false positives.
# Only the -ing and -s forms ("telling", "tells") reliably indicate
# reported/ongoing speech (e.g., "I was telling Sarah what you do…",
# "she tells me what you do…").
REPORTED_SPEECH_PHRASES: tuple[str, ...] = (
    "was like",
    "goes like",
    "is like",
    "he's like",
    "she's like",
    "they're like",
)

# Character slack for rule C (near-end-of-segment) in the substantial-portion
# check. Small enough that "so what do you do" with trailing "?" still
# qualifies, large enough to survive minor tokenizer variation.
_NEAR_END_SLACK_CHARS = 3


def normalize(text: str) -> str:
    """Lowercase, canonicalize smart apostrophes, strip punctuation except
    ASCII apostrophes (which matter for contractions like 'what's'), collapse
    whitespace.

    Unicode-apostrophe canonicalization is load-bearing for the reported-speech
    filter: Omi's STT (and copy-paste from phone keyboards) can emit curly
    quotes, and without this step `"he's like what do you do"` would normalize
    to `"he s like what do you do"` and bypass the `"he's like"` phrase in
    REPORTED_SPEECH_PHRASES. Drift 2, Epic 2 checkpoint 2B.
    """
    # Canonicalize every apostrophe-ish codepoint to ASCII before stripping.
    # U+2019 RIGHT SINGLE QUOTATION MARK (’ — the most common smart apostrophe),
    # U+2018 LEFT SINGLE QUOTATION MARK (‘), U+02BC MODIFIER LETTER APOSTROPHE (ʼ),
    # U+FF07 FULLWIDTH APOSTROPHE ('), U+201B SINGLE HIGH-REVERSED-9 QUOTATION MARK (‛).
    canonicalized = (
        text.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u02bc", "'")
        .replace("\uff07", "'")
        .replace("\u201b", "'")
    )
    lowered = canonicalized.lower()
    stripped = re.sub(r"[^\w\s']", " ", lowered)
    collapsed = re.sub(r"\s+", " ", stripped).strip()
    return collapsed


def _passes_reported_speech_filter(
    segment_normalized: str, match_start: int
) -> bool:
    """Return True if the 6 tokens before `match_start` do NOT contain any
    reporting verb or phrase. False (rejected) if a reporting marker is
    found."""
    prefix = segment_normalized[:match_start].strip()
    if not prefix:
        return True
    tokens = prefix.split()
    lookbehind = tokens[-6:]
    lookbehind_set = set(lookbehind)
    lookbehind_str = " ".join(lookbehind)
    if REPORTED_SPEECH_WORDS & lookbehind_set:
        return False
    return not any(phrase in lookbehind_str for phrase in REPORTED_SPEECH_PHRASES)


def _passes_substantial_portion(
    segment_normalized: str,
    segment_tokens: list[str],
    phrase_tokens: list[str],
    match_start: int,
    match_end: int,
    ratio: float,
    short_tokens: int,
) -> bool:
    """Return True if any of the three substantial-portion rules is satisfied.

    A) phrase_count / segment_count >= ratio
    B) segment_count <= short_tokens (short standalone)
    C) match end is within _NEAR_END_SLACK_CHARS of segment end (final clause)
    """
    seg_count = len(segment_tokens)
    if seg_count == 0:
        return False
    phrase_count = len(phrase_tokens)
    if phrase_count == 0:
        return False
    # Rule B first — cheapest check
    if seg_count <= short_tokens:
        return True
    # Rule A
    if (phrase_count / seg_count) >= ratio:
        return True
    # Rule C
    if match_end >= len(segment_normalized) - _NEAR_END_SLACK_CHARS:
        return True
    return False


def detect(
    segment: dict[str, Any],
    triggers_config: dict[str, Any],
    now: float,
    cooldown_state: dict[str, Any],
) -> list[dict[str, Any]]:
    """Detect trigger fires and cooldown suppressions for a single segment.

    Returns a list of events. Each event has a `kind` of either:
      - "fire": the trigger passed all gates and should be acted on
      - "cooldown_suppressed": the trigger matched the content gates but was
        blocked by a cooldown timer

    Other rejections (not is_user, blocklist, substantial portion) are silent
    — they return no events. Only meaningful trigger attempts produce log
    records, to keep `latency.jsonl` signal-dense during DOGFOOD.

    Mutates `cooldown_state` in place on real fires:
      - cooldown_state["last_fire_at_global"] = now
      - cooldown_state["last_fire_at_by_class"][class_name] = now

    Arguments:
      segment: dict with keys {text, is_user, speaker, ts} at minimum
      triggers_config: the parsed triggers.yaml structure
        {class_a: [...], class_b: [...], settings: {...}}
      now: wall-clock time (time.time()) used for cooldown checks and
        fire timestamps
      cooldown_state: dict with optional keys:
        - "last_fire_at_global": float
        - "last_fire_at_by_class": dict[str, float]
        Missing keys are treated as 0.0 (no prior fire).

    Returns: list of event dicts (may be empty)
    """
    events: list[dict[str, Any]] = []

    # Only is_user segments can fire triggers. Trigger phrases are things
    # Michael says, either as natural networking questions (Class A) or as
    # direct invocations (Class B).
    if not segment.get("is_user"):
        return events

    if partial_ratio_alignment is None:
        # rapidfuzz unavailable — detection disabled, but don't crash. In
        # production this module is imported at sidecar startup, so if
        # rapidfuzz is missing the sidecar will log an ImportError on boot
        # and ops will fix it. Returning empty here means /segment keeps
        # buffering but no triggers fire.
        return events

    settings = triggers_config.get("settings") or {}
    default_threshold = float(settings.get("fuzzy_threshold", 85))
    cooldown_class_s = float(settings.get("cooldown_class_s", 20))
    cooldown_global_s = float(settings.get("cooldown_global_s", 8))
    ratio = float(settings.get("substantial_portion_ratio", 0.4))
    short_tokens = int(settings.get("short_standalone_tokens", 12))
    min_matched_chars = int(settings.get("min_matched_chars", 10))

    segment_text = segment.get("text") or ""
    if not segment_text.strip():
        return events

    segment_normalized = normalize(segment_text)
    segment_tokens = segment_normalized.split()
    if not segment_tokens:
        return events

    def _try_match(
        phrase_entry: dict[str, Any], class_name: str
    ) -> dict[str, Any] | None:
        """Fuzzy-match a phrase entry against the segment, then run the
        reported-speech and substantial-portion gates. Returns a 'candidate'
        dict on success (caller still needs to apply cooldown logic), or None
        if any content gate rejected the phrase. Side effect: appends to
        `events` the first content-suppression event per segment (blocklist or
        substantial-portion) so DOGFOOD annotation can distinguish
        detector-saw-but-filtered from no-match. NN9 (Epic 2 drift 1)."""
        phrase = phrase_entry.get("phrase")
        if not phrase:
            return None
        phrase_normalized = normalize(phrase)
        if not phrase_normalized:
            return None
        phrase_tokens = phrase_normalized.split()
        phrase_threshold = float(
            phrase_entry.get("fuzzy_threshold", default_threshold)
        )
        alignment = partial_ratio_alignment(phrase_normalized, segment_normalized)
        if alignment is None or alignment.score < phrase_threshold:
            return None
        match_start = alignment.dest_start
        match_end = alignment.dest_end
        if match_end <= match_start:
            return None

        matched_text = segment_normalized[match_start:match_end]
        score = float(alignment.score)

        # Gate 0: minimum matched length. partial_ratio gives 100% for
        # "so" matching "so what are you working on" because it finds
        # perfect 2-char substrings. Require the matched span to be at
        # least min_matched_chars characters long. Default 10 eliminates
        # all DOGFOOD-1 false triggers ("so"=2, "you"=3, "right"=5,
        # "or what"=7, "but you"=7, "i i"=3) while preserving real
        # triggers ("boardy boardy"=13, "i know someone"=14).
        if len(matched_text) < min_matched_chars:
            return None

        # Gate 1: reported-speech blocklist
        if not _passes_reported_speech_filter(segment_normalized, match_start):
            # Only emit the FIRST content-suppression per segment — keeps logs
            # signal-dense while still making filter hits visible.
            if not any(
                e.get("kind") in ("blocklist_suppressed", "substantial_portion_suppressed")
                for e in events
            ):
                events.append(
                    {
                        "kind": "blocklist_suppressed",
                        "class": class_name,
                        "phrase": phrase,
                        "matched_text": matched_text,
                        "fuzzy_score": score,
                        "suppressed_reason": "reported_speech",
                        "fired_at": now,
                    }
                )
            return None

        # Gate 2: substantial portion
        if not _passes_substantial_portion(
            segment_normalized,
            segment_tokens,
            phrase_tokens,
            match_start,
            match_end,
            ratio,
            short_tokens,
        ):
            if not any(
                e.get("kind") in ("blocklist_suppressed", "substantial_portion_suppressed")
                for e in events
            ):
                events.append(
                    {
                        "kind": "substantial_portion_suppressed",
                        "class": class_name,
                        "phrase": phrase,
                        "matched_text": matched_text,
                        "fuzzy_score": score,
                        "suppressed_reason": "substantial_portion",
                        "fired_at": now,
                    }
                )
            return None

        return {
            "phrase": phrase,
            "phrase_threshold": phrase_threshold,
            "matched_text": matched_text,
            "fuzzy_score": score,
            "class": class_name,
        }

    def _fire(
        candidate: dict[str, Any], bypass_cooldown: bool
    ) -> None:
        """Emit a fire event and update cooldown state. Clears any
        content-suppression events that accumulated earlier for the same
        segment — a real fire outranks a suppression, we don't want both in
        the log."""
        events[:] = [
            e
            for e in events
            if e.get("kind") not in ("blocklist_suppressed", "substantial_portion_suppressed")
        ]
        events.append(
            {
                "kind": "fire",
                "class": candidate["class"],
                "phrase": candidate["phrase"],
                "matched_text": candidate["matched_text"],
                "fuzzy_score": candidate["fuzzy_score"],
                "phrase_threshold": candidate["phrase_threshold"],
                "bypass_cooldown": bypass_cooldown,
                "fired_at": now,
            }
        )
        cooldown_state["last_fire_at_global"] = now
        class_map = cooldown_state.setdefault("last_fire_at_by_class", {})
        class_map[candidate["class"]] = now

    # Pass 1: bypass-first pre-scan. A phrase with `bypass_cooldown: true`
    # (e.g. `boardy boardy`) is an explicit override and MUST fire ahead of
    # any Class A phrase that might otherwise cooldown-suppress it. Without
    # this pre-scan, a segment like "so what are you working on, boardy boardy"
    # would hit Class A first, emit a cooldown_suppressed event, and return
    # before Class B's bypass phrase ever got a chance. Drift 3, Epic 2
    # checkpoint 2B.
    for class_name in ("A", "B"):
        class_key = "class_a" if class_name == "A" else "class_b"
        phrases = triggers_config.get(class_key) or []
        for phrase_entry in phrases:
            if not isinstance(phrase_entry, dict):
                continue
            if not phrase_entry.get("bypass_cooldown"):
                continue
            candidate = _try_match(phrase_entry, class_name)
            if candidate is None:
                continue
            _fire(candidate, bypass_cooldown=True)
            return events

    # Pass 2: normal scan. Class A first, then Class B. First match wins —
    # one fire per segment.
    for class_name in ("A", "B"):
        class_key = "class_a" if class_name == "A" else "class_b"
        phrases = triggers_config.get(class_key) or []
        for phrase_entry in phrases:
            if not isinstance(phrase_entry, dict):
                continue
            # Bypass phrases were handled in pass 1 — skip them here so they
            # don't double-fire.
            if phrase_entry.get("bypass_cooldown"):
                continue
            candidate = _try_match(phrase_entry, class_name)
            if candidate is None:
                continue

            # Cooldown gate: per-class 20s + global 8s.
            last_global = float(cooldown_state.get("last_fire_at_global", 0.0))
            last_class_map = cooldown_state.get("last_fire_at_by_class") or {}
            last_class = float(last_class_map.get(class_name, 0.0))
            if (now - last_global) < cooldown_global_s:
                events.append(
                    {
                        "kind": "cooldown_suppressed",
                        "class": class_name,
                        "phrase": candidate["phrase"],
                        "matched_text": candidate["matched_text"],
                        "fuzzy_score": candidate["fuzzy_score"],
                        "suppressed_reason": "cooldown_global",
                        "cooldown_remaining_s": round(
                            cooldown_global_s - (now - last_global), 2
                        ),
                        "fired_at": now,
                    }
                )
                return events
            if (now - last_class) < cooldown_class_s:
                events.append(
                    {
                        "kind": "cooldown_suppressed",
                        "class": class_name,
                        "phrase": candidate["phrase"],
                        "matched_text": candidate["matched_text"],
                        "fuzzy_score": candidate["fuzzy_score"],
                        "suppressed_reason": "cooldown_class",
                        "cooldown_remaining_s": round(
                            cooldown_class_s - (now - last_class), 2
                        ),
                        "fired_at": now,
                    }
                )
                return events

            # All gates passed — fire.
            _fire(candidate, bypass_cooldown=False)
            return events

    return events


def reset_cooldowns(cooldown_state: dict[str, Any]) -> None:
    """Clear all cooldown timers. Called on session reset (300s idle)."""
    cooldown_state["last_fire_at_global"] = 0.0
    cooldown_state["last_fire_at_by_class"] = {}
