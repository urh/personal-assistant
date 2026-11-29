"""Pick the cursor-agent model tier per request.

Goal
----
Faster bot replies for "easy" asks (read my Slack, what's on my calendar,
summarize this thread) without losing the depth of Opus-thinking for actual
coding / planning / multi-step agentic work.

Two tiers
---------
- ``TIER_FAST`` -> ``Config.cursor_model_fast`` (default: ``claude-4.6-sonnet-medium``).
  Snappy. Decent MCP tool use. Used for summaries, lookups, quick replies.
- ``TIER_DEEP`` -> ``Config.cursor_model`` (default: ``claude-opus-4-7-thinking-max``).
  Status quo. Used for everything that isn't obviously an "easy" ask, so we
  never silently downgrade hard problems.

Why heuristics, not an LLM router
---------------------------------
A second cursor-agent call just to classify the prompt would cost the
bot the very latency we're trying to save. The heuristics here are
intentionally conservative: a false-DEEP classification is fine (it just
costs a few seconds), a false-FAST classification is bad (it could give a
weak answer to a hard question). So the policy is "stay DEEP unless we have
a positive reason to go FAST".

Inputs
------
``pick_tier`` and ``resolve_model`` operate on the *user's text only* — the
preamble that ``whatsapp_listener._build_prompt`` adds is the same on every
run and would otherwise dominate keyword counts. We strip it via the well-
known ``User message:`` marker the listener emits; the Slack path passes the
cleaned user text directly so no stripping is needed.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Iterable

log = logging.getLogger(__name__)

TIER_FAST = "fast"
TIER_DEEP = "deep"


@dataclass(frozen=True)
class RoutingDecision:
    """Result of a routing decision.

    ``model`` is empty when produced by ``pick_tier`` directly; it's filled in
    by ``resolve_model`` once we know which concrete cursor-agent model name
    each tier maps to.
    """
    tier: str
    model: str
    reason: str


# --- explicit user overrides ---------------------------------------------
# Hebrew + English. Substring match (case-insensitive on the English side).
# Hebrew has no case so we just rely on raw substring.

_OVERRIDE_FAST_HE = (
    "שמעון מהר",   # "Shimon, quick"
    "תענה מהר",
    "מהר מהר",
    "תזריז",
)
_OVERRIDE_FAST_EN = (
    "fast mode",
    "quick mode",
    "be quick",
    "quick reply",
)

_OVERRIDE_DEEP_HE = (
    "תחשוב טוב",   # "think hard"
    "תחשוב היטב",
    "תכנן",
    "תחקור",
)
_OVERRIDE_DEEP_EN = (
    "think hard",
    "think deeply",
    "deep mode",
    "plan carefully",
)

# --- DEEP signals --------------------------------------------------------
# Any single match -> DEEP. Coding / planning / multi-step engineering work
# never gets downgraded.

_DEEP_KEYWORDS_RE = re.compile(
    r"""
    \b(
        implement | implement[a-z]+ |
        refactor | refactor[a-z]+ |
        redesign | re-?architect[a-z]* |
        debug | debugging |
        fix \s+ (?:the\s+)? bug |
        optimi[sz]e | optimi[sz]ation |
        write \s+ (?:a\s+)? test (?:s)? |
        add   \s+ (?:a\s+)? test (?:s)? |
        unit  \s+ test (?:s)? |
        migrate | migration |
        deploy | deployment |
        plan  \s+ (?:a|the|my|this) |
        design \s+ doc |
        write \s+ (?:a\s+)? script |
        write \s+ code |
        spawn \s+ a \s+ subagent |
        review \s+ (?:this|the|my) \s+ (?:pr|code|patch|diff)
    )\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

_DEEP_HE_KEYWORDS = (
    "תחשוב",       # "think"
    "תכנן",        # "plan"
    "תחקור",       # "investigate"
    "ארכיטקטורה",  # "architecture"
    "באג",         # "bug"
    "תכנון",
    "תממש",        # "implement"
    "תכתוב סקריפט",
    "תכתוב קוד",
    "תייעל",       # "optimize"
    "תאתר תקלה",
)

# Code-shape signals: anything that looks like the user is pasting code or
# referring to a concrete file in the repo. ``/`` alone is too noisy (URLs),
# so require a leading slash followed by a word — typical of unix paths.
_CODE_SHAPE_RE = re.compile(
    r"```|"          # any fenced code block
    r"`[^`\n]{4,}`|" # inline backtick longer than 4 chars (function name etc.)
    r"(?:^|\s)/[a-z0-9_.-]+/[a-z0-9_./-]+|"  # /opt/foo, /etc/bar
    r"\bdef\s+\w+\s*\(|\bclass\s+\w+|\bfunction\s+\w+\s*\(",
    re.IGNORECASE,
)

# --- FAST signals --------------------------------------------------------
# Promote to FAST only if the prompt clearly looks like a read / lookup /
# summary AND no DEEP signal fired AND it isn't too long.

_FAST_KEYWORDS_RE = re.compile(
    r"""
    \b(
        summari[sz]e | summary | tl ; ?dr | recap |
        what['']?s \s+ (?:on|in|new|happening|up) |
        what \s+ (?:do|did) \s+ i \s+ (?:have|miss) |
        how \s+ many | who \s+ is | when \s+ is | where \s+ is |
        list \s+ (?:my|the|all) | show \s+ me | give \s+ me \s+ a \s+ list |
        unread (?:s)? | mention (?:s)? | digest |
        translate | rephrase | rewrite \s+ (?:as|in)
    )\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

_FAST_HE_KEYWORDS = (
    "סכם",            # "summarize" (imperative)
    "תסכם",           # "summarize" (imperative, m.)
    "תסכמי",          # "summarize" (imperative, f.)
    "תקציר",          # "summary"
    "מה יש לי",        # "what do I have"
    "מה בלוח",         # "what's on the calendar"
    "מה היומן",        # "what's the calendar"
    "מה חדש",          # "what's new"
    "תזכיר",          # "remind me"
    "תרגם",           # "translate"
    "תתרגם",
    "תקרא",           # "read [aloud]"
    "תקריא",          # "read aloud" (f.)
    "כמה ",           # "how many" (with trailing space to avoid כמה=word)
    "מי הוא",
    "מי היא",
    "מתי ",
    "תראה",           # "show"
    "תציג",           # "display"
    "סלאק",           # "Slack" transliterated
    " DM ",
    " DMs ",
    "אזכורים",         # "mentions"
    "לא נקראו",        # "unread"
    "אימיילים",        # "emails"
    "מיילים",
)

# Short prompts ending in '?' get a small bonus — they're usually questions.
_QUESTION_RE = re.compile(r"\?\s*$", re.UNICODE)

# Hard ceilings:
# - prompts longer than this stay DEEP regardless of FAST keywords. Long asks
#   tend to be detailed specs.
# - questions shorter than this can promote to FAST without keywords.
_FAST_MAX_CHARS = 600
_SHORT_QUESTION_MAX_CHARS = 200


# --- prompt extraction ---------------------------------------------------

# Markers used by the WhatsApp listener's _build_prompt. Matched in order;
# the first hit wins. ``User message:`` is the canonical one, the others are
# defensive in case the preamble shape changes again.
_USER_PROMPT_MARKERS = (
    "User message:\n",
    "User message:",
    "User said:",
    "User asked:",
)


def _extract_user_text(prompt: str) -> str:
    """Strip the bot preamble + bootstrap transcript so the router only looks
    at the actual user content.

    The preamble is identical every run and contains words like "Read",
    "transcribed", "context" that would falsely bias DEEP. The bootstrap
    transcript can contain hours of unrelated chatter. Both must go.
    """
    text = prompt or ""
    last_idx = -1
    last_marker = ""
    for marker in _USER_PROMPT_MARKERS:
        # Walk to the LAST occurrence so we get the actual user message, not
        # any earlier mention of the marker phrase inside the preamble.
        i = text.rfind(marker)
        if i > last_idx:
            last_idx = i
            last_marker = marker
    if last_idx < 0:
        return text.strip()
    return text[last_idx + len(last_marker):].strip()


def _has_any(text: str, words: Iterable[str]) -> bool:
    """Substring match. Hebrew is case-less; for English we lower the haystack
    once and lower each needle on the fly (cheap)."""
    lowered = text.lower()
    for w in words:
        # Hebrew letters are not affected by .lower(); ASCII gets folded.
        if w.lower() in lowered:
            return True
    return False


# --- public API ----------------------------------------------------------


def pick_tier(prompt: str) -> RoutingDecision:
    """Decide FAST vs DEEP for a given user prompt.

    Order:
      1. Explicit user overrides (Hebrew + English).
      2. DEEP signals (coding/planning verbs, code shape, Hebrew DEEP words).
      3. Length cap (>600 chars stays DEEP).
      4. FAST signals (summarize/lookup/read keywords).
      5. Short question fallback (very short prompt ending in '?' -> FAST).
      6. Personal box: FAST. Work box: DEEP.

    Returns a ``RoutingDecision`` with an empty ``model`` field; call
    ``resolve_model`` to fill it in.
    """
    text = _extract_user_text(prompt)
    if not text:
        return RoutingDecision(TIER_DEEP, "", "empty prompt — defaulting deep")

    # 1. Explicit overrides win.
    if _has_any(text, _OVERRIDE_FAST_HE) or _has_any(text, _OVERRIDE_FAST_EN):
        return RoutingDecision(TIER_FAST, "", "user override → fast")
    if _has_any(text, _OVERRIDE_DEEP_HE) or _has_any(text, _OVERRIDE_DEEP_EN):
        return RoutingDecision(TIER_DEEP, "", "user override → deep")

    # 2. DEEP keywords / code shape.
    if _DEEP_KEYWORDS_RE.search(text):
        return RoutingDecision(TIER_DEEP, "", "deep verb (impl/refactor/etc)")
    if _has_any(text, _DEEP_HE_KEYWORDS):
        return RoutingDecision(TIER_DEEP, "", "deep keyword (he)")
    if _CODE_SHAPE_RE.search(text):
        return RoutingDecision(TIER_DEEP, "", "code-shape detected")

    # 3. Long prompts stay DEEP.
    if len(text) > _FAST_MAX_CHARS:
        return RoutingDecision(TIER_DEEP, "", f"prompt long ({len(text)} chars)")

    # 4. Promote to FAST on a clear lookup/summary signal.
    if _FAST_KEYWORDS_RE.search(text):
        return RoutingDecision(TIER_FAST, "", "summary/lookup keyword (en)")
    if _has_any(text, _FAST_HE_KEYWORDS):
        return RoutingDecision(TIER_FAST, "", "summary/lookup keyword (he)")

    # 5. Short questions (<200 chars ending in '?') get fast tier — these are
    #    almost always trivia / quick lookups in the bot's actual traffic.
    if len(text) <= _SHORT_QUESTION_MAX_CHARS and _QUESTION_RE.search(text):
        return RoutingDecision(TIER_FAST, "", "short question")

    # 6. Personal box: ordinary asks are light, so stay on the fast model
    # unless a DEEP signal already fired. Work box keeps the conservative
    # default (unknown -> deep).
    if os.environ.get("PERSONAL_ONLY_MODE", "").strip().lower() in {
        "1", "true", "yes", "on",
    }:
        return RoutingDecision(TIER_FAST, "", "personal box, no deep signal — fast")
    return RoutingDecision(TIER_DEEP, "", "no fast signal — staying deep")


def resolve_model(
    prompt: str,
    *,
    fast_model: str,
    deep_model: str,
    quiet: bool = False,
) -> RoutingDecision:
    """Pick a tier for ``prompt`` and resolve it to a concrete model name.

    Logs the decision at INFO so production logs let us tune the heuristics
    against real traffic. Pass ``quiet=True`` from tests to keep stderr tidy.
    """
    decision = pick_tier(prompt)
    model = fast_model if decision.tier == TIER_FAST else deep_model
    out = RoutingDecision(decision.tier, model, decision.reason)
    if not quiet:
        log.info(
            "model router: tier=%s model=%s reason=%s prompt_len=%d",
            out.tier,
            out.model,
            out.reason,
            len(prompt or ""),
        )
    return out
