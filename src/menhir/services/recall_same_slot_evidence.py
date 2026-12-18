"""Read proof for same-slot evidence that could demote a scalar verdict."""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Callable
from datetime import datetime

from menhir.domain.assertion_operations import demotes_newer_view
from menhir.domain.scalar_view_freshness import (
    ObservationTime, Slot, effective_evidence_time, newer_unfolded_evidence,
)

logger = logging.getLogger(__name__)


class SameSlotEvidence:
    """Lazily verify one surfaced observation page, without changing other recall lanes."""

    def __init__(
        self, *, observations: list[ObservationTime], hits: list[dict[str, object]],
        before: datetime, verify: Callable[[list[dict[str, object]]], set[str]],
    ) -> None:
        self._observations = observations
        self._hits = hits
        self._before = before
        self._verify = verify
        self._attempted = False
        self._verified: set[str] | None = None

    async def newer(self, slot: Slot, valid_at: str | None) -> tuple[str, ...] | None:
        """Identities with proof, or None if a plausible newer hit could not be checked."""
        candidates = newer_unfolded_evidence(slot, valid_at, self._observations, before=self._before)
        if not candidates:
            return ()
        if not self._attempted:
            self._attempted = True
            eligible = {
                obs.assertion_id for obs in self._observations
                if demotes_newer_view(obs.operation)
                and effective_evidence_time(obs.valid_at, self._before) is not None
            }
            matching = [
                (aid, hit) for hit in self._hits
                if isinstance((aid := hit.get("assertion_id")), str) and aid in eligible
            ]
            counts = Counter(aid for aid, _ in matching)
            # One ID cannot establish two different slot snapshots in the same page.
            to_verify = [hit for aid, hit in matching if counts[aid] == 1]
            try:
                self._verified = await asyncio.to_thread(self._verify, to_verify) if to_verify else set()
            except Exception:
                logger.warning("Same-slot freshness source check unavailable; verdict advisory")
        if self._verified is None:
            return None
        return tuple(aid for aid in candidates if aid in self._verified)
