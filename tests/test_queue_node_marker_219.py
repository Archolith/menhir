"""#219: remaining code must not treat ``processing_state`` as Menhir's queue-node marker.

The node-defaults migration stamps ``processing_state = 'READY'`` (and the other queue
fields) onto every unstamped ``:Episodic`` at bootstrap, Graphiti's episodes included.
``valid_at IS NULL`` is the discriminator: Graphiti always sets ``valid_at`` and Menhir
never writes it on its own queue node (#215). Every query below still identifies queue
rows by ``processing_state`` alone, so on a restarted graph it either touches Graphiti
episodes or counts each memory twice.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.infrastructure.episode_maintenance import EpisodeMaintenanceRepository
from menhir.infrastructure.falkor_backend.explorer import FalkorExplorerRepository
from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
    FalkorEpisodeMaintenanceRepository,
)
from menhir.infrastructure.falkor_backend.queries import fetch_memory_overview_falkor
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.neo4j_backend.explorer import Neo4jExplorerRepository

pytestmark = [pytest.mark.unit]

_QUEUE_NODE = menhir_queue_episode_cypher("n")
_QUEUE_NODE_E = menhir_queue_episode_cypher("e")


class _RecordingStore:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.queries: list[tuple[str, dict[str, Any]]] = []
        self._rows = list(rows or [])

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kwargs: Any
    ) -> list[dict[str, Any]]:
        self.queries.append((query, dict(params or {})))
        return self._rows.pop(0) if len(self._rows) > 1 else []


def _ready_count_line(query: str) -> str:
    marker = "AS ready_count"
    end = query.index(marker)
    return query[max(0, end - 300): end + len(marker)]


# --- Neo4j episode maintenance -------------------------------------------------------------


def test_neo4j_reset_zero_extraction_targets_only_queue_nodes() -> None:
    store = _RecordingStore()
    repo = EpisodeMaintenanceRepository()
    repo.neo4j = store

    repo.reset_zero_extraction_episodes()

    query, _ = store.queries[0]
    assert "n.processing_state = 'READY'" in query
    assert _QUEUE_NODE in query


def test_neo4j_orphan_sweep_and_preview_exclude_graphiti_episodes() -> None:
    store = _RecordingStore()
    repo = EpisodeMaintenanceRepository()
    repo.neo4j = store

    repo.cleanup_orphan_episodes("session-1")
    repo.fetch_orphan_episode_uuids("session-1")

    assert len(store.queries) == 2
    for query, _ in store.queries:
        assert "n.processing_state = 'READY'" in query
        assert _QUEUE_NODE in query


# --- Falkor episode maintenance ------------------------------------------------------------


def test_falkor_reset_zero_extraction_targets_only_queue_nodes() -> None:
    store = _RecordingStore()
    repo = FalkorEpisodeMaintenanceRepository(store)

    repo.reset_zero_extraction_episodes()

    query, _ = store.queries[0]
    assert "n.processing_state = 'READY'" in query
    assert _QUEUE_NODE in query


def test_falkor_orphan_sweep_and_preview_exclude_graphiti_episodes() -> None:
    store = _RecordingStore()
    repo = FalkorEpisodeMaintenanceRepository(store)

    repo.cleanup_orphan_episodes("session-1")
    repo.fetch_orphan_episode_uuids("session-1")

    assert len(store.queries) == 2
    for query, _ in store.queries:
        assert "n.processing_state = 'READY'" in query
        assert _QUEUE_NODE in query


# --- READY counts in the memory overview ---------------------------------------------------


def test_neo4j_overview_ready_count_counts_only_queue_nodes() -> None:
    store = _RecordingStore()

    MemoryQueryRepository(store).fetch_memory_overview()  # type: ignore[arg-type]

    query, _ = store.queries[0]
    ready = _ready_count_line(query)
    assert _QUEUE_NODE in ready
    assert "effective_state = 'READY'" in ready


def test_falkor_overview_ready_count_counts_only_queue_nodes() -> None:
    store = _RecordingStore()

    overview = fetch_memory_overview_falkor(store)

    query, _ = store.queries[0]
    ready = _ready_count_line(query)
    assert _QUEUE_NODE in ready
    assert "effective_state = 'READY'" in ready
    assert overview["ready_count"] == 0


# --- Explorer episode status lists ---------------------------------------------------------


@pytest.mark.parametrize(
    "method",
    ["queued_episodes", "failed_episodes", "recovered_episodes", "successful_episodes"],
)
@pytest.mark.parametrize(
    "repository", [Neo4jExplorerRepository, FalkorExplorerRepository]
)
def test_explorer_episode_lists_select_only_queue_nodes(
    repository: type[Any], method: str
) -> None:
    store = _RecordingStore()

    getattr(repository(store), method)()

    query, _ = store.queries[0]
    assert _QUEUE_NODE_E in query
    assert "e.valid_at IS NULL" in query
