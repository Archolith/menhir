"""Freshness gate for scalar authority verdicts (#168).

A current or expired verdict leads the answer with the fold's value. Once a slot has a stated
absolute, occurrences in that slot never move it (``scalar_state_fold``), so "just finished my 5th
project" leaves a View of 4 in place. When the recall's observation hits hold a newer occurrence in
the verdict's own slot, the verdict is shown but does not lead.

Only the exact slot counts here. Any newer assertion in another slot of the same subject would be
too broad: the subject is usually the user, so "I have 22 books" would demote a coin count
(E2E-17). Related other slots (bike_purchase_count against owned_bike_count) are the stale-lead
check's job (``menhir.domain.stale_lead``, counts only), which runs after this gate. Times are the
assertions' ``valid_at``; a missing or unparseable time never demotes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Iterable

from menhir.domain.assertion_operations import demotes_newer_view
from menhir.domain.temporal import parse_iso8601

Slot = tuple[str, str, str, str, str]  # subject_uuid, attribute, scope, value_kind, unit


@dataclass(frozen=True)
class ObservationTime:
    """One observation hit as the freshness gate sees it."""

    assertion_id: str
    slot: Slot
    operation: str
    valid_at: str | None


def effective_evidence_time(valid_at: object, before: datetime) -> datetime | None:
    """An actual effective stamp by the cutoff. Never substitute the query clock for a row."""
    if isinstance(valid_at, str) and len(valid_at.partition("[")[0].strip()) <= 10:
        return None  # A date or blank value is not a stored assertion instant.
    if not isinstance(valid_at, (str, datetime)):
        return None
    stamp = parse_iso8601(valid_at)
    return stamp if stamp is not None and stamp <= before else None


def newer_unfolded_evidence(
    slot: Slot,
    verdict_valid_at: str | None,
    observations: Iterable[ObservationTime],
    *,
    before: datetime,
) -> tuple[str, ...]:
    """Ids of same-slot evidence effective after the verdict and by the world-time cutoff."""
    verdict_time = effective_evidence_time(verdict_valid_at, before)
    if verdict_time is None:
        return ()
    stale_by: list[str] = []
    for obs in observations:
        if obs.slot != slot or not demotes_newer_view(obs.operation):
            continue
        obs_time = effective_evidence_time(obs.valid_at, before)
        if obs_time is None or obs_time <= verdict_time:
            continue
        stale_by.append(obs.assertion_id)
    return tuple(stale_by)
