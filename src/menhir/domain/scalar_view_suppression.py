"""Provenance-linked View suppression planner (Step 7b) -- pure, offline.

Given a recall query's temporal intent, an independently verified subject and slot, and
independently verified exact predecessor rows, decide which candidates a current scalar_state
View may suppress. Every decision goes through the pure
six-gate :func:`menhir.domain.scalar_view_authority.decide_view_authority`; nothing here relaxes it.

The suppression source is provenance-linked ONLY (owner decision): a candidate may be suppressed
solely when it is itself the superseded predecessor whose current sibling carries a current
View for the same slot. An episode merely mentioning the candidate does not establish that
identity. Ordinary recall does not currently carry either proof and does not invoke this planner.

Intent mapping is conservative: authority applies ONLY to a query with an EXPLICIT current cue.
A bare query with no temporal cue is AMBIGUOUS -> advisory (never suppresses).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping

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

__all__ = [
    "authority_query_intent", "SuppressionDecision", "SuppressionPlan",
    "SuppressionTarget", "plan_view_suppression",
]


@dataclass(frozen=True)
class SuppressionTarget:
    """Independently resolved query subject and exact slot, never derived from a backend row."""

    subject_uuid: str
    slot: tuple[str, str, str, str]


def authority_query_intent(query_text: str) -> QueryIntent:
    """Map a query to the authority intent via the deterministic temporal lens (conservative).

    CURRENT_STATE only when an EXPLICIT current cue matched (now/currently/today/...); a history
    cue -> PREVIOUS_VALUE; an as-of world-time query -> COMPARISON; a bare default -> AMBIGUOUS.
    Every non-current intent keeps the View advisory (gate 1 refuses suppression)."""
    ti = classify_temporal_intent(query_text or "")
    if ti.query is TemporalQuery.AS_KNOWN_AT:
        return QueryIntent.PREVIOUS_VALUE
    if ti.query is TemporalQuery.AS_OF_WORLD:
        return QueryIntent.COMPARISON
    if ti.query is TemporalQuery.CURRENT_BELIEF and ti.cue is not None:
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
    target: SuppressionTarget | None = None,
) -> SuppressionPlan:
    """Decide which candidate uuids a current View may suppress, without side effects.

    Caller must verify each candidate is itself the exact predecessor (not only co-mentioned)
    before passing its row. Only rows for present candidates are considered. A missing query
    target stays advisory; a provenance row or raw query text cannot establish query identity.
    """
    intent = authority_query_intent(query_text)
    q = AuthorityQuery(intent=intent, subject_uuid=target.subject_uuid if target else None)
    present = {str(u) for u in candidate_uuids}

    suppressed: set[str] = set()
    advisory: set[str] = set()
    decisions: list[SuppressionDecision] = []
    for row in provenance_rows:
        cand = str(row.get("candidate_uuid") or "")
        if not cand or cand not in present:
            continue
        subject_uuid = str(row.get("subject_uuid") or "")
        view = _view_from_row(row, subject_uuid)
        fact = _fact_from_row(row, subject_uuid)
        d = decide_view_authority(q, view, fact)
        if d.suppress and target and (view.attribute, view.scope, view.value_kind, view.unit) != target.slot:
            d = AuthorityDecision(AuthorityOutcome.ADVISORY, "slot", "row does not match the verified query slot")
        decisions.append(SuppressionDecision(
            candidate_uuid=cand, slot_attribute=view.attribute,
            outcome=d.outcome.value, gate=d.gate, reason=d.reason,
        ))
        (suppressed if d.suppress else advisory).add(cand)

    # A memory implicated in a non-suppressible row must remain visible, even if it
    # also has one matching predecessor. Do not hide the whole, potentially multi-slot candidate.
    return SuppressionPlan(
        intent=intent,
        suppressed_uuids=frozenset(suppressed - advisory),
        decisions=tuple(
            replace(d, outcome="advisory", gate="overlap", reason="candidate has another advisory row")
            if d.candidate_uuid in advisory and d.outcome == "suppress" else d
            for d in decisions
        ),
    )
