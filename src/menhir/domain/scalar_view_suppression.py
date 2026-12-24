"""Provenance-linked View suppression planner (Step 7b) -- pure, offline.

Given the recall query's temporal intent and the DETERMINISTIC provenance rows linking a current
scalar_state View to the source episode of the superseded predecessor it replaced, decide which
recall candidates a current View is authorised to suppress. Every decision goes through the pure
six-gate :func:`menhir.domain.scalar_view_authority.decide_view_authority`; nothing here relaxes it.

The suppression source is provenance-linked ONLY (owner decision): a candidate may be suppressed
solely when it is the source episode of a superseded predecessor assertion whose current sibling
carries a current View for the same slot. No fuzzy text/slot matching -- a candidate with no such
provenance edge is never touched. A shared episode alone is not enough either (#568): the caller must
also have found, from the candidate's own text, that it says nothing but the replaced value.

Intent mapping is conservative: authority applies ONLY to a query with an EXPLICIT current cue that
asks for nothing but the current value. A bare query with no temporal cue is AMBIGUOUS -> advisory
(never suppresses), and so is one that also reaches for an earlier value ("is my day off now the same
as it was in March?"): the older fact is half of that answer (#1252). The two mistakes do not cost
the same. A needless advisory shows one old fact beside the current value; a wrong suppression
removes the answer. So the check below leans towards advisory.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Collection, Iterable, Mapping

from menhir.domain.scalar_view_authority import (
    AuthorityDecision,
    AuthorityOutcome,
    AuthorityQuery,
    OverlappingFact,
    QueryIntent,
    ViewCandidate,
    decide_view_authority,
)
from menhir.domain.temporal import TemporalQuery
from menhir.domain.temporal_intent import classify_temporal_intent

__all__ = ["authority_query_intent", "SuppressionDecision", "SuppressionPlan", "plan_view_suppression"]


_MONTH = (
    r"(?:january|february|march|april|may|june|july|august|september|october|november|december|"
    r"jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)"
)
#: "2000 coins" and "2000 a month" are amounts, not years.
_YEAR = r"(?:19|20)\d\d\b(?!\s+(?:an?|per|\w{3,}s)\b)"

#: "than 20", "than $900": measured against a number, not an earlier value. A year ("than 2023") or a
#: date ("than 12 March") is an earlier value. Possessive, so "30/1" cannot pass as "3".
_THAN_A_NUMBER = (
    r"\s+than\s+(?!" + _YEAR + r")(?:[$\u00a3\u20ac]\s?|(?:usd|eur|gbp)\s)?"
    r"(?:\d[\d,.]*+|(?:a\s+)?(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\w+teen|"
    r"dozen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand)\b)"
    r"(?!/|\s*" + _MONTH + r"\b)"
)

#: Phrases that hold a past-tense verb but ask for the current value.
_FRAMING = re.compile(
    r"\bi\s+was\s+(?:just\s+)?wondering\b|\bdid\s+(?:i|you)\s+(?:say|mention|tell\s+(?:you|me))\b|"
    r"\b(?:was|were)\s+(?:my|our|the)\s+latest\b"
)

#: Signs that a query with a current cue is not only about the current value. Authority-only: the
#: recall lens (`temporal_intent`) and the text classifier must not pick these up. This is a word
#: list, so it is not complete; when a phrase is in doubt, prefer the side that keeps the older fact.
_OTHER_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(re.compile(p) for p in (
    # Comparison.
    r"\b(?:same|versus|vs|unlike|still|any\s?more|equal|identical)\b",
    r"\b(?:differ|compar|increas|decreas)\w*",
    r"(?!" + _THAN_A_NUMBER + r")\s+than\b",
    r"\b(?:more|less|fewer|better|worse|higher|lower|bigger|smaller|larger|greater|longer|shorter|"
    r"heavier|lighter|faster|slower|cheaper|stronger|weaker)\b(?!" + _THAN_A_NUMBER + r")",
    # Change.
    r"\bchang(?:e|ed|es|ing)\b",
    r"\b(?:gone|went|go|going|got)\s+(?:up|down)\b",
    r"\b(?:gone|went)\s+from\b",
    r"\b(?:risen|rose|dropped|fallen|fell|gained|lost|grown|grew|shrunk|shrank|evolved|improved|worsened|"
    r"doubled|tripled|halved|switched|reduced|replaced)\b",
    r"(?<!\bi\s)(?<!\bwe\s)\bmoved\b",  # "now that I moved" only gives the reason for asking
    # The past, by tense or by time.
    r"\b(?:was|were|did|had)(?:n't)?\b",
    r"\bwhat\s+(?:i|we)\s+(?:\w+ed|paid|made|had|spent)\b",
    r"\b(?:ago|yesterday|since|original|initial|initially|prior|previous|past|back\s+then|"
    r"then\s+and\s+now|over\s+time)\b",
    r"(?<!how\s)\bold\b",
    r"\b(?:my|our|the)\s+first\b",
    r"\bwhen\s+(?:i|we)\b",
    r"\blast\s+(?:\w+day|(?:\w+\s+)?(?:night|week|weekend|month|quarter|year|decade|time|"
    r"spring|summer|fall|autumn|winter|" + _MONTH + r")s?)\b",
    r"\bin\s+the\s+(?:spring|summer|fall|autumn|winter)\b",
    r"\b(?:day|week|month|quarter|semester|year|decade)s?\s+(?:back|earlier)\b",
    r"\b(?:in|for|since|from|during|between|by|than)\s+(?:early\s+|mid\s+|late\s+)?(?:" + _MONTH + r"\b|" + _YEAR + r")",
    r"\b(?:my|our)\s+" + _MONTH + r"\b|\b" + _MONTH + r"'s\b",
    r"\b(?:until|till|up\s+to)\s+now\b",
))


def _reaches_for_another_value(query_text: str) -> bool:
    """True when the query compares, asks about change, or names an earlier time (#1252)."""
    # One space between words: the patterns hold several `\s+`, slow on a long run of whitespace.
    text = " ".join(_FRAMING.sub(" ", " ".join(query_text.lower().replace("\u2019", "'").split())).split())
    return any(pattern.search(text) for pattern in _OTHER_VALUE_PATTERNS)


def authority_query_intent(query_text: str) -> QueryIntent:
    """Map a query to the authority intent via the deterministic temporal lens (conservative).

    CURRENT_STATE only when an EXPLICIT current cue matched (now/currently/today/...) and nothing
    in the query reaches for another value; a history cue -> PREVIOUS_VALUE; an as-of world-time
    query -> COMPARISON; a bare default -> AMBIGUOUS. Every non-current intent keeps the View
    advisory (gate 1 refuses suppression).

    "Now versus then" is AMBIGUOUS, not COMPARISON: recall reads COMPARISON as "fold the value at
    the as-of date" and drops the current View when there is no date, but this question needs the
    current View and the older fact together."""
    ti = classify_temporal_intent(query_text or "")
    if ti.query is TemporalQuery.AS_KNOWN_AT:
        return QueryIntent.PREVIOUS_VALUE
    if ti.query is TemporalQuery.AS_OF_WORLD:
        return QueryIntent.COMPARISON
    if (
        ti.query is TemporalQuery.CURRENT_BELIEF
        and ti.cue is not None
        and not _reaches_for_another_value(query_text)
    ):
        return QueryIntent.CURRENT_STATE
    return QueryIntent.AMBIGUOUS


@dataclass(frozen=True)
class SuppressionDecision:
    candidate_uuid: str
    slot_attribute: str
    outcome: str   # "suppress" | "advisory"
    gate: str
    reason: str


@dataclass(frozen=True)
class SuppressionPlan:
    intent: QueryIntent
    suppressed_uuids: frozenset[str]
    decisions: tuple[SuppressionDecision, ...] = field(default_factory=tuple)

    @property
    def any_suppressed(self) -> bool:
        return bool(self.suppressed_uuids)


def _view_from_row(row: Mapping[str, Any], subject_uuid: str) -> ViewCandidate:
    return ViewCandidate(
        subject_uuid=subject_uuid,
        attribute=str(row.get("attribute") or ""),
        scope=str(row.get("scope") or ""),
        value_kind=str(row.get("value_kind") or ""),
        unit=str(row.get("unit") or ""),
        value=row.get("view_value"),
        evidence_tier=row.get("evidence_tier"),
        view_current=bool(row.get("view_current")),
        is_sole_current=bool(row.get("is_sole_current")),
        valid_at=row.get("view_valid_at"),
    )


def _fact_from_row(row: Mapping[str, Any], subject_uuid: str) -> OverlappingFact:
    return OverlappingFact(
        subject_uuid=subject_uuid,
        attribute=str(row.get("attribute") or ""),
        scope=str(row.get("scope") or ""),
        value=row.get("stale_value"),
        valid_at=row.get("stale_valid_at"),
    )


def plan_view_suppression(
    query_text: str,
    provenance_rows: Iterable[Mapping[str, Any]],
    candidate_uuids: Iterable[str],
    *,
    query_subjects: Collection[str] = (),
) -> SuppressionPlan:
    """Decide which candidate uuids a current View may suppress. Pure; never raises.

    ``provenance_rows`` each describe one superseded predecessor: {candidate_uuid (its source
    episode), subject_uuid, attribute, scope, value_kind, unit, view_value, view_valid_at,
    evidence_tier, view_current, is_sole_current, stale_value, stale_valid_at,
    is_replaced_value_memory}. Only rows whose ``candidate_uuid`` is actually present in
    ``candidate_uuids`` are considered. A row not marked ``is_replaced_value_memory`` stays advisory.

    ``query_subjects`` are the subjects the question is about, resolved without these rows (#1253).
    When it is empty the question does not say, and the subject gate accepts the row's own subject.
    """
    intent = authority_query_intent(query_text)
    present = {str(u) for u in candidate_uuids}

    suppressed: set[str] = set()
    decisions: list[SuppressionDecision] = []
    for row in provenance_rows:
        cand = str(row.get("candidate_uuid") or "")
        if not cand or cand not in present:
            continue
        subject_uuid = str(row.get("subject_uuid") or "")
        asked = subject_uuid if not query_subjects or subject_uuid in query_subjects else min(query_subjects)
        q = AuthorityQuery(intent=intent, subject_uuid=asked)
        view = _view_from_row(row, subject_uuid)
        fact = _fact_from_row(row, subject_uuid)
        d = decide_view_authority(q, view, fact)
        if d.suppress and row.get("is_replaced_value_memory") is not True:
            d = AuthorityDecision(
                AuthorityOutcome.ADVISORY, "candidate",
                "the memory is not shown to be about the replaced value")
        decisions.append(SuppressionDecision(
            candidate_uuid=cand, slot_attribute=view.attribute,
            outcome=d.outcome.value, gate=d.gate, reason=d.reason,
        ))
        if d.suppress:
            suppressed.add(cand)

    return SuppressionPlan(
        intent=intent, suppressed_uuids=frozenset(suppressed), decisions=tuple(decisions),
    )
