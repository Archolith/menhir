"""Temporal-intent detection for recall (Chronostratum Rung 2, transparent baseline).

A query carries temporal intent that should change which facts recall returns:

    "what is X now / currently"            -> CURRENT_BELIEF (expired_at IS NULL)
    "what did we believe / what broke ...  -> AS_KNOWN_AT (include invalidated; belief drift)
       before / used to / originally / was"
    "what was true as of <date>"           -> AS_OF_WORLD (world time at as_of)

This is the deterministic keyword baseline that decides the temporal lens + whether to
include invalidated beliefs. The LLM planner (menhir_agentic_recall) is the richer
variant; this is the falsifiable floor that needs no model. It feeds temporal.matches_query.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache

from menhir.domain import temporal_lexicon
from menhir.domain.temporal import InvalidTemporalCutoff, RecallTemporalContext, TemporalQuery

# Query-classifier extras. ON PURPOSE audience-specific -- do NOT merge them into the
# shared core (temporal_lexicon), or the TEXT classifier (facet_derivation) would start
# matching them. The shared historical markers are not contiguous here, so they are
# threaded back in at their original positions (see _history_cues) to keep the cue
# order -- and therefore which cue fires first for explainability -- byte-identical.
_HISTORY_EXTRAS_PREFIX: tuple[str, ...] = (
    "originally", "before", "what broke", "what did we believe", "what did i believe",
    "regress", "history", "historically", "earlier", "back when", "at the time", "former",
)
_HISTORY_EXTRAS_SUFFIX: tuple[str, ...] = ("stopped working", "since when")
_CURRENT_EXTRAS: tuple[str, ...] = ("today", "latest", "at present", "these days")


def _history_cues() -> tuple[str, ...]:
    """Full history-cue list with the shared core threaded at its original positions."""
    return (
        temporal_lexicon._SHARED_HISTORICAL_MARKERS[:2]
        + _HISTORY_EXTRAS_PREFIX
        + temporal_lexicon._SHARED_HISTORICAL_MARKERS[2:]
        + _HISTORY_EXTRAS_SUFFIX
    )


def _current_cues() -> tuple[str, ...]:
    return temporal_lexicon._SHARED_CURRENT_MARKERS + _CURRENT_EXTRAS


_HISTORY_CUES: tuple[str, ...] = _history_cues()
# Explicit current cues -> CURRENT_BELIEF (also the default).
_CURRENT_CUES: tuple[str, ...] = _current_cues()

# Cues that legitimately match longer inflections (stem cues): allow a trailing \w*.
_STEM_CUES: frozenset[str] = frozenset({"regress"})
_INFLECTION = r"(?:s|es|ed|ing|ly)?"
_EXACT_CUES = frozenset({"current", "currently", "now", "today"})


@cache
def _compile_cue(cue: str) -> re.Pattern[str]:
    """Whole-word(-sequence) matcher via lookarounds; internal whitespace -> \\s+.

    Cached per cue string (compiled once); the cue lists themselves are still read live
    per call so a patched shared lexicon (CF-58) is followed."""
    body = r"\s+".join(re.escape(part) for part in cue.split())
    # Stems take any suffix; other word-final cues keep common inflections (diffs, formerly).
    tail = r"\w*" if cue in _STEM_CUES else (_INFLECTION if cue not in _EXACT_CUES and cue.strip()[-1:].isalnum() else "")
    return re.compile(r"(?<!\w)" + body + tail + r"(?!\w)")

# Match a date-shaped token, not a year range or a hyphenated title.
# Keep T-suffixed fields intact so the cutoff parser can reject malformed times.
_AS_OF_RE = re.compile(
    r"\b(?:as of|on|at)\s+(\d{4}-\d{2}-\d{2}(?:T[^\s,;?!)]*)?\.?)(?=$|[\s,;?!)])",
    re.IGNORECASE,
)

# Explicit belief-time cues ("what did we/menhir know/believe at/as of <date>").
_BELIEF_TIME_CUES: tuple[str, ...] = (
    "what did we believe", "what did i believe", "what did menhir believe",
    "what did we know", "what did i know", "what did menhir know",
    "did we believe", "did we know", "did menhir know",
    "believed as of", "known as of", "knew as of",
    "believed on", "known on", "knew on",
    "believed at", "known at", "knew at",
)


def is_belief_time_query(text: str) -> bool:
    """True when a query explicitly asks what Menhir/the user knew or believed at a point in time."""
    lowered = text.lower()
    return any(_compile_cue(cue).search(lowered) for cue in _BELIEF_TIME_CUES)


# Named past periods (#1945). Kept apart from the history cues: those also choose the lens and
# pull in invalidated facts, while this only decides whether the current value may lead.
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_DAY = r"(?:mon|tues|wednes|thurs|fri|satur|sun)day"
_SPAN = r"(?:day|night|week|weekend|month|quarter|year|decade|spring|summer|fall|autumn|winter)"
_PART = r"(?:(?:early|mid|late)[\s-]+)?"
_PAST_PERIOD_RE = re.compile(
    # "in the last year" is a window that reaches today, so "the last/past ..." does not count.
    rf"\b(?:(?<!the )(?:last|past)|previous|prior)\s+(?:{_SPAN}|{_MONTH}|{_DAY})\b"
    # "how many years ago" and "how long ago" ask for a date; they do not name a period.
    rf"|(?<!how )\b\w+\s+{_SPAN}s?\s+ago\b|(?<!how )\b(?:a\s+while|long)\s+ago\b|\byesterday\b",
    re.IGNORECASE,
)
# A bare month or weekday can also lie ahead, so it counts only with a past verb or a comparison.
_MONTH_OR_DAY_RE = re.compile(
    rf"\b(?:in|during|by|until|on)\s+{_PART}(?:{_MONTH}|{_DAY})\b(?!\s+(?:19|20)\d\d\b)",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(
    rf"\b(?:in|during|of|by|until)\s+{_PART}(?:(?:{_MONTH}|q[1-4])\s+)?((?:19|20)\d\d)\b(?!-)",
    re.IGNORECASE,
)
_CHANGE_OVER_TIME_RE = re.compile(
    r"\bchang\w*\b.{0,200}?\bover\s+(?:time|the\s+(?:\w+\s+)?(?:days|weeks|months|years))\b",
    re.IGNORECASE,
)
_COMPARISON_RE = re.compile(
    r"\b(?:than|versus|vs|compared?|differ\w*|same\s+as|as\s+(?:many|much))\b"
    r"|\b(?:has|have|had|did)\b.{0,80}?\bchanged?\b",
    re.IGNORECASE,
)
_REQUEST_PREFIX_RE = re.compile(
    r"\b(?:do|can|could|would|will)\s+you\s+(?:know|remember|recall|tell|remind|say|show)\b",
    re.IGNORECASE,
)
_FIRST_VERB_RE = re.compile(
    r"\b(?:(?P<past>(?:did|was|were|had)(?:n't)?)"
    r"|(?:do|does|is|are|have|has|would|should|can|could)(?:n't)?|am|will|won't|can't"
    r"|(?:what|how|where|who|when|which|that|it|there|he|she)'s|\w+'(?:re|ve|m|ll))\b",
    re.IGNORECASE,
)


def asks_about_past_period(text: str, *, current_year: int) -> bool:
    """True when a question is about a named past period, or compares now with one (#1945).

    The first verb decides: "how many did I have last year" counts, "how many do I have that I
    bought last year" does not. "More now than last year" counts as a comparison. Without one, an
    explicit current cue ("now", "currently") keeps the question about the present."""
    text = text.replace("’", "'")
    if _CHANGE_OVER_TIME_RE.search(text):
        return True
    named = bool(_PAST_PERIOD_RE.search(text)) or any(
        int(m.group(1)) < current_year for m in _YEAR_RE.finditer(text))
    if not named and not _MONTH_OR_DAY_RE.search(text):
        return False
    if _COMPARISON_RE.search(text):
        return True
    if any(_compile_cue(cue).search(text.lower()) for cue in _current_cues()):
        return False
    verb = _FIRST_VERB_RE.search(_REQUEST_PREFIX_RE.sub(" ", text))
    return bool(verb["past"]) if verb else named


# An explicit "now" question with a past word only in a side remark (S3.6.1 F14).
_CLAUSE_BREAK_RE = re.compile(
    r"[.?!;:,](?=\s|$)|[\n()\u2013\u2014]|\s-+\s"
    # "now before I buy more", but not "the one from before I moved"
    r"|(?:(?<=\bnow )|(?<=\btoday )|(?<=\bcurrently ))(?=before\s+(?:i|we)\b)", re.IGNORECASE)
_QUESTION_START_RE = re.compile(
    r"\W*(?:(?:and|but|so|then|ok|okay|hey|hi|please|also)\W+)*"
    r"(?:what|how|which|who|whom|whose|where|when|why|is|are|am|do|does|did|was|were|have|has|had"
    r"|can|could|will|would|should|tell|show|remind|give|list|compare)\b",
    re.IGNORECASE,
)
_STATEMENT_START_RE = re.compile(
    r"\W*(?!(?:and|or)\W+(?:before|earlier|previously|originally|formerly)\b)"
    r"(?:(?:and|but|so|because|since|as|though|although|before|earlier|previously|originally|formerly)\W+)*"
    r"(?:(?:i|we|you|he|she|it|they|that|this|there)\b"
    r"|(?:my|our|the)\b.*\b(?:is|are|was|were|had|used\s+to)\b)",
    re.IGNORECASE,
)
# "I also want to know what it was before" is worded as a statement but still asks.
_STILL_ASKS_RE = re.compile(
    r"\b(?:what|how|which|who|where|when|why|whether|want|need|know|mean|meant|wonder\w*|curious|like|interested"
    r"|tell|show|history)\b", re.IGNORECASE)
_COMPARATIVE_RE = re.compile(
    r"\b(?:more|less|fewer|higher|lower|bigger|larger|smaller|better|worse|older|newer|different|changed?)\b",
    re.IGNORECASE)


def _past_word_is_an_aside(text: str) -> bool:
    """True when a question asks for the value now and mentions the past only in a side remark.

    "What is my current count? I counted earlier" asks about now. A past word inside the question, a
    second question about the past, or a comparison keeps it about the past, as does any wording this
    cannot place."""
    text = text.replace("\u2019", "'")
    if _COMPARISON_RE.search(text):
        return False
    asks_now = False
    for clause in _CLAUSE_BREAK_RE.split(text):
        lowered = clause.lower()
        past = any(_compile_cue(cue).search(lowered) for cue in _history_cues())
        if _QUESTION_START_RE.match(clause):
            verb = _FIRST_VERB_RE.search(_REQUEST_PREFIX_RE.sub(" ", clause))
            if past or (verb and verb["past"]) or _COMPARATIVE_RE.search(clause):
                return False
            asks_now = asks_now or any(_compile_cue(cue).search(lowered) for cue in _current_cues())
        elif past and (not _STATEMENT_START_RE.match(clause) or _STILL_ASKS_RE.search(clause)):
            return False
    return asks_now


@dataclass(frozen=True)
class TemporalIntent:
    query: TemporalQuery
    include_invalidated: bool   # surface expired beliefs (history/drift)?
    as_of: str | None = None
    cue: str | None = None      # the phrase that triggered the classification (explainability)


def classify_temporal_intent(text: str) -> TemporalIntent:
    """Classify a query's temporal lens from transparent keyword cues.

    Precedence: an explicit "as of <date>" wins (world-time); else a history cue selects
    AS_KNOWN_AT + include_invalidated, unless it is only an aside to a question about now; else
    default to current-belief. Deterministic and explainable — the matched cue is returned."""
    lowered = text.lower()

    m = _AS_OF_RE.search(text)
    if m:
        lens = TemporalQuery.AS_KNOWN_AT if is_belief_time_query(text) else TemporalQuery.AS_OF_WORLD
        return TemporalIntent(lens, include_invalidated=True, as_of=m.group(1).rstrip("."), cue=m.group(0))

    for cue in _history_cues():
        if _compile_cue(cue).search(lowered):
            if _past_word_is_an_aside(text):
                break
            return TemporalIntent(TemporalQuery.AS_KNOWN_AT, include_invalidated=True, cue=cue)

    for cue in _current_cues():
        if _compile_cue(cue).search(lowered):
            return TemporalIntent(TemporalQuery.CURRENT_BELIEF, include_invalidated=False, cue=cue)

    # Default: current belief (never leak history unless asked).
    return TemporalIntent(TemporalQuery.CURRENT_BELIEF, include_invalidated=False, cue=None)


def capture_recall_temporal(text: str) -> RecallTemporalContext:
    intent = classify_temporal_intent(text)
    try:
        return RecallTemporalContext.capture(
            intent.as_of, world_only=intent.query is TemporalQuery.AS_OF_WORLD,
            knowledge_only=intent.as_of is not None and intent.query is TemporalQuery.AS_KNOWN_AT,
        )
    except InvalidTemporalCutoff:
        # A date-shaped token in free text that does not parse is not an explicit cutoff.
        return RecallTemporalContext.capture()
