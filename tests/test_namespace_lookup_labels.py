"""``fetch_node_namespaces`` looks Entity uuids up by label first, then falls back to an unlabelled query.

Offline: a scripted store records each query and its params; both backends share the contract.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.infrastructure.falkor_backend.backend_reads import BackendReadsMixin as FalkorReads
from menhir.infrastructure.neo4j_backend.backend_reads import BackendReadsMixin as Neo4jReads

pytestmark = pytest.mark.unit


class _Store:
    """Answers the labelled query from ``entities`` and the unlabelled one from ``others``."""

    def __init__(self, entities: list[dict[str, Any]], others: list[dict[str, Any]]) -> None:
        self.entities = entities
        self.others = others
        self.calls: list[tuple[str, list[str]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        uuids = list((params or {})["uuids"])
        self.calls.append((query, uuids))
        pool = self.entities if "(n:Entity)" in query else self.others
        return [r for r in pool if r["uuid"] in uuids]


def _reads(cls: type, store: _Store) -> Any:
    class _Reads(cls):  # type: ignore[misc]
        def __init__(self) -> None:
            self._store = store

    return _Reads()


@pytest.fixture(params=[Neo4jReads, FalkorReads], ids=["neo4j", "falkor"])
def backend_cls(request: pytest.FixtureRequest) -> type:
    return request.param


def test_all_entities_run_one_labelled_query(backend_cls: type) -> None:
    store = _Store([{"uuid": "a", "namespace": "ns-a"}, {"uuid": "b", "namespace": "ns-b"}], [])

    result = _reads(backend_cls, store).fetch_node_namespaces(["a", "b", "a"])

    assert result == {"a": "ns-a", "b": "ns-b"}
    assert len(store.calls) == 1
    assert "(n:Entity)" in store.calls[0][0]
    assert store.calls[0][1] == ["a", "b"]


def test_non_entity_uuid_is_looked_up_by_second_query(backend_cls: type) -> None:
    store = _Store([{"uuid": "a", "namespace": "ns-a"}], [{"uuid": "ep", "namespace": "ns-ep"}])

    result = _reads(backend_cls, store).fetch_node_namespaces(["a", "ep"])

    assert result == {"a": "ns-a", "ep": "ns-ep"}
    assert len(store.calls) == 2
    assert "(n:Entity)" not in store.calls[1][0]
    assert store.calls[1][1] == ["ep"]


def test_entity_without_namespace_falls_back_to_group_id(backend_cls: type) -> None:
    # The query coalesces namespace and group_id; the store returns the coalesced value.
    store = _Store([{"uuid": "a", "namespace": "group-1"}], [])

    assert _reads(backend_cls, store).fetch_node_namespaces(["a"]) == {"a": "group-1"}
    assert "coalesce(n.namespace, n.group_id)" in store.calls[0][0]
    assert len(store.calls) == 1


@pytest.mark.parametrize("stored", ["", None])
def test_entity_without_any_namespace_does_not_scan_every_node(backend_cls: type, stored: str | None) -> None:
    store = _Store([{"uuid": "a", "namespace": "ns-a"}, {"uuid": "d", "namespace": stored}], [])

    assert _reads(backend_cls, store).fetch_node_namespaces(["a", "d"]) == {"a": "ns-a"}
    assert len(store.calls) == 1


def test_empty_input_runs_no_query(backend_cls: type) -> None:
    store = _Store([], [])

    assert _reads(backend_cls, store).fetch_node_namespaces(["", ""]) == {}
    assert store.calls == []
