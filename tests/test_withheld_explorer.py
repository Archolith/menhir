"""Offline guards: the explorer list reads drop the rows an erase covers.

A covered node either carries its own ``ErasureMarker`` or sits in a namespace with an active
``EvidenceNamespaceFence``. The gate that drops those rows must sit before anything that orders,
pages or aggregates them: behind an ``ORDER BY``/``LIMIT`` it would let a covered row take a page
slot, and behind an aggregation it would still count the row. These tests read the Cypher both
engines' explorer repositories emit, through a fake store, so they need no database.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi.testclient import TestClient

from menhir.config import MemorySettings
from menhir.explorer import create_app, explorer_app_router
from menhir.infrastructure.erasure_fence_cypher import (
    EPISODE_ERASURE_CLEAR,
    ERASURE_MARKER_LABEL,
    episode_erasure_lookup_cypher,
    row_erasure_gate_cypher,
)
from menhir.infrastructure.falkor_backend.explorer import FalkorExplorerRepository
from menhir.infrastructure.neo4j_backend.explorer import Neo4jExplorerRepository
from menhir.mcp.withheld import withheld_fields

_Engine = type[Neo4jExplorerRepository] | type[FalkorExplorerRepository]

#: The clauses the gate has to precede, wherever the statement has one.
_GATE_MUST_PRECEDE = (
    "ORDER BY",
    "LIMIT",
    "OPTIONAL MATCH (n)-[r]-()",
    "count(",
)


@dataclass
class _RecordingStore:
    """A graph store stand-in that records the Cypher it is asked to run."""

    queries: list[str] = field(default_factory=list)

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.queries.append(query)
        return []


_ENGINES = [
    pytest.param(Neo4jExplorerRepository, id="neo4j"),
    pytest.param(FalkorExplorerRepository, id="falkor"),
]

#: Gated reads: method, its arguments, and the node variable its gate is applied to.
_GATED_CALLS = [
    pytest.param("recent_episodes", (), "e", id="recent_episodes"),
    pytest.param("queued_episodes", (), "e", id="queued_episodes"),
    pytest.param("failed_episodes", (), "e", id="failed_episodes"),
    pytest.param("recovered_episodes", (), "e", id="recovered_episodes"),
    pytest.param("successful_episodes", (), "e", id="successful_episodes"),
    pytest.param("flagged_nodes", (), "n", id="flagged_nodes"),
    pytest.param("candidates", (), "n", id="candidates"),
    pytest.param("search_entities", ("alpha",), "n", id="search_entities"),
    pytest.param("session_detail", ("session-1",), "n", id="session_detail"),
]


def _recorded_query(engine: _Engine, method: str, call_args: tuple[str, ...]) -> str:
    store = _RecordingStore()
    getattr(engine(store), method)(*call_args)
    assert store.queries, f"{method} executed no query"
    return store.queries[0]


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
@pytest.mark.parametrize(("method", "call_args", "var"), _GATED_CALLS)
def test_gated_explorer_read_applies_the_erasure_row_gate(
    engine: _Engine, method: str, call_args: tuple[str, ...], var: str
) -> None:
    query = _recorded_query(engine, method, call_args)
    assert f"OPTIONAL MATCH (_episode_marker:{ERASURE_MARKER_LABEL})" in query
    assert EPISODE_ERASURE_CLEAR in query
    gate = row_erasure_gate_cypher(var, var)
    assert gate in query
    gate_end = query.index(gate) + len(gate)
    for clause in _GATE_MUST_PRECEDE:
        first = query.find(clause)
        if first >= 0:
            assert gate_end <= first, f"{method} gates after {clause!r}"


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
def test_recent_sessions_is_not_gated(engine: _Engine) -> None:
    query = _recorded_query(engine, "recent_sessions", ())
    assert f"OPTIONAL MATCH (_episode_marker:{ERASURE_MARKER_LABEL})" not in query


_DETAIL_KEYS = (
    "uuid",
    "name",
    "labels",
    "scope",
    "session_id",
    "user_id",
    "source",
    "user_flagged",
    "freshness",
    "sharpness",
    "emotions",
    "nodes_touched",
    "edges_touched",
    "created_at",
    "last_accessed",
    "content",
    "summary",
    "neighbors",
    "episodes",
)


@dataclass
class _DetailStore:
    """Canned answers for the three node-detail reads, chosen by the query they carry."""

    node_rows: list[dict[str, Any]] = field(default_factory=list)
    neighbor_rows: list[dict[str, Any]] = field(default_factory=list)
    episode_rows: list[dict[str, Any]] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.queries.append(query)
        if "AS neighbors" in query:
            return self.neighbor_rows
        if "AS episodes" in query:
            return self.episode_rows
        return self.node_rows


def _node_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "uuid": "node-1",
        "name": "Alpha Entity",
        "labels": ["Entity"],
        "scope": "SESSION",
        "session_id": "session-1",
        "user_id": "tester",
        "source": "integration-test",
        "user_flagged": False,
        "freshness": "fresh",
        "sharpness": "sharp",
        "emotions": [],
        "nodes_touched": 2,
        "edges_touched": 3,
        "created_at": "2026-03-06T12:00:00Z",
        "last_accessed": "2026-03-06T12:00:00Z",
        "content": "Alpha content",
        "summary": "Alpha summary",
    }
    row.update(overrides)
    return row


def _neighbor(uuid: str | None = "entity-2") -> dict[str, Any]:
    return {
        "uuid": uuid,
        "name": "Neighbor Entity",
        "labels": ["Entity"],
        "scope": "PERSISTENT",
        "rel_type": "MENTIONS",
    }


def _episode(uuid: str | None = "episode-1") -> dict[str, Any]:
    return {
        "uuid": uuid,
        "name": "episode-one",
        "created_at": "2026-03-06T12:00:00Z",
        "session_id": "session-1",
    }


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
def test_node_detail_withholds_text_while_an_erase_covers_the_node(
    engine: _Engine,
) -> None:
    store = _DetailStore(node_rows=[{"detail": _node_row(), "withheld": "erased"}])
    detail = engine(store).node_detail("node-1")
    assert len(store.queries) == 1
    assert detail is not None
    assert detail["withheld"] == "erased"
    assert detail["uuid"] == "node-1"
    assert detail["labels"] == ["Entity"]
    assert detail["scope"] == "SESSION"
    assert detail["created_at"] == "2026-03-06T12:00:00Z"
    assert detail["neighbors"] == []
    assert detail["episodes"] == []
    for key in set(_DETAIL_KEYS) - {"uuid", "labels", "scope", "created_at", "neighbors", "episodes"}:
        assert detail[key] is None, key


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
def test_node_detail_withheld_keys_match_the_uncovered_detail(engine: _Engine) -> None:
    withheld_store = _DetailStore(
        node_rows=[{"detail": _node_row(), "withheld": "erase_in_progress"}]
    )
    uncovered_store = _DetailStore(
        node_rows=[{"detail": _node_row(), "withheld": None}],
        neighbor_rows=[{"neighbors": [_neighbor()]}],
        episode_rows=[{"episodes": [_episode()]}],
    )
    withheld = engine(withheld_store).node_detail("node-1")
    uncovered = engine(uncovered_store).node_detail("node-1")
    assert withheld is not None and uncovered is not None
    assert "withheld" not in uncovered
    assert set(withheld) == set(uncovered) | {"withheld"}


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
def test_node_detail_returns_relations_when_uncovered(engine: _Engine) -> None:
    store = _DetailStore(
        node_rows=[{"detail": _node_row(), "withheld": None}],
        neighbor_rows=[{"neighbors": [_neighbor(), _neighbor(None)]}],
        episode_rows=[{"episodes": [_episode(), _episode(None)]}],
    )
    detail = engine(store).node_detail("node-1")
    assert len(store.queries) == 3
    assert detail is not None
    assert "withheld" not in detail
    assert set(detail) == set(_DETAIL_KEYS)
    assert detail["content"] == "Alpha content"
    assert detail["neighbors"] == [_neighbor()]
    assert detail["episodes"] == [_episode()]


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
def test_node_detail_relation_reads_apply_the_erasure_row_gates(engine: _Engine) -> None:
    store = _DetailStore(node_rows=[{"detail": _node_row(), "withheld": None}])
    detail = engine(store).node_detail("node-1")
    assert detail is not None
    assert detail["neighbors"] == [] and detail["episodes"] == []
    node_query, neighbor_query, episode_query = store.queries
    assert episode_erasure_lookup_cypher("n") in node_query
    assert "AS withheld" in node_query
    assert row_erasure_gate_cypher("n", "n, r, neighbor") in neighbor_query
    assert row_erasure_gate_cypher("neighbor", "r, neighbor") in neighbor_query
    assert row_erasure_gate_cypher("n", "n, e") in episode_query
    assert row_erasure_gate_cypher("e", "e") in episode_query
    assert EPISODE_ERASURE_CLEAR in neighbor_query
    assert EPISODE_ERASURE_CLEAR in episode_query


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
def test_node_detail_reads_the_session_of_each_episode(engine: _Engine) -> None:
    """The detail page prints each episode's session and falls back to "no-session"."""
    store = _DetailStore(node_rows=[_node_row()])
    engine(store).node_detail("node-1")

    episode_query = next(query for query in store.queries if "AS episodes" in query)
    assert "session_id: e.session_id" in episode_query


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
def test_node_detail_returns_none_when_the_node_is_missing(engine: _Engine) -> None:
    store = _DetailStore()
    assert engine(store).node_detail("node-1") is None
    assert len(store.queries) == 1
    assert EPISODE_ERASURE_CLEAR not in store.queries[0]


@dataclass
class _GraphStore:
    """Canned node and edge rows for the explorer graph reads, in query order."""

    responses: list[list[dict[str, Any]]] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.queries.append(query)
        return self.responses.pop(0) if self.responses else []


_GRAPH_ELEMENT_CALLS = [
    pytest.param("graph_elements", ("node-1", 1), id="graph_elements"),
    pytest.param("session_graph_elements", ("session-1",), id="session_graph_elements"),
]

_GRAPH_NODE_GATES = [
    pytest.param(
        "graph_elements",
        ("node-1", 1),
        (("seed", "seed"), ("node", "node")),
        id="graph_elements",
    ),
    pytest.param("session_graph_elements", ("session-1",), (("n", "n"),), id="session"),
]


def _graph_edge(uuid: str, source: str, target: str) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "rel_type": "RELATES",
        "source": source,
        "target": target,
        "scope": "SESSION",
    }


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
@pytest.mark.parametrize(("method", "call_args"), _GRAPH_ELEMENT_CALLS)
def test_graph_elements_drop_edges_whose_endpoint_is_not_an_emitted_node(
    engine: _Engine, method: str, call_args: tuple[Any, ...]
) -> None:
    node_rows = [
        {"uuid": "node-1", "label": "Alpha Entity", "labels": ["Entity"], "scope": "SESSION"}
    ]
    edge_rows = [
        _graph_edge("edge-1", "node-1", "node-1"),
        _graph_edge("edge-2", "node-1", "node-2"),
        _graph_edge("edge-3", "node-0", "node-1"),
    ]
    store = _GraphStore(responses=[node_rows, edge_rows])
    elements = getattr(engine(store), method)(*call_args)
    assert [node["data"]["id"] for node in elements["nodes"]] == ["node-1"]
    assert [edge["data"]["id"] for edge in elements["edges"]] == ["edge-1"]


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
@pytest.mark.parametrize(("method", "call_args", "gates"), _GRAPH_NODE_GATES)
def test_graph_element_node_query_applies_the_erasure_row_gates(
    engine: _Engine,
    method: str,
    call_args: tuple[Any, ...],
    gates: tuple[tuple[str, str], ...],
) -> None:
    store = _GraphStore()
    getattr(engine(store), method)(*call_args)
    node_query = store.queries[0]
    for var, expression in gates:
        assert row_erasure_gate_cypher(var, expression) in node_query


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
@pytest.mark.parametrize(("method", "call_args"), _GRAPH_ELEMENT_CALLS)
def test_graph_elements_are_empty_when_no_nodes_are_emitted(
    engine: _Engine, method: str, call_args: tuple[Any, ...]
) -> None:
    store = _GraphStore(responses=[[], [_graph_edge("edge-1", "node-1", "node-2")]])
    assert getattr(engine(store), method)(*call_args) == {"nodes": [], "edges": []}


@dataclass
class _QueuedStore:
    """Canned queued rows plus the projection-error rows, chosen by the query text."""

    queued_rows: list[dict[str, Any]] = field(default_factory=list)
    projection_rows: list[dict[str, Any]] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.queries.append(query)
        if "MATCH (p:Episodic) WHERE p.uuid IN $uuids" in query:
            return self.projection_rows
        return self.queued_rows


def _skip_projection(uuid: str, state: str = "PENDING") -> dict[str, Any]:
    return {
        "uuid": uuid,
        "processing_state": state,
        "processing_stage": "queued",
        "processing_progress": 0.25,
        "processing_error": None,
    }


def _queued_client_row(skip_projection: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "uuid": "client-1",
        "name": "client-one",
        "session_id": "session-1",
        "source": "test",
        "processing_state": "READY",
        "processing_substage": "verbatim_skipped",
        "extraction_skipped_for": (
            skip_projection["uuid"] if skip_projection is not None else None
        ),
        "skip_projection": skip_projection,
        "processing_stage": "queued",
        "processing_progress": 0.0,
        "processing_steps_total": 0,
        "processing_steps_completed": 0,
        "processing_llm_tasks_attempt": 0,
        "processing_llm_tasks_total": 0,
        "processing_llm_last_task_at": None,
        "processing_attempts": 0,
        "processing_heartbeat_at": None,
        "processing_error": None,
        "queued_at": "2026-03-06T12:00:00Z",
        "preview": "client preview",
    }


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
def test_queued_episodes_shows_an_uncovered_skip_projection_error(engine: _Engine) -> None:
    store = _QueuedStore(
        queued_rows=[_queued_client_row(_skip_projection("projection-1"))],
        projection_rows=[
            {"uuid": "projection-1", "processing_error": "projection failed"}
        ],
    )
    rows = engine(store).queued_episodes()
    assert len(store.queries) == 2
    assert row_erasure_gate_cypher("p", "p") in store.queries[1]
    assert rows[0]["processing_error"] == "projection failed"


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
def test_queued_episodes_clears_a_covered_skip_projection_error(engine: _Engine) -> None:
    store = _QueuedStore(
        queued_rows=[_queued_client_row(_skip_projection("projection-1"))],
        projection_rows=[],
    )
    rows = engine(store).queued_episodes()
    assert len(store.queries) == 2
    assert row_erasure_gate_cypher("p", "p") in store.queries[1]
    assert rows[0]["processing_error"] is None


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
def test_queued_episodes_skips_the_projection_read_without_a_skip_projection(
    engine: _Engine,
) -> None:
    row = _queued_client_row(None)
    row.update(processing_state="PENDING", processing_substage="", processing_error="own error")
    store = _QueuedStore(queued_rows=[row])
    rows = engine(store).queued_episodes()
    assert len(store.queries) == 1
    assert rows[0]["processing_error"] == "own error"


@pytest.mark.unit
@pytest.mark.parametrize("engine", _ENGINES)
def test_queued_episodes_query_does_not_read_the_skip_projection_error(
    engine: _Engine,
) -> None:
    store = _QueuedStore()
    engine(store).queued_episodes()
    assert len(store.queries) == 1
    assert "p.processing_error" not in store.queries[0]
    assert "processing_error: null" in store.queries[0]


# ---------------------------------------------------------------------------
# explorer web layer: a withheld detail shows only the withheld fields
# ---------------------------------------------------------------------------

_WEB_DETAIL_KEYS = (
    "uuid", "name", "labels", "scope", "session_id", "user_id", "source",
    "user_flagged", "freshness", "sharpness", "emotions", "nodes_touched",
    "edges_touched", "created_at", "last_accessed", "content", "summary",
    "neighbors", "episodes",
)
_WITHHELD_MESSAGE_FRAGMENT = "text is withheld"
_GRAPH_ELEMENTS = {
    "nodes": [{"data": {"id": "node-1", "label": "Alpha Entity"}}],
    "edges": [],
}


@dataclass
class _WebStore:
    """A graph store stand-in: the patched node reads never query it."""

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        return []

    def close(self) -> None:
        return None


def _withheld_detail(reason: str) -> dict[str, Any]:
    """A detail as the backends now return it for an erase-covered node."""
    detail: dict[str, Any] = {key: None for key in _WEB_DETAIL_KEYS}
    detail.update(
        uuid="node-1",
        labels=["Entity"],
        scope="SESSION",
        created_at="2026-03-06T12:00:00Z",
        neighbors=[],
        episodes=[],
        withheld=reason,
    )
    return detail


def _uncovered_detail() -> dict[str, Any]:
    detail: dict[str, Any] = {key: None for key in _WEB_DETAIL_KEYS}
    detail.update(
        uuid="node-1",
        name="Alpha Entity",
        labels=["Entity"],
        scope="SESSION",
        session_id="session-1",
        source="integration-test",
        user_flagged=False,
        created_at="2026-03-06T12:00:00Z",
        last_accessed="2026-03-06T12:00:00Z",
        content="Alpha content",
        summary="Alpha summary",
        neighbors=[
            {
                "uuid": "entity-2",
                "name": "Neighbor Entity",
                "labels": ["Entity"],
                "scope": "PERSISTENT",
                "rel_type": "MENTIONS",
            }
        ],
        episodes=[
            {
                "uuid": "episode-1",
                "name": "episode-one",
                "created_at": "2026-03-06T12:00:00Z",
                "session_id": "session-1",
            }
        ],
    )
    return detail


def _explorer_client(
    monkeypatch: pytest.MonkeyPatch,
    detail: dict[str, Any] | None,
    *,
    privacy_redact: bool = False,
    elements: dict[str, list[dict[str, Any]]] | None = None,
) -> TestClient:
    monkeypatch.setattr(explorer_app_router, "_node_detail", lambda _repo, _uuid: detail)
    monkeypatch.setattr(
        explorer_app_router,
        "_graph_elements",
        lambda _repo, _uuid, _depth: (
            elements if elements is not None else {"nodes": [], "edges": []}
        ),
    )
    app = create_app(
        settings=MemorySettings(privacy_redact=privacy_redact), repo=_WebStore()
    )
    return TestClient(app)


@pytest.mark.unit
@pytest.mark.parametrize("reason", ["erased", "erase_in_progress"])
@pytest.mark.parametrize("privacy_redact", [False, True], ids=["reveal", "redact"])
def test_withheld_node_partial_renders_only_the_withheld_fields(
    monkeypatch: pytest.MonkeyPatch, reason: str, privacy_redact: bool
) -> None:
    """Fails if a withheld partial shows a None field or any withheld section."""
    with _explorer_client(
        monkeypatch, _withheld_detail(reason), privacy_redact=privacy_redact
    ) as client:
        response = client.get("/explorer/partials/node/node-1")

    assert response.status_code == 200
    html = response.text
    assert _WITHHELD_MESSAGE_FRAGMENT in html
    assert "[hidden]" not in html
    assert "None" not in html
    assert "Entity" in html
    assert "SESSION" in html
    assert "2026-03-06T12:00:00Z" in html
    for section in (
        "<strong>Name</strong>",
        "<strong>Session</strong>",
        "<strong>Source</strong>",
        "Entity Summary",
        "No summary available.",
        "Intelligence & Stats",
        "Emotions:",
        "Raw Content",
        "No raw content.",
        "Neighbors",
        "No direct neighbors found.",
        "Provenance (Episodes)",
        "No linked episodes found.",
    ):
        assert section not in html, section


@pytest.mark.unit
def test_withheld_node_partial_stays_withheld_when_the_cookie_reveals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if revealing lets a withheld node's blank fields through."""
    with _explorer_client(
        monkeypatch, _withheld_detail("erased"), privacy_redact=True
    ) as client:
        client.cookies.set("menhir_reveal", "1")
        response = client.get("/explorer/partials/node/node-1")

    assert response.status_code == 200
    html = response.text
    assert _WITHHELD_MESSAGE_FRAGMENT in html
    assert "None" not in html
    assert "Entity Summary" not in html
    assert "Neighbors" not in html


@pytest.mark.unit
def test_uncovered_node_partial_renders_the_normal_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if a detail with no withheld key loses its usual sections."""
    with _explorer_client(monkeypatch, _uncovered_detail()) as client:
        response = client.get("/explorer/partials/node/node-1")

    assert response.status_code == 200
    html = response.text
    assert "Alpha Entity" in html
    assert "Entity Summary" in html
    assert "Alpha content" in html
    assert "Neighbor Entity" in html
    assert "episode-one" in html
    assert "withheld" not in html
    assert "None" not in html


@pytest.mark.unit
@pytest.mark.parametrize("reason", ["erased", "erase_in_progress"])
def test_graph_api_reports_the_withheld_reason_and_message(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Fails if the graph API drops the withheld reason or its shared message."""
    with _explorer_client(
        monkeypatch, _withheld_detail(reason), elements=_GRAPH_ELEMENTS
    ) as client:
        response = client.get("/explorer/api/graph/node-1")

    assert response.status_code == 200
    assert response.json() == {
        "elements": _GRAPH_ELEMENTS,
        "withheld": reason,
        "withheld_message": withheld_fields(reason)["withheld_message"],
    }


@pytest.mark.unit
def test_graph_api_carries_only_elements_for_an_uncovered_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if a detail with no withheld key grows extra graph JSON keys."""
    with _explorer_client(
        monkeypatch, _uncovered_detail(), elements=_GRAPH_ELEMENTS
    ) as client:
        response = client.get("/explorer/api/graph/node-1")

    assert response.status_code == 200
    payload = response.json()
    assert payload == {"elements": _GRAPH_ELEMENTS}
    assert set(payload) == {"elements"}


@pytest.mark.unit
def test_graph_api_still_404s_for_a_missing_node(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if keeping the detail changed the absent-node status."""
    with _explorer_client(monkeypatch, None, elements=_GRAPH_ELEMENTS) as client:
        response = client.get("/explorer/api/graph/missing")

    assert response.status_code == 404
