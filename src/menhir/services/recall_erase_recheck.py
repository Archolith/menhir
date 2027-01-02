"""Recheck what recall read early, just before the response is built (ADR 0028).

Recall reads source episodes, observations and scalar Views near the start and answers seconds
later. An erase that begins in between must not see their text served, so their ids are checked
once more at the end.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping
from typing import Any, Protocol

from menhir.domain.recall import ScalarAuthorityVerdict, SourceMemory
from menhir.domain.retrieval_tuning import CandidateSource
from menhir.services.recall_pipeline_core import _verdict_candidate_uuid

logger = logging.getLogger(__name__)

_RECHECKED_SOURCES = (CandidateSource.OBSERVATION, CandidateSource.SCALAR_AUTHORITY)


class _ReadableIds(Protocol):
    def readable_ids(self, ids: list[str], *, since: Mapping[str, int] | None) -> set[str]: ...

    def namespace_erasure_epochs(self) -> list[tuple[str, int]]: ...


async def erasure_epochs_before_read(graph_adapter: _ReadableIds) -> dict[str, int]:
    """The erase epochs to recheck against; empty when unreadable, which never lets text through.

    A namespace missing here counts as never erased, so the recheck then drops early-read rows of
    any namespace that has been.
    """
    try:
        return dict(await asyncio.to_thread(graph_adapter.namespace_erasure_epochs))
    except Exception as exc:  # noqa: BLE001 - recall still answers, without the unchecked text
        logger.error("Recall could not read the erase epochs: %s", type(exc).__name__)
        return {}


async def _readable_or_none(
    graph_adapter: _ReadableIds, wanted: set[str], since: Mapping[str, int]
) -> set[str]:
    """The readable ids among ``wanted``; none of them when the check fails."""
    try:
        return await asyncio.to_thread(graph_adapter.readable_ids, sorted(wanted), since=since)
    except Exception as exc:  # noqa: BLE001 - recall still answers, without the unchecked text
        logger.error("Recall erase recheck failed, dropping %d rows: %s", len(wanted), type(exc).__name__)
        return set()


async def readable_source_memories(
    graph_adapter: _ReadableIds,
    section: tuple[SourceMemory, ...] | None,
    *,
    since: Mapping[str, int],
) -> tuple[SourceMemory, ...] | None:
    """The source-memory section minus episodes an erase has covered since ``since`` was read."""
    if not section:
        return section
    readable = await _readable_or_none(graph_adapter, {m.uuid for m in section}, since)
    return tuple(m for m in section if m.uuid in readable)


def _verdict_ids(verdict: ScalarAuthorityVerdict, computed_from: Iterable[str]) -> set[str]:
    """Every id whose text a verdict carries; its subject only when nothing else is known."""
    ids = {*computed_from, *(c.assertion_id for c in verdict.contributors)}
    ids |= {n.assertion_id for n in verdict.newer_approximate}
    ids.add(verdict.view_uuid or "")
    ids.discard("")  # a history entry may not name its assertion; its View stands for it
    return ids or {verdict.subject_uuid}


async def drop_erased_since_read(
    graph_adapter: _ReadableIds,
    candidate_inputs: list[dict[str, Any]],
    authority_layer: list[ScalarAuthorityVerdict],
    *,
    since: Mapping[str, int],
    computed_from: Mapping[str, Iterable[str]],
) -> set[str]:
    """Remove observations, Views and verdicts an erase has covered, in place; return dropped ids.

    ``since`` is the erase epochs from before the lanes read. ``computed_from`` names the
    assertions behind each as-of or expiry row: its own id is made up, so the graph has no such
    row to check. A row and its verdict state one thing, so either being covered drops both.

    Only rows the observation, authority and history lanes added are checked; ordinary memories are
    read under the erase check later in the recall. A failed check drops every row it asked about.
    """
    row_ids = {
        str(c["uuid"]): set(computed_from.get(str(c["uuid"]), (str(c["uuid"]),)))
        for c in candidate_inputs if c.get("source") in _RECHECKED_SOURCES
    }
    checks: list[tuple[ScalarAuthorityVerdict, str | None, set[str]]] = []
    for verdict in authority_layer:
        row = _verdict_candidate_uuid(verdict, set(computed_from))
        checks.append((verdict, row, _verdict_ids(verdict, computed_from.get(row or "", ()))))
    wanted: set[str] = set().union(*row_ids.values(), *(ids for _v, _row, ids in checks))
    if not wanted:
        return set()
    readable = await _readable_or_none(graph_adapter, wanted, since)
    dropped = {uuid for uuid, ids in row_ids.items() if not ids <= readable}
    dropped |= {row for _v, row, ids in checks if row and not ids <= readable}
    candidate_inputs[:] = [c for c in candidate_inputs if str(c["uuid"]) not in dropped]
    authority_layer[:] = [v for v, row, ids in checks if ids <= readable and row not in dropped]
    return dropped


def without_ids(rows: Iterable[Any], dropped: set[str]) -> list[Any]:
    """``rows`` (anything with a ``uuid``) minus the dropped ones."""
    return [row for row in rows if row.uuid not in dropped]
