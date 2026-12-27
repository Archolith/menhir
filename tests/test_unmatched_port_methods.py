"""Read-only unmatched-port reads: live relationship uuids, reserved episode uuids, oldest item."""

from __future__ import annotations

import pytest

from menhir.infrastructure.falkor_backend import FalkorBackend
from menhir.infrastructure.graph_backend import GraphBackend
from menhir.infrastructure.memory_graph_adapter_memory_queries import MemoryQueryMixin
from menhir.infrastructure.neo4j_backend import Neo4jBackend

pytestmark = pytest.mark.unit

_UNSET = object()


class _FakeDriver:
    """Records statements and answers aggregate reads from scripted state or a response override."""

    def __init__(
        self,
        *,
        relationships: set[str] | None = None,
        reserved: set[str] | None = None,
        oldest: str | None = None,
        response: object = _UNSET,
        error: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.relationships = relationships or set()
        self.reserved = reserved or set()
        self.oldest = oldest
        self.response = response
        self.error = error

    def execute(
        self,
        query: str,
        params: dict[str, object] | None = None,
        **kwargs: object,
    ) -> object:
        self.calls.append((query, dict(params or {})))
        if self.error is not None:
            raise self.error
        if self.response is not _UNSET:
            return self.response
        if "collect(DISTINCT r.uuid)" in query:
            return [{"uuids": _matched(params, self.relationships)}]
        if "reserved_twin_uuids" in query:
            return [{"uuids": _matched(params, self.reserved)}]
        if "AS oldest" in query:
            return [{"oldest": self.oldest}]
        raise AssertionError(f"unexpected query: {query}")


def _matched(params: dict[str, object] | None, available: set[str]) -> list[str]:
    wanted = (params or {}).get("uuids")
    if not isinstance(wanted, list):
        return []
    return [value for value in wanted if isinstance(value, str) and value in available]


_UUID_METHODS = ("live_relationship_uuids", "reserved_episode_uuids_among")


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
def test_live_relationship_uuids_chunks_at_one_thousand(
    backend_cls: type[GraphBackend],
) -> None:
    uuids = [f"rel-{index:04d}" for index in range(2500)]
    live = set(uuids[:1200]) | set(uuids[2000:])
    driver = _FakeDriver(relationships=live)
    backend = backend_cls(driver)

    assert backend.live_relationship_uuids(uuids) == live
    assert len(driver.calls) == 3
    assert [params["uuids"] for _, params in driver.calls] == [
        uuids[:1000],
        uuids[1000:2000],
        uuids[2000:],
    ]
    for query, _ in driver.calls:
        assert "MATCH ()-[r]->()" in query
        assert "r.uuid IN $uuids" in query
        assert "collect(DISTINCT r.uuid) AS uuids" in query
        assert "namespace" not in query
        assert "group_id" not in query


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
def test_reserved_episode_uuids_among_chunks_at_one_thousand(
    backend_cls: type[GraphBackend],
) -> None:
    uuids = [f"reserved-{index:04d}" for index in range(2500)]
    known = set(uuids[:1200]) | set(uuids[2000:])
    driver = _FakeDriver(reserved=known)
    backend = backend_cls(driver)

    assert backend.reserved_episode_uuids_among(uuids) == known
    assert len(driver.calls) == 3
    assert [params["uuids"] for _, params in driver.calls] == [
        uuids[:1000],
        uuids[1000:2000],
        uuids[2000:],
    ]
    for query, _ in driver.calls:
        assert "MATCH (n:Episodic)" in query
        assert "reserved_twin_uuids" in query
        assert "resolved_episode_uuid" in query
        assert "namespace" not in query
        assert "group_id" not in query


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
@pytest.mark.parametrize("method_name", _UUID_METHODS)
def test_unmatched_uuid_lookups_drop_blank_and_duplicate_inputs(
    backend_cls: type[GraphBackend], method_name: str
) -> None:
    driver = _FakeDriver(relationships={"a", "b"}, reserved={"a", "b"})
    backend = backend_cls(driver)

    result = getattr(backend, method_name)(["a", " ", "", "b", "a", "  "])
    assert result == {"a", "b"}
    assert [params["uuids"] for _, params in driver.calls] == [["a", "b"]]


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
@pytest.mark.parametrize("method_name", _UUID_METHODS)
def test_unmatched_uuid_lookups_empty_input_runs_no_query(
    backend_cls: type[GraphBackend], method_name: str
) -> None:
    driver = _FakeDriver(relationships={"a"}, reserved={"a"})
    backend = backend_cls(driver)

    assert getattr(backend, method_name)([]) == set()
    assert getattr(backend, method_name)(["", "   "]) == set()
    assert driver.calls == []


@pytest.mark.parametrize(
    "response",
    [
        None,
        [],
        [{}],
        [{"uuids": None}],
        [{"uuids": "a"}],
        [{"uuids": []}, {"uuids": []}],
    ],
    ids=["none", "zero-rows", "missing-column", "null-column", "not-list", "two-rows"],
)
@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
@pytest.mark.parametrize("method_name", _UUID_METHODS)
def test_unmatched_uuid_lookups_raise_instead_of_returning_empty(
    backend_cls: type[GraphBackend],
    method_name: str,
    response: object,
) -> None:
    backend = backend_cls(_FakeDriver(response=response))

    with pytest.raises((RuntimeError, TypeError)):
        getattr(backend, method_name)(["a"])


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
def test_reserved_episode_uuids_among_has_no_namespace_filter(
    backend_cls: type[GraphBackend],
) -> None:
    driver = _FakeDriver(reserved={"twin", "resolved"})
    backend = backend_cls(driver)

    assert backend.reserved_episode_uuids_among(["twin", "resolved", "other"]) == {
        "twin",
        "resolved",
    }
    ((query, params),) = driver.calls
    assert params == {"uuids": ["twin", "resolved", "other"]}
    assert "MATCH (n:Episodic)" in query
    assert (
        "UNWIND (coalesce(n.reserved_twin_uuids, [])"
        " + [n.resolved_episode_uuid]) AS reserved" in query
    )
    assert "WITH reserved WHERE reserved IN $uuids" in query
    assert "collect(DISTINCT reserved) AS uuids" in query
    assert "namespace" not in query
    assert "group_id" not in query


def test_falkor_reserved_episode_uuids_query_brackets_list_concatenation() -> None:
    driver = _FakeDriver(reserved={"twin"})
    backend = FalkorBackend(driver)

    assert backend.reserved_episode_uuids_among(["twin"]) == {"twin"}
    ((query, _),) = driver.calls
    assert (
        "(coalesce(n.reserved_twin_uuids, []) + [n.resolved_episode_uuid])" in query
    )
    assert query.count("UNWIND (") == 1


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
def test_oldest_item_created_at_aggregates_entity_and_episodic(
    backend_cls: type[GraphBackend],
) -> None:
    driver = _FakeDriver(oldest="2020-01-01T00:00:00Z")
    backend = backend_cls(driver)

    assert backend.oldest_item_created_at() == "2020-01-01T00:00:00Z"
    ((query, params),) = driver.calls
    assert params == {}
    assert "MATCH (n)" in query
    assert "(n:Entity OR n:Episodic)" in query
    assert "n.created_at IS NOT NULL" in query
    if backend_cls is Neo4jBackend:
        assert "toString(min(n.created_at)) AS oldest" in query
    else:
        assert "min(toString(n.created_at)) AS oldest" in query


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
def test_oldest_item_created_at_returns_none_only_for_one_null_row(
    backend_cls: type[GraphBackend],
) -> None:
    backend = backend_cls(_FakeDriver(oldest=None))

    assert backend.oldest_item_created_at() is None


@pytest.mark.parametrize(
    "response",
    [
        None,
        [],
        [{}],
        [{"other": None}],
        [{"oldest": None}, {"oldest": None}],
    ],
    ids=["none", "zero-rows", "missing-column", "wrong-column", "two-rows"],
)
@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
def test_oldest_item_created_at_raises_for_a_failed_read(
    backend_cls: type[GraphBackend], response: object
) -> None:
    backend = backend_cls(_FakeDriver(response=response))

    with pytest.raises((RuntimeError, TypeError)):
        backend.oldest_item_created_at()


@pytest.mark.parametrize(
    "backend_cls",
    [Neo4jBackend, FalkorBackend],
    ids=["neo4j", "falkor"],
)
def test_unmatched_reads_propagate_driver_errors(backend_cls: type[GraphBackend]) -> None:
    backend = backend_cls(_FakeDriver(error=RuntimeError("graph unavailable")))

    with pytest.raises(RuntimeError, match="graph unavailable"):
        backend.live_relationship_uuids(["a"])
    with pytest.raises(RuntimeError, match="graph unavailable"):
        backend.reserved_episode_uuids_among(["a"])
    with pytest.raises(RuntimeError, match="graph unavailable"):
        backend.oldest_item_created_at()


class _RecordingBackend:
    def __init__(self) -> None:
        self.live_calls: list[list[str]] = []
        self.reserved_calls: list[list[str]] = []
        self.oldest_calls = 0
        self.identity_calls = 0

    def live_relationship_uuids(self, uuids: list[str]) -> set[str]:
        self.live_calls.append(list(uuids))
        return {"rel-1"}

    def reserved_episode_uuids_among(self, uuids: list[str]) -> set[str]:
        self.reserved_calls.append(list(uuids))
        return {"twin-1"}

    def oldest_item_created_at(self) -> str | None:
        self.oldest_calls += 1
        return "2020-01-01T00:00:00Z"

    def snapshot_store_identity(self) -> tuple[str, str | None] | None:
        self.identity_calls += 1
        return ("store-id", "2020-01-01T00:00:00Z")


class _Adapter(MemoryQueryMixin):
    def __init__(self, backend: _RecordingBackend) -> None:
        self._backend = backend


def test_adapter_delegates_unmatched_port_methods() -> None:
    backend = _RecordingBackend()
    adapter = _Adapter(backend)

    assert adapter.live_relationship_uuids(["a", "b"]) == {"rel-1"}
    assert adapter.reserved_episode_uuids_among(["c", "d"]) == {"twin-1"}
    assert adapter.oldest_item_created_at() == "2020-01-01T00:00:00Z"
    assert adapter.snapshot_store_identity() == ("store-id", "2020-01-01T00:00:00Z")
    assert backend.live_calls == [["a", "b"]]
    assert backend.reserved_calls == [["c", "d"]]
    assert backend.oldest_calls == 1
    assert backend.identity_calls == 1


def test_unmatched_port_methods_are_declared_and_implemented_by_both_backends() -> None:
    names = (
        "live_relationship_uuids",
        "reserved_episode_uuids_among",
        "oldest_item_created_at",
        "snapshot_store_identity",
    )
    for name in names:
        assert getattr(GraphBackend, name) is not None
        assert getattr(MemoryQueryMixin, name) is not None
        for backend_cls in (Neo4jBackend, FalkorBackend):
            assert any(
                name in vars(klass)
                for klass in backend_cls.__mro__
                if klass is not GraphBackend
            ), f"{backend_cls.__name__} does not override {name}"
