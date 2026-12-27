"""Port methods for departed-subject backfill: live-node lookup and reserved episode uuids."""

from __future__ import annotations

import pytest

from menhir.infrastructure.falkor_backend import FalkorBackend
from menhir.infrastructure.graph_backend import GraphBackend
from menhir.infrastructure.memory_graph_adapter_memory_queries import MemoryQueryMixin
from menhir.infrastructure.memory_queries import (
    NAMESPACE_ERASE_PREDICATE,
    NAMESPACE_SUBORDINATES_CALL,
)
from menhir.infrastructure.neo4j_backend import Neo4jBackend

pytestmark = pytest.mark.unit


class _FakeDriver:
    """Records statements and answers the two reads from scripted state."""

    def __init__(
        self,
        *,
        live: set[str] | None = None,
        reserved_rows: list[dict[str, object]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.live = live or set()
        self.reserved_rows = reserved_rows or []
        self.error = error

    def execute(
        self,
        query: str,
        params: dict[str, object] | None = None,
        **kwargs: object,
    ) -> list[dict[str, object]]:
        self.calls.append((query, dict(params or {})))
        if self.error is not None:
            raise self.error
        if "collect(DISTINCT n.uuid)" in query:
            wanted = (params or {}).get("uuids")
            if not isinstance(wanted, list):
                return []
            return [
                {
                    "uuids": [
                        value
                        for value in wanted
                        if isinstance(value, str) and value in self.live
                    ]
                }
            ]
        if "reserved_twin_uuids" in query:
            return list(self.reserved_rows)
        raise AssertionError(f"unexpected query: {query}")


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
def test_live_node_uuids_chunks_at_one_thousand(backend_cls: type[GraphBackend]) -> None:
    uuids = [f"node-{index:04d}" for index in range(2500)]
    live = set(uuids[:1200]) | set(uuids[2000:])
    driver = _FakeDriver(live=live)
    backend = backend_cls(driver)

    assert backend.live_node_uuids(uuids) == live
    assert len(driver.calls) == 3
    assert [params["uuids"] for _, params in driver.calls] == [
        uuids[:1000],
        uuids[1000:2000],
        uuids[2000:],
    ]
    for query, _ in driver.calls:
        assert "MATCH (n)" in query
        assert "MATCH (n:" not in query
        assert "MATCH ( n:" not in query


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
def test_live_node_uuids_drops_blank_and_duplicate_inputs(
    backend_cls: type[GraphBackend],
) -> None:
    driver = _FakeDriver(live={"a", "b"})
    backend = backend_cls(driver)

    assert backend.live_node_uuids(["a", " ", "", "b", "a", "  "]) == {"a", "b"}
    assert [params["uuids"] for _, params in driver.calls] == [["a", "b"]]


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
def test_live_node_uuids_empty_input_runs_no_query(backend_cls: type[GraphBackend]) -> None:
    driver = _FakeDriver(live={"a"})
    backend = backend_cls(driver)

    assert backend.live_node_uuids([]) == set()
    assert backend.live_node_uuids(["", "   "]) == set()
    assert driver.calls == []


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
def test_live_node_uuids_propagates_driver_errors(backend_cls: type[GraphBackend]) -> None:
    driver = _FakeDriver(error=RuntimeError("graph unavailable"))
    backend = backend_cls(driver)

    with pytest.raises(RuntimeError, match="graph unavailable"):
        backend.live_node_uuids(["a"])


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
def test_namespace_reserved_episode_uuids_uses_shared_namespace_predicate(
    backend_cls: type[GraphBackend],
) -> None:
    driver = _FakeDriver(reserved_rows=[])
    backend = backend_cls(driver)

    assert backend.namespace_reserved_episode_uuids("group-1", namespace="ns-1") == []
    assert len(driver.calls) == 1
    query, params = driver.calls[0]
    assert params == {
        "group_id": "group-1",
        "namespace": "ns-1",
        "namespace_key": "ns-1",
    }
    if backend_cls is Neo4jBackend:
        assert NAMESPACE_ERASE_PREDICATE in query
        assert NAMESPACE_SUBORDINATES_CALL in query
    else:
        assert "OPTIONAL MATCH (n)-[:HAS_VERSION]->(ev:TypedEventAssertion)" in query
        assert "AND any(ns IN _ev_ns WHERE ns = $namespace_key)" in query
        assert "AND NOT any(ns IN _ev_ns WHERE ns <> $namespace_key)" in query
        assert "EXISTS {" not in query
    assert "n:Episodic" in query
    assert "reserved_twin_uuids" in query
    assert "resolved_episode_uuid" in query
    assert "UNWIND (coalesce(n.reserved_twin_uuids, [])" in query


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
def test_namespace_reserved_episode_uuids_flattens_unique_nonblank_values(
    backend_cls: type[GraphBackend],
) -> None:
    driver = _FakeDriver(
        reserved_rows=[
            {"uuid": "twin-1"},
            {"uuid": "twin-2"},
            {"uuid": ""},
            {"uuid": " "},
            {"uuid": None},
            {"uuid": "episode-1"},
            {"uuid": "twin-2"},
            {"uuid": "episode-2"},
            {"uuid": "episode-1"},
        ]
    )
    backend = backend_cls(driver)

    assert backend.namespace_reserved_episode_uuids("group-1", namespace="ns-1") == [
        "twin-1",
        "twin-2",
        "episode-1",
        "episode-2",
    ]


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
def test_namespace_reserved_episode_uuids_propagates_driver_errors(
    backend_cls: type[GraphBackend],
) -> None:
    driver = _FakeDriver(error=RuntimeError("graph unavailable"))
    backend = backend_cls(driver)

    with pytest.raises(RuntimeError, match="graph unavailable"):
        backend.namespace_reserved_episode_uuids("group-1", namespace="ns-1")


class _RecordingBackend:
    def __init__(self) -> None:
        self.live_calls: list[list[str]] = []
        self.reserved_calls: list[tuple[str, str | None]] = []

    def live_node_uuids(self, uuids: list[str]) -> set[str]:
        self.live_calls.append(list(uuids))
        return {"a"}

    def namespace_reserved_episode_uuids(
        self, group_id: str, *, namespace: str | None = None
    ) -> list[str]:
        self.reserved_calls.append((group_id, namespace))
        return ["episode-1"]


class _Adapter(MemoryQueryMixin):
    def __init__(self, backend: _RecordingBackend) -> None:
        self._backend = backend


def test_adapter_delegates_departed_port_methods() -> None:
    backend = _RecordingBackend()
    adapter = _Adapter(backend)

    assert adapter.live_node_uuids(["a", "b"]) == {"a"}
    assert adapter.namespace_reserved_episode_uuids("group-1", namespace="ns-1") == [
        "episode-1"
    ]
    assert adapter.namespace_reserved_episode_uuids("group-2") == ["episode-1"]
    assert backend.live_calls == [["a", "b"]]
    assert backend.reserved_calls == [("group-1", "ns-1"), ("group-2", None)]


def test_departed_port_methods_are_declared_and_implemented_by_both_backends() -> None:
    names = ("live_node_uuids", "namespace_reserved_episode_uuids")
    for name in names:
        assert getattr(GraphBackend, name) is not None
        assert getattr(MemoryQueryMixin, name) is not None
        for backend_cls in (Neo4jBackend, FalkorBackend):
            assert any(
                name in vars(klass)
                for klass in backend_cls.__mro__
                if klass is not GraphBackend
            ), f"{backend_cls.__name__} does not override {name}"
