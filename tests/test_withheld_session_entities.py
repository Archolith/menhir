"""Erase-covered rows are withheld from ``fetch_session_entities`` only on request.

Offline: a fake graph store captures the statement, so only the query contract is under
test. Default keeps the statement byte-for-byte unchanged (lifecycle consolidation must not
lose a row that may expire); ``leave_out_erasing=True`` applies the shared row erasure gate
to the positively matched ``n`` in the same statement, before ordering or aggregation.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from menhir.core.backend_runtime import RuntimeProvider
from menhir.infrastructure.consolidation_queries import ConsolidationRepository
from menhir.infrastructure.erasure_fence_cypher import (
    EPISODE_ERASURE_CLEAR,
    ERASURE_MARKER_LABEL,
    row_erasure_gate_cypher,
)
from menhir.infrastructure.falkor_backend.consolidation import (
    FalkorConsolidationRepository,
)
from menhir.services.lifecycle_service import LifecycleService

pytestmark = [pytest.mark.unit]

_ROWS = [
    {
        "uuid": "session-1-a",
        "name": "Alpha",
        "content": "Alpha content",
        "summary": "Alpha summary",
        "type": "SEMANTIC",
        "sharpness": 0.5,
        "user_flagged": False,
        "session_id": "session-1",
        "namespace": "default",
        "created_at": "2026-01-01T00:00:00Z",
        "ttl_expires": None,
    }
]


class _RecordingStore:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kwargs: Any
    ) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return [dict(row) for row in _ROWS]


def _repository(engine: str, store: _RecordingStore) -> Any:
    if engine == "neo4j":
        return ConsolidationRepository(store)
    return FalkorConsolidationRepository(store)


_ENGINES = ["neo4j", "falkor"]
_GATE = row_erasure_gate_cypher("n", "n")
_FALKOR_VIEW_MATCH = "OPTIONAL MATCH (n)-[:MENTIONS]->(_rv:Entity)"


@pytest.mark.parametrize("engine", _ENGINES)
def test_default_statement_has_no_erasure_marker(engine: str) -> None:
    store = _RecordingStore()
    rows = _repository(engine, store).fetch_session_entities(session_id="session-1")

    assert rows == _ROWS
    assert len(store.calls) == 1
    query, params = store.calls[0]
    assert ERASURE_MARKER_LABEL not in query
    assert EPISODE_ERASURE_CLEAR not in query
    assert _GATE not in query
    assert params["session_id"] == "session-1"


@pytest.mark.parametrize("engine", _ENGINES)
def test_leave_out_erasing_gates_n_before_ordering_and_projection(engine: str) -> None:
    default_store = _RecordingStore()
    default_rows = _repository(engine, default_store).fetch_session_entities(
        session_id="session-1"
    )
    gated_store = _RecordingStore()
    gated_rows = _repository(engine, gated_store).fetch_session_entities(
        session_id="session-1", leave_out_erasing=True
    )

    assert gated_rows == default_rows == _ROWS
    default_query, default_params = default_store.calls[0]
    gated_query, gated_params = gated_store.calls[0]
    assert gated_params == default_params
    assert ERASURE_MARKER_LABEL in gated_query
    assert EPISODE_ERASURE_CLEAR in gated_query
    assert _GATE in gated_query

    gate_end = gated_query.index(_GATE) + len(_GATE)
    assert gate_end <= gated_query.index("ORDER BY")
    if engine == "falkor":
        assert gate_end <= gated_query.index(_FALKOR_VIEW_MATCH)
        assert gate_end <= gated_query.index("count(_rv)")
    else:
        assert gate_end <= gated_query.index("RETURN ")

    # Removing the inserted gate leaves the statement unchanged; the projection only
    # reads n (never text from the optional retaining-view node).
    assert " ".join(gated_query.replace(_GATE, "").split()) == " ".join(
        default_query.split()
    )
    assert "_rv" not in gated_query[gated_query.index("RETURN ") :]


# --- the admin read asks for the gate; lifecycle consolidation must not -------------------


@pytest.mark.asyncio
async def test_admin_read_asks_adapter_to_leave_out_erasing() -> None:
    seen: list[dict[str, Any]] = []

    def _fetch_session_entities(
        session_id: str | None = None,
        max_age_hours: float = 0,
        *,
        leave_out_erasing: bool = False,
    ) -> list[dict[str, Any]]:
        seen.append({
            "session_id": session_id,
            "max_age_hours": max_age_hours,
            "leave_out_erasing": leave_out_erasing,
        })
        return [dict(row) for row in _ROWS]

    built = SimpleNamespace(
        graph_adapter=SimpleNamespace(fetch_session_entities=_fetch_session_entities)
    )
    runtime = RuntimeProvider(built, process_session=None)

    rows = await runtime.fetch_session_entities(session_id="session-1", max_age_hours=2.0)

    assert rows == _ROWS
    assert seen == [
        {"session_id": "session-1", "max_age_hours": 2.0, "leave_out_erasing": True}
    ]


def _lifecycle_service(stub_graphiti_client: Any) -> tuple[LifecycleService, Any]:
    graph = SimpleNamespace(
        namespace_erasure_epochs=MagicMock(return_value=[]),
        fetch_session_entities=MagicMock(return_value=[]),
        fetch_ttl_expired_session_uuids=MagicMock(return_value=[]),
        cleanup_orphan_episodes=MagicMock(return_value=0),
        fetch_orphan_episode_uuids=MagicMock(return_value=[]),
    )
    return LifecycleService(graph_adapter=graph, graphiti_client=stub_graphiti_client), graph


@pytest.mark.asyncio
async def test_consolidation_read_does_not_ask_to_leave_out_erasing(
    stub_graphiti_client: Any,
) -> None:
    """A row covered by an erasure fence may still expire; consolidation must see it."""
    service, graph = _lifecycle_service(stub_graphiti_client)

    await service.consolidate_session(session_id="session-1", max_age_hours=3.0)

    graph.fetch_session_entities.assert_called_once_with(
        session_id="session-1", max_age_hours=3.0
    )


@pytest.mark.asyncio
async def test_orphan_recovery_preview_does_not_ask_to_leave_out_erasing(
    stub_graphiti_client: Any,
) -> None:
    service, graph = _lifecycle_service(stub_graphiti_client)

    preview = await service.preview_orphan_recovery(max_age_hours=720)

    assert preview["session_nodes_found"] == 0
    graph.fetch_session_entities.assert_called_once_with(None, 720)
