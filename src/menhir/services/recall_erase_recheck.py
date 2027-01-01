"""Recheck what recall read early, just before the response is built (ADR 0028).

Recall reads observations and scalar Views near the start and answers seconds later. An erase that
begins in between must not see their text served, so their ids are checked once more at the end.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from typing import Any, Protocol

from menhir.domain.recall import ScalarAuthorityVerdict
from menhir.domain.retrieval_tuning import CandidateSource

logger = logging.getLogger(__name__)

_RECHECKED_SOURCES = (CandidateSource.OBSERVATION, CandidateSource.SCALAR_AUTHORITY)


class _ReadableIds(Protocol):
    def readable_ids(self, ids: list[str]) -> set[str]: ...


def _verdict_ids(verdict: ScalarAuthorityVerdict) -> set[str]:
    """Every id whose text a verdict carries; its subject when it names no other."""
    ids = {c.assertion_id for c in verdict.contributors}
    ids |= {n.assertion_id for n in verdict.newer_approximate}
    if verdict.view_uuid:
        ids.add(verdict.view_uuid)
    return ids or {verdict.subject_uuid}


async def drop_erased_since_read(
    graph_adapter: _ReadableIds,
    candidate_inputs: list[dict[str, Any]],
    authority_layer: list[ScalarAuthorityVerdict],
) -> set[str]:
    """Remove observations, Views and verdicts an erase covers now, in place; return dropped ids.

    Only rows the observation, authority and history lanes added are checked; ordinary memories are
    read under the erase check later in the recall. A failed check drops every row it asked about.
    """
    observed = {str(c["uuid"]) for c in candidate_inputs if c.get("source") in _RECHECKED_SOURCES}
    wanted: set[str] = observed.union(*(_verdict_ids(v) for v in authority_layer))
    if not wanted:
        return set()
    try:
        readable = await asyncio.to_thread(graph_adapter.readable_ids, sorted(wanted))
    except Exception as exc:  # noqa: BLE001 - recall still answers, without the unchecked text
        logger.error("Recall erase recheck failed, dropping %d rows: %s", len(wanted), type(exc).__name__)
        readable = set()
    dropped = observed - readable
    candidate_inputs[:] = [c for c in candidate_inputs if str(c["uuid"]) not in dropped]
    authority_layer[:] = [v for v in authority_layer if _verdict_ids(v) <= readable]
    return dropped


def without_ids(rows: Iterable[Any], dropped: set[str]) -> list[Any]:
    """``rows`` (anything with a ``uuid``) minus the dropped ones."""
    return [row for row in rows if row.uuid not in dropped]
