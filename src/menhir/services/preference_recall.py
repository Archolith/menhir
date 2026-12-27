"""Attach applicability to final hits, including startup reads."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from menhir.services.recall_pipeline_core import _PROGRAMMING_ERRORS

if TYPE_CHECKING:
    from menhir.domain.recall import RecallResult
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter


async def label_preferences(
    graph: MemoryGraphAdapter, result: RecallResult, namespace: str | None, project: str | None,
) -> RecallResult:
    """Resolve only final hits, once for both ranked entities and source episodes."""
    ids = list(dict.fromkeys(item.uuid for item in (*result.results, *(result.source_memories or ()))))
    scopes, warning = await lookup_preference_scopes(graph, ids, namespace, project)
    if warning:
        result = replace(result, note=" ".join(filter(None, (result.note, warning))))
    if not scopes:
        return result
    return replace(
        result,
        results=[replace(row, preference_scope=scopes[row.uuid]) if row.uuid in scopes else row
                 for row in result.results],
        source_memories=tuple(
            replace(row, preference_scope=scopes[row.uuid]) if row.uuid in scopes else row
            for row in result.source_memories
        ) if result.source_memories is not None else None,
    )

async def lookup_preference_scopes(
    graph: MemoryGraphAdapter, ids: list[str], namespace: str | None, project: str | None,
) -> tuple[dict[str, dict[str, Any]], str | None]:
    """Use the same applicability and degraded-read policy for recent and ranked hits."""
    lookup = getattr(graph, "preference_scopes", None)
    if not ids or lookup is None:
        return {}, None
    try:
        return await asyncio.to_thread(lookup, ids, namespace=namespace, project=project), None
    except _PROGRAMMING_ERRORS:
        raise
    except Exception:  # noqa: BLE001 - retain hits while withholding applicability
        warning = "Preference scope unavailable. Verify standing instructions before applying them."
        return {uuid: {"applies_to": "unknown", "applies_here": False, "warning": warning}
                for uuid in ids}, warning
