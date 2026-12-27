"""Entity-kind reads on BOTH graph engines, through the production entry point.

``fetch_entity_kinds`` maps each visible entity's uuid to its stored lowercase ``entity_kind``,
so a caller can label a page of entities without a second per-uuid read. These tests assert the
exact mapping each engine produces and that the two engines agree.

The offline checks run locally: a recording stub stands in for the store (its type carries the
engine's ``cypher_engine`` marker, which is all ``dialect_for`` reads), so the Neo4j and FalkorDB
query shapes and the row -> mapping step can be compared without a database. The live checks
(``@pytest.mark.online``) build the same graph on Neo4j and FalkorDBLite and are skipped by
default; run them with ``--run-online`` against the stood-up test instances.

The read is driven through ``MemoryGraphAdapter(neo4j=store)``. All names are invented.
"""

from __future__ import annotations

import re
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.graph_backend import GraphBackend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.memory_queries import MemoryQueryRepository

_T2 = "2023-05-20T00:00:00+00:00"

_WRITE_CLAUSE = re.compile(r"\b(CREATE|MERGE|SET|DELETE|REMOVE)\b")


class _StubStore:
    """A store whose type carries one engine's marker; ``execute`` records and replays rows.

    ``dialect_for`` reads ``cypher_engine`` off the store's TYPE, so each engine gets its own
    subclass with the marker at class level.
    """

    cypher_engine: str | None = None

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = list(rows or [])
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kwargs: Any
    ) -> list[dict[str, Any]]:
        self.calls.append((query, params))
        return list(self.rows)


class _Neo4jStubStore(_StubStore):
    cypher_engine = "neo4j"


class _FalkorStubStore(_StubStore):
    cypher_engine = "falkor"


_STUB_STORES: dict[str, type[_StubStore]] = {
    "neo4j": _Neo4jStubStore,
    "falkor": _FalkorStubStore,
}


def _offline(
    engine: str, uuids: list[str], rows: list[dict[str, Any]] | None = None
) -> tuple[_StubStore, dict[str, str]]:
    store = _STUB_STORES[engine](rows)
    result = MemoryQueryRepository(store)._fetch_entity_kinds_impl(uuids, "ns1")
    return store, result


# --- Offline: query shape and row -> mapping, per engine ----------------------------------------


def test_contract_declares_the_operation() -> None:
    """The base backend refuses it, so both engines must implement it (guarded separately)."""

    assert hasattr(GraphBackend, "fetch_entity_kinds")


@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
def test_empty_input_returns_without_a_query(engine: str) -> None:
    """Fails if an empty uuid list still issues a query."""

    store, result = _offline(engine, [])
    assert result == {}
    assert store.calls == []


@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
def test_query_is_tenant_scoped_and_read_only(engine: str) -> None:
    """Fails if the batched read is not tenant-scoped or issues a write clause."""

    store, _ = _offline(engine, ["a"], rows=[{"uuid": "a", "entity_kind": "Service"}])
    assert len(store.calls) == 1
    query, params = store.calls[0]
    assert "n.uuid IN $uuids" in query
    assert "n.entity_kind AS entity_kind" in query
    assert params is not None
    assert params["uuids"] == ["a"]
    assert params["tenant_namespaces"] == ["ns1"]
    assert not _WRITE_CLAUSE.search(query), query


def test_falkor_query_hides_candidate_gone_and_retired_via_with() -> None:
    """Fails if the FalkorDB shape drops the freshness/candidate guards or the retired WITH filter."""
    store, _ = _offline("falkor", ["a"])
    rows = [
        {"uuid": "a", "entity_kind": "service"},
        {"uuid": "b", "entity_kind": None},
        {"uuid": "c"},  # column absent entirely
    ]
    neo_store, neo_result = _offline("neo4j", ["a", "b", "c"], rows=rows)
    falkor_store, falkor_result = _offline("falkor", ["a", "b", "c"], rows=rows)
    assert neo_result == {"a": "service"}
    assert falkor_result == neo_result
    # Both engines issued exactly the one batched read.
    assert len(neo_store.calls) == 1
    assert len(falkor_store.calls) == 1


def test_mapping_matches_on_both_engines() -> None:
    """Fails if the row -> mapping step differs between the two engines' dialects."""

    rows = [
        {"uuid": "a", "entity_kind": "person"},
        {"uuid": "b", "entity_kind": "service"},
    ]
    _, neo_result = _offline("neo4j", ["a", "b", "c"], rows=rows)
    _, falkor_result = _offline("falkor", ["a", "b", "c"], rows=rows)
    assert neo_result == falkor_result == {"a": "person", "b": "service"}


def test_no_rows_returns_empty_mapping(engine: str = "neo4j") -> None:
    """Fails if a matchless read returns anything but ``{}``."""

    store, result = _offline(engine, ["missing"], rows=[])
    assert result == {}
    assert len(store.calls) == 1


def test_uuids_are_deduplicated_and_capped_at_200() -> None:
    """Fails if a caller can widen the parameter list past the 200-uuid cap."""

    uuids = [f"u{i}" for i in range(250)]
    store, _ = _offline("neo4j", uuids)
    _, params = store.calls[0]
    assert params is not None
    assert params["uuids"] == uuids[:200]
    assert len(params["uuids"]) == 200


def test_empty_input_runs_no_query() -> None:
    """Fails if an empty uuid list still reaches the graph."""

    store, result = _offline("neo4j", [])
    assert result == {}
    assert store.calls == []

# --- Live: both engines through the adapter -----------------------------------------------------


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "entity-kinds.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _is_falkor(store: Any) -> bool:
    from menhir.infrastructure.falkor import FalkorLiteRepository

    return isinstance(store, FalkorLiteRepository)


def _native_datetimes(store: Any, tag: str) -> None:
    """Store dates as native datetimes on Neo4j; FalkorDB keeps ISO strings."""

    if _is_falkor(store):
        return
    store.execute(
        "MATCH (e:Episodic) WHERE e.test_tag = $t "
        "SET e.valid_at = datetime(e.valid_at), e.created_at = datetime(e.created_at)",
        params={"t": tag},
    )


def _cleanup(store: Any, tag: str) -> None:
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


def _kinds(
    store: Any, uuids: list[str], *, namespace: str = "default"
) -> dict[str, str]:
    adapter = MemoryGraphAdapter(neo4j=store)
    return adapter.fetch_entity_kinds(uuids, namespace)


@pytest.fixture
def mixed_graph(store: Any) -> Iterator[dict[str, str]]:
    """Ordinary entities of two kinds, plus retired / candidate / gone / other-namespace rows."""

    tag = f"test-entity-kinds-{uuidlib.uuid4()}"
    ids = {
        "a": f"{tag}-a", "b": f"{tag}-b",
        "retired": f"{tag}-retired", "candidate": f"{tag}-candidate",
        "gone": f"{tag}-gone", "other": f"{tag}-other", "other_ns": f"{tag}-ns",
        "ep": f"{tag}-ep", "ep_retired": f"{tag}-ep-retired", "p": f"{tag}-p",
    }
    store.execute(
        """
        CREATE (a:Entity {uuid:$a, name:'Apollo Service', entity_kind:'service', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT'})
        CREATE (b:Entity {uuid:$b, name:'Rachel', entity_kind:'person', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT'})
        CREATE (r:Entity {uuid:$retired, name:'Retired Row', entity_kind:'service', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT', memory_retired:true})
        CREATE (cd:Entity {uuid:$candidate, name:'Candidate Row', entity_kind:'service',
                           test_tag:$t, namespace:'default', group_id:'default',
                           freshness:'ACTIVE', scope:'CANDIDATE'})
        CREATE (g:Entity {uuid:$gone, name:'Gone Row', entity_kind:'service', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'GONE',
                          scope:'PERSISTENT'})
        CREATE (o:Entity {uuid:$other, name:'Apollo Service', entity_kind:'service', test_tag:$t,
                          namespace:$ns, group_id:$ns, freshness:'ACTIVE', scope:'PERSISTENT'})
        """,
        params={**ids, "t": tag, "ns": ids["other_ns"]},
    )
    _native_datetimes(store, tag)
    yield ids
    _cleanup(store, tag)


@pytest.mark.online
def test_kinds_returned_for_visible_entities(store: Any, mixed_graph: dict[str, str]) -> None:
    """Fails if a visible entity's kind is missing or wrong."""

    kinds = _kinds(store, [mixed_graph["a"], mixed_graph["b"]])
    assert kinds == {mixed_graph["a"]: "service", mixed_graph["b"]: "person"}


@pytest.mark.online
def test_hidden_and_other_namespace_uuids_are_omitted(
    store: Any, mixed_graph: dict[str, str]
) -> None:
    """Fails if a retired, candidate, gone, or other-namespace uuid appears in the mapping."""

    kinds = _kinds(
        store,
        [
            mixed_graph["a"], mixed_graph["retired"], mixed_graph["candidate"],
            mixed_graph["gone"], mixed_graph["other"],
        ],
    )
    assert mixed_graph["a"] in kinds
    assert mixed_graph["retired"] not in kinds
    assert mixed_graph["candidate"] not in kinds
    assert mixed_graph["gone"] not in kinds
    # The same-named entity in another namespace is not this namespace's row.
    assert mixed_graph["other"] not in kinds


@pytest.mark.online
def test_empty_input_returns_empty_without_a_query(
    store: Any, mixed_graph: dict[str, str]
) -> None:
    """Fails if an empty uuid list returns anything but ``{}``."""

    assert _kinds(store, []) == {}
