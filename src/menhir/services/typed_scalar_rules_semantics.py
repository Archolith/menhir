"""Absolute-semantics classification and hedged-value abstention.

Part of menhir.services.typed_scalar_rules; re-exported by that facade.
"""

from __future__ import annotations

import re
from typing import Any

from menhir.domain.assertion_operations import (
    APPROXIMATE_OPERATION,
    adjusts_value,
    sets_value,
)
from menhir.domain.typed_assertion import validate_value
from menhir.services.typed_scalar_rules_temporal import (
    _FUTURE_REL_RE,
    _SRC_ISO_RE,
    _SRC_MONTH_DAY_YEAR_RE,
)


# ------------------------------------------------------- (3) binding + persistence + rebuild (C.4.3)
#
# A committed `TypedScalarDecision` is still UNBOUND: its representative proposal carries the raw
# `subject_text` the model extracted, not a resolved entity. Binding happens POST-FINALIZATION —
# after Graphiti has correlated/merged the episode's entities — so we bind against the SURVIVING
# entities linked to the episode, never a pre-merge guess. The rule is fail-closed: a UNIQUE
# name match is authority (persist a fully-bound assertion that can materialize a View); ZERO or
# MULTIPLE matches abstain from authority (persist an ADVISORY event-log entry with a sentinel
# subject the store flags `binding_pending`, so NO display-text-keyed View is ever built — that
# would recreate exactly the lexical sidecar this design rejected).

#: advisory (unbindable) assertions carry a deterministic, per-source-claim sentinel subject_uuid.
#: It (a) satisfies TypedAssertion's non-blank identity rule, (b) can never collide with a real
#: Graphiti Entity uuid, so the repository's write-time `Entity IS NULL` check sets
#: `binding_pending=true` and the fold (materializable_only) never turns it into a UUID-keyed View,
#: and (c) is source_key-stable, so re-perceiving the same unbindable claim lands on the SAME head
#: rather than forking a duplicate. A later orphan-rebind pass (C.4.4) resolves it to a survivor.
_ADVISORY_UUID_PREFIX = "unbound:"


def advisory_subject_uuid(source_key: str) -> str:
    """Deterministic sentinel subject_uuid for an assertion that could not be uniquely bound."""
    return f"{_ADVISORY_UUID_PREFIX}{source_key}"




#: correction cues (lowercase), matched span-locally against the grounded stated_span ONLY (never the
#: wider episode), so a conversational "actually" elsewhere never grants correction authority. Kept to
#: UNAMBIGUOUS phrases -- a false correction grants unearned authority, whereas a missed one merely
#: leaves the tie AMBIGUOUS_ANCHOR (safe), so precision beats recall here. `_CORRECTION_NOT_RE` matches
#: the "not X, Y" shape (e.g. "not 180, 182") without the false positives of a bare "not" substring.
_CORRECTION_CUES: tuple[str, ...] = (
    "actually,", "actually ", "correction:", "i meant", "meant to say", "i was wrong",
    "let me correct", "to correct that", "i misspoke",
)
_CORRECTION_NOT_RE = re.compile(r"\bnot\s+\S+\s*,")


def classify_absolute_semantics(stated_span: str, operation: str = "absolute") -> str:
    """DETERMINISTICALLY classify an absolute's framing from its grounded source span -- 'correction'
    when the span itself carries an explicit correction cue, else 'ordinary'. Pure code (NOT an LLM
    output), a function of the span alone, so all k samples of one claim classify identically and the
    modifier can stay OUT of assertion identity. Only `absolute` operations can be corrections; deltas
    and expires are always 'ordinary'. Conservative on purpose: a missed correction merely leaves the
    tie AMBIGUOUS_ANCHOR (safe), whereas a false correction would grant unearned authority."""
    if not sets_value(operation):
        return "ordinary"
    span = (stated_span or "").strip().lower()
    if not span:
        return "ordinary"
    if any(cue in span for cue in _CORRECTION_CUES) or _CORRECTION_NOT_RE.search(span):
        return "correction"
    return "ordinary"


# --- hedged-value abstention (span-local admission validation) -------------------------------------
# The unanimous k-sample gate is necessary but NOT sufficient: on an UNDERDETERMINED statement the 3
# samples can agree on the SAME over-confident exact value ("about 30 or 40 coins" -> all say 30), so the
# gate admits it. This deterministic post-extraction check drops an EXACT value-bearing proposal whose
# grounded span states an underdetermined value, so it fails closed to abstention. Span-local (matched
# ONLY against the value's own stated_span, never the wider episode), so "or" elsewhere in the sentence
# never governs, and all k samples of one claim decide identically.
#: discrete alternatives -- "30 or 40" is one-of-several, NEVER a definite value or a real interval.
_AMBIG_DISCRETE_RE = re.compile(r"\b(?:or|either)\b", re.I)
#: approximation / vagueness -- an exact value would be over-confident ("about 30", "a few", "~7:30").
_AMBIG_APPROX_RE = re.compile(
    r"\b(?:about|around|roughly|approx(?:imately)?|maybe|possibly|perhaps|sometimes|"
    r"several|a\s+few|a\s+couple|or\s+so)\b|~|-ish\b", re.I)
#: ``around`` is also part of a non-quantifying discourse/temporal idiom ("the next time around").
#: Remove only that grammatical use before hedge detection. All other uses remain conservative and
#: fail closed, including open-world quantities such as "around a year" or "around a kilogram".
_NON_QUANTIFYING_AROUND_RE = re.compile(
    r"\b(?:(?:this|that|another|next|last|each|every|first|second|third)\s+time|"
    r"the\s+(?:first|second|third|next|last)\s+time)\s+around\b",
    re.I,
)
#: interval framing -- an interval was stated; a [lo,hi] RANGE value captures it, an EXACT value does not
#: (also forces abstention for kinds with no range support, e.g. "between 7:00 and 7:30" clock_time).
_AMBIG_RANGE_RE = re.compile(r"\bbetween\b|\bfrom\b.*\bto\b|\d\s*(?:-|–|—|to)\s*\d", re.I)
#: approximation cues added for #519; they count only with personal_memory_scalar_approximate_enabled,
#: and only to relabel a single number as `approximate` (they never add a drop).
_AMBIG_APPROX_EXTRA_RE = re.compile(r"\b(?:close\s+to|nearly|almost|i\s+think)\b", re.I)
#: the part of _AMBIG_APPROX_RE that is tentative, contextual or vague rather than an approximation of
#: one number ("maybe 30", "5 miles, sometimes 6", "a few"): it always drops, flag on or off.
_AMBIG_TENTATIVE_RE = re.compile(
    r"\b(?:maybe|possibly|perhaps|sometimes|several|a\s+few|a\s+couple)\b", re.I)

# Activity totals are intentionally admitted from the typed scalar path, but only when the source
# actually reports a completed/current total.  The LLM can still emit an otherwise well-formed row
# for a modal or one-off activity clause, so these checks run after span grounding and before the
# proposal can vote.  They are deliberately structural (not a verb/benchmark registry): ``times``
# identifies an activity-count expression while ``_count`` identifies the requested activity lane.
_ACTIVITY_COUNT_ATTRIBUTE_RE = re.compile(r"_count$")
_ACTIVITY_TOTAL_TOKEN_RE = re.compile(r"\b(?:times|once|twice|thrice)\b", re.I)
_ACTIVITY_MODAL_RE = re.compile(
    r"\b(?:if|unless|maybe|perhaps|possibly|might|could|would|should|will|shall|can(?!-)|"
    r"cannot|must(?!-)|"
    r"want(?:s|ed)?\s+to|plan(?:s|ned|ning)?\s+to|hope(?:s|d|ing)?\s+to|"
    r"expect(?:s|ed)?\s+to|going\s+to|gonna)\b",
    re.I,
)
#: grammatical negation of a happening ("I didn't go", "I never visited", "I haven't been").
_OCCURRENCE_NEGATED_RE = re.compile(
    r"\b(?:didn['’]t|did\s+not|never|haven['’]t|have\s+not|hasn['’]t|has\s+not|not)\b", re.I,
)
_ACTIVITY_EXACT_COUNT_CUE_RE = re.compile(
    r"\b(?:\d+(?:\.\d+)?|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|"
    r"twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|"
    r"thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|dozen|"
    r"once|twice|thrice)\b",
    re.I,
)
_ACTIVITY_PRESENT_PERFECT_RE = re.compile(
    r"(?:\b(?:i|we|you|they|he|she|it)\s+(?:have|has)\b|"
    r"\b(?:i|we|you|they|he|she|it)['’](?:ve|s)\b)", re.I,
)
# A prepositional event window such as ``once at the concert`` or ``six times during the trip``.
# This is intentionally generic; the surrounding ``_count`` + activity-total shape supplies the
# semantic context without a brittle list of activity verbs or event names.
_ACTIVITY_EVENT_BOUND_RE = re.compile(
    r"\b(?:at|during|on)\s+(?:the|a|an)\s+\w+(?:\s+\w+){0,3}\b", re.I,
)


def _activity_source_context(content: str, span_start: int, span_end: int) -> str:
    """Return the grounded clause prefix, including a controlling prefix but no trailing clause."""
    text = content or ""
    left_candidates = [text.rfind(mark, 0, span_start) for mark in ".?!;,:\n"]
    left = max(left_candidates, default=-1) + 1
    return text[left:span_end].strip()


#: unit 3a.9 (counting extraction v2): words of the clause prefix / grounded span, hyphen- and
#: apostrophe-joined parts kept whole ("can't", "must-see").
_V2_WORD_RE = re.compile(r"[^\W\d_]+(?:['’-][^\W\d_]+)*", re.UNICODE)
_V2_NEGATOR_WORDS = frozenset({"not", "never", "cannot"})
_V2_MODAL_WORDS = frozenset({
    "if", "unless", "maybe", "perhaps", "possibly", "might", "could", "would", "should", "will",
    "shall", "can", "must", "gonna"})
#: veto only when followed by "to" ("going to", "want to", "plan to", "hope to", "expect to").
_V2_INTENT_WORDS = frozenset({
    "want", "wants", "wanted", "plan", "plans", "planned", "planning", "hope", "hopes", "hoped",
    "hoping", "expect", "expects", "expected", "going"})
#: adverbs that do not count toward the 3-word window before the span.
_V2_SKIP_WORDS = frozenset({
    "really", "actually", "even", "ever", "yet", "still", "finally", "just", "also", "already",
    "again", "now", "then", "quite", "truly", "totally", "definitely", "probably", "certainly",
    "always"})
#: words that may sit between a negator/modal and the happening verb without breaking its scope.
_V2_LINK_WORDS = frozenset({
    "i", "we", "you", "he", "she", "they", "it", "i'm", "i've", "i'd", "we're", "we've", "we'd",
    "you're", "you've", "they're", "they've", "he's", "she's", "it's", "to",
    "do", "does", "did", "have", "has", "had", "am", "is", "are", "was", "were", "be", "been",
    "being"})


def _v2_is_veto(word: str, following: str) -> bool:
    if word in _V2_NEGATOR_WORDS or word in _V2_MODAL_WORDS:
        return True
    if word.endswith(("n't", "n’t", "'ll", "’ll")):
        return True
    if word in _V2_INTENT_WORDS and following == "to":
        return True
    base = re.split(r"['’]", word)[0]
    return base != word and base in _V2_MODAL_WORDS  # would've, could've, should've


def _v2_is_transparent(word: str, following: str) -> bool:
    return word in _V2_SKIP_WORDS or word in _V2_LINK_WORDS or _v2_is_veto(word, following)


def _occurrence_vetoed_v2(content: str, span_start: int, span_end: int) -> bool:
    """Counting extraction v2: True when negation/modal/future wording GOVERNS the happening verb.

    A veto word counts only when it lies inside the grounded span before its first content word, or
    within the 3 words (adverbs like really/actually/even/ever/yet/still not counted) immediately
    before the span with only pronouns/auxiliaries/adverbs between it and the span. A bare
    not/can/will elsewhere in the clause ("I can't believe I finally visited", "Will and I went",
    "Not only did I finish") does not veto. Relative-future phrases ("next week") stay clause-wide.
    """
    prefix = _activity_source_context(content, span_start, span_start)
    inside = content[span_start:span_end]
    if _FUTURE_REL_RE.search(f"{prefix} {inside}"):
        return True
    # Curly apostrophes are folded so link words matching either spelling behave the same.
    before = [w.lower().replace("\u2019", "'") for w in _V2_WORD_RE.findall(prefix)]
    within = [w.lower().replace("\u2019", "'") for w in _V2_WORD_RE.findall(inside)]
    words = before + within
    for i in range(len(before), len(words)):
        nxt = words[i + 1] if i + 1 < len(words) else ""
        if _v2_is_veto(words[i], nxt):
            return True
        if not _v2_is_transparent(words[i], nxt):
            break
    counted = 0
    for i in range(len(before) - 1, -1, -1):
        word = words[i]
        if word in _V2_SKIP_WORDS:
            continue
        counted += 1
        if counted > 3:
            break
        nxt = words[i + 1] if i + 1 < len(words) else ""
        if _v2_is_veto(word, nxt):
            if all(_v2_is_transparent(words[j], words[j + 1] if j + 1 < len(words) else "")
                   for j in range(i + 1, len(before))):
                return True
            break
        if not _v2_is_transparent(word, nxt):
            break
    return False


def _activity_clause_context(content: str, span_start: int, span_end: int) -> str:
    """Return the punctuation-bounded clause containing the grounded span.

    This wider context is used only for activity tokens and event-window cues. Modal detection stays
    on ``_activity_source_context`` so a trailing independent clause cannot veto the grounded claim.
    """
    text = content or ""
    left_candidates = [text.rfind(mark, 0, span_start) for mark in ".?!;,:\n"]
    left = max(left_candidates, default=-1) + 1
    right_candidates = [text.find(mark, span_end) for mark in ".?!;,:\n"]
    right_candidates = [i for i in right_candidates if i >= 0]
    right = min(right_candidates, default=len(text))
    return text[left:right].strip()


def _activity_scalar_admission_reason(
    *, attribute: str, value_kind: str, operation: str, source_context: str,
    event_context: str | None = None,
) -> str | None:
    """Reject unsafe activity-count absolutes while leaving ordinary counts untouched.

    The source context is already grounded to the proposal's clause.  Present-perfect totals (the
    normal ``I've worn ... six times`` form) remain valid unless an explicit event window is present.
    A simple-past ``once`` or event-window occurrence is not promoted to a cumulative scalar, and
    modal/conditional totals fail closed.
    """
    if (
        not (sets_value(operation) or adjusts_value(operation))
        or value_kind != "count"
        or not _ACTIVITY_COUNT_ATTRIBUTE_RE.search(attribute or "")
    ):
        return None
    context = (source_context or "").strip()
    modal = _ACTIVITY_MODAL_RE.search(context)
    count_cue = _ACTIVITY_EXACT_COUNT_CUE_RE.search(context)
    if modal is not None and count_cue is not None and modal.start() < count_cue.start():
        return "activity_modal_or_hypothetical"
    if not sets_value(operation):
        return None
    activity_context = (event_context or context).strip()
    if not _ACTIVITY_TOTAL_TOKEN_RE.search(activity_context):
        return None  # ordinary scalar counts ("I have 3 books") are unaffected by occurrence checks
    # A present-perfect clause reports a current cumulative total even when the total is one.  If
    # there is an explicit event window, it is not a durable total even when expressed in the
    # present perfect (the window/epoch slot identity is not available here). If there is no perfect
    # auxiliary, ``once`` or an event window describes an occurrence, not a durable total. The
    # temporal resolver independently handles ``yesterday``/other past-only clauses; this guard
    # covers dateless/event-bounded simple past wording.
    if _ACTIVITY_EVENT_BOUND_RE.search(activity_context):
        return "activity_event_bounded_occurrence"
    if not _ACTIVITY_PRESENT_PERFECT_RE.search(context):
        if re.search(
            r"\bonce\b|\bone\s+time\b|\ba\s+single\s+time\b|\b1\s+times?\b",
            activity_context,
            re.I,
        ):
            return "activity_single_occurrence"
    return None


def is_ambiguous_exact(stated_span: str, value: Any, operation: str) -> bool:
    """True when the grounded span states an UNDERDETERMINED value that must not become an exact scalar
    View, so the proposal is dropped (-> abstention). Deterministic + span-local. A genuine ``[lo, hi]``
    RANGE value is exempt from the approximation/interval signals (the range already expresses the
    uncertainty); DISCRETE alternatives ("30 or 40") are rejected even when formatted as a range, because
    they are not a real interval. Only current value-bearing operations (absolute/delta) are checked --
    an expire carries the OLD value as provenance only. Conservative: a missed hedge merely admits a
    value the unanimous gate already vetted; a false reject would silently drop a good value, so the
    signals are word-boundary and span-local to avoid firing on ordinary prose."""
    if not (sets_value(operation) or adjusts_value(operation)):
        return False
    return bool(_hedge_signals(stated_span, value))


def _hedge_signals(stated_span: str, value: Any, *, extra_cues: bool = False) -> frozenset[str]:
    """Which hedges the grounded span carries: ``discrete`` ("30 or 40"), ``range`` (an interval
    stated for a non-range value), ``approx`` (an approximation or vagueness cue) and ``tentative``
    (the "maybe"/"sometimes"/"a few" part of ``approx``, never relabelled). Empty when the
    span states a definite value. ``extra_cues`` adds the #519 cues ("close to", "nearly", "almost",
    "I think") to ``approx``; off, the result is exactly what ``is_ambiguous_exact`` always used."""
    span = (stated_span or "").strip()
    if not span:
        return frozenset()
    signals: set[str] = set()
    if _AMBIG_DISCRETE_RE.search(span):
        signals.add("discrete")
    if not isinstance(value, (list, tuple)):
        # A calendar date is never a VALUE range; strip explicit dates first so an ISO date
        # ("2026-03-04") or "Month D, YYYY" does not trip the numeric-range detector via its internal
        # digit-dash-digit ("03-04"). Dates are handled by the temporal resolver, not hedged-abstention.
        span_no_date = _SRC_ISO_RE.sub(" ", _SRC_MONTH_DAY_YEAR_RE.sub(" ", span))
        span_for_approx = _NON_QUANTIFYING_AROUND_RE.sub(" ", span_no_date)
        if _AMBIG_APPROX_RE.search(span_for_approx) or (
                extra_cues and _AMBIG_APPROX_EXTRA_RE.search(span_for_approx)):
            signals.add("approx")
        if _AMBIG_TENTATIVE_RE.search(span_for_approx):
            signals.add("tentative")  # always alongside "approx": the drop decision is unchanged
        if _AMBIG_RANGE_RE.search(span_no_date):
            signals.add("range")
    return frozenset(signals)


def _approximate_relabel(stated_span: str, value: Any, operation: str, value_kind: str) -> bool:
    """True when a stated ABSOLUTE is hedged only by an approximation cue and is one finite number of
    a numeric kind, so it is kept as `approximate` rather than dropped. Alternatives, ranges, deltas,
    non-numeric kinds and a fractional count all stay with `is_ambiguous_exact`. Pure."""
    if not sets_value(operation):
        return False
    if _hedge_signals(stated_span, value, extra_cues=True) != {"approx"}:
        return False
    try:
        validate_value(value_kind, APPROXIMATE_OPERATION, value)
    except (ValueError, OverflowError):
        return False
    return True
