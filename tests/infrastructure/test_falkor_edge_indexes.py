"""Relationship indexes are rebuilt when a FalkorDB file is opened (FalkorDB#3512)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure import falkor_edge_indexes
from menhir.infrastructure.falkor_edge_indexes import rebuild_edge_indexes

DATABASE = "menhir"
KEY = f"menhir:internal:edge-index-rebuild:v1:{DATABASE}"
INSTALLED = {
    "MENTIONS": {"RANGE": ["group_id", "uuid"], "FULLTEXT": []},
    "RELATES_TO": {"RANGE": ["group_id", "uuid"], "FULLTEXT": ["fact", "group_id"]},
}


class FakeGraph:
    """Index DDL only; ``fail_at`` stops before that statement, as a killed process would."""

    def __init__(self, indexes: dict[str, dict[str, list[str]]]) -> None:
        self.indexes = {
            label: {kind: set(props) for kind, props in kinds.items()} for label, kinds in indexes.items()
        }
        self.ddl: list[str] = []
        self.fail_at: int | None = None
        self.status = "OPERATIONAL"
        self.plan_at_first_drop: str | None = None
        self.keys: dict[str, str] = {}

    def query(self, q: str) -> SimpleNamespace:
        if "status" in q:
            return SimpleNamespace(result_set=[[self.status] for _ in self.indexes])
        if q.startswith("CALL"):
            rows = []
            for label, kinds in self.indexes.items():
                props = {prop for values in kinds.values() for prop in values}
                if props:
                    rows.append([label, {p: [k for k, v in kinds.items() if p in v] for p in props}])
            return SimpleNamespace(result_set=rows)
        if self.fail_at == len(self.ddl):
            raise ConnectionError("stopped")
        if not self.ddl:
            self.plan_at_first_drop = self.keys.get(KEY)
        self.ddl.append(q)
        kind = "FULLTEXT" if "FULLTEXT" in q else "RANGE"
        label = re.search(r"\[e:(\w+)\]", q).group(1)  # type: ignore[union-attr]
        props = set(re.findall(r"e\.(\w+)", q))
        target = self.indexes.setdefault(label, {}).setdefault(kind, set())
        if q.startswith("DROP"):
            assert props <= target
            target -= props
        else:
            assert not props & target, "FalkorDB refuses an index that already exists"
            target |= props
        return SimpleNamespace(result_set=[])


def _db(graph: FakeGraph, *, exists: bool = True) -> Any:
    def select_graph(_name: str) -> FakeGraph:
        assert exists, "querying a missing graph creates it"
        return graph

    client = SimpleNamespace(
        exists=lambda _name: int(exists),
        get=graph.keys.get,
        set=graph.keys.__setitem__,
        delete=lambda name: graph.keys.pop(name, None),
    )
    return SimpleNamespace(client=client, select_graph=select_graph)


def _installed(graph: FakeGraph) -> dict[str, dict[str, list[str]]]:
    return {
        label: {kind: sorted(kinds.get(kind, set())) for kind in ("RANGE", "FULLTEXT")}
        for label, kinds in graph.indexes.items()
    }


@pytest.mark.unit
def test_every_kind_of_a_type_is_dropped_before_any_is_created() -> None:
    graph = FakeGraph(INSTALLED)

    assert rebuild_edge_indexes(_db(graph), DATABASE) == 2

    first_create = next(i for i, q in enumerate(graph.ddl) if q.startswith("CREATE"))
    assert first_create == 6
    assert all(q.startswith("CREATE") for q in graph.ddl[first_create:])
    assert _installed(graph) == INSTALLED
    assert graph.keys == {}


@pytest.mark.unit
@pytest.mark.parametrize("stopped_at", range(9))
def test_an_interrupted_rebuild_is_finished_by_the_next_open(stopped_at: int) -> None:
    graph = FakeGraph(INSTALLED)
    graph.fail_at = stopped_at
    with pytest.raises(ConnectionError):
        rebuild_edge_indexes(_db(graph), DATABASE)

    graph.fail_at = None
    rebuild_edge_indexes(_db(graph), DATABASE)

    assert _installed(graph) == INSTALLED
    assert graph.keys == {}


@pytest.mark.unit
def test_the_plan_is_stored_before_the_first_drop() -> None:
    graph = FakeGraph(INSTALLED)

    rebuild_edge_indexes(_db(graph), DATABASE)

    assert json.loads(graph.plan_at_first_drop or "null") == INSTALLED


@pytest.mark.unit
def test_a_new_file_stays_empty() -> None:
    graph = FakeGraph({})

    assert rebuild_edge_indexes(_db(graph, exists=False), DATABASE) == 0
    assert rebuild_edge_indexes(_db(graph), DATABASE) == 0
    assert (graph.ddl, graph.keys) == ([], {})


@pytest.mark.unit
def test_a_type_with_an_unknown_index_kind_is_left_alone() -> None:
    graph = FakeGraph({**INSTALLED, "NEAR": {"RANGE": ["uuid"], "VECTOR": ["embedding"]}})

    assert rebuild_edge_indexes(_db(graph), DATABASE) == 2
    assert not [q for q in graph.ddl if "NEAR" in q]


@pytest.mark.unit
@pytest.mark.parametrize(("label", "prop"), [("LIVES IN", "uuid"), ("NEAR", "place name")])
def test_a_type_with_an_unsupported_name_is_left_alone(label: str, prop: str) -> None:
    graph = FakeGraph({**INSTALLED, label: {"RANGE": [prop]}})

    assert rebuild_edge_indexes(_db(graph), DATABASE) == 2
    assert not [q for q in graph.ddl if label in q]
    assert _installed(graph) == {**INSTALLED, label: {"RANGE": [prop], "FULLTEXT": []}}
    assert graph.keys == {}


@pytest.mark.unit
def test_a_stalled_build_fails_the_open_and_keeps_the_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(falkor_edge_indexes, "_STALL_S", 0.0)
    graph = FakeGraph(INSTALLED)
    graph.status = "[Indexing] 1/9: UNDER CONSTRUCTION"

    with pytest.raises(RuntimeError, match="did not finish"):
        rebuild_edge_indexes(_db(graph), DATABASE)
    assert KEY in graph.keys


FACTS = 4
# No undirected read: FalkorDB answers those in one direction only, with or without a restart.
_FIRST_ENTITY_READS = {
    "labelled ends": "MATCH (n:Entity)-[e:RELATES_TO]->(m:Entity) WHERE e.group_id = 'g' RETURN e.uuid AS uuid",
    "outgoing": "MATCH (n:Entity {uuid: 'n0'})-[e:RELATES_TO]->() WHERE e.group_id = 'g' RETURN e.uuid AS uuid",
    "incoming": "MATCH (n:Entity {uuid: 'n0'})<-[e:RELATES_TO]-() WHERE e.group_id = 'g' RETURN e.uuid AS uuid",
}


@pytest.fixture
def path(tmp_path: Path) -> Iterator[Path]:
    """A closed database whose first node has facts in both directions, with the real indexes."""
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from tests._falkor_indexes import build_installed_indexes

    file = tmp_path / "edge-indexes.rdb"
    with FalkorLiteRepository(file) as repo:
        repo.execute(f"UNWIND range(0, {FACTS}) AS i CREATE (:Entity {{uuid: 'n' + toString(i), group_id: 'g'}})")
        repo.execute(
            f"UNWIND range(1, {FACTS}) AS i MATCH (a:Entity {{uuid: 'n0'}}), (b:Entity {{uuid: 'n' + toString(i)}}) "
            "CREATE (a)-[:RELATES_TO {uuid: 'out' + toString(i), group_id: 'g', name: 'r', fact: 'f'}]->(b) "
            "CREATE (b)-[:RELATES_TO {uuid: 'in' + toString(i), group_id: 'g', name: 'r', fact: 'f'}]->(a)"
        )
        build_installed_indexes(repo)
        repo.execute("CREATE FULLTEXT INDEX FOR ()-[e:RELATES_TO]-() ON (e.name, e.fact, e.group_id)")
        falkor_edge_indexes._wait_until_built(repo._get_db().select_graph(repo.database))
    yield file


def _reads(repo: Any) -> dict[str, list[str]]:
    return {
        name: sorted(row["uuid"] for row in repo.execute(query))
        for name, query in _FIRST_ENTITY_READS.items()
    }


def _edge_indexes(repo: Any) -> Any:
    return falkor_edge_indexes._current(repo._get_db().select_graph(repo.database))


OUT = [f"out{i}" for i in range(1, FACTS + 1)]
IN = [f"in{i}" for i in range(1, FACTS + 1)]
EXPECTED = {
    "labelled ends": sorted(IN + OUT),
    "outgoing": OUT,
    "incoming": IN,
}


@pytest.mark.online
def test_facts_of_the_first_entity_are_found_after_a_restart(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.infrastructure import falkor

    with monkeypatch.context() as without_rebuild:
        without_rebuild.setattr(falkor, "rebuild_edge_indexes", lambda *_: 0)
        with falkor.FalkorLiteRepository(path) as repo:
            before = _edge_indexes(repo)
            # If this ever holds, FalkorDB#3512 is fixed and the rebuild can go.
            assert _reads(repo) != EXPECTED

    for _restart in range(2):
        with falkor.FalkorLiteRepository(path) as repo:
            assert _reads(repo) == EXPECTED
            assert _edge_indexes(repo) == before
            assert not repo._get_db().client.exists(KEY)
    assert before["RELATES_TO"]["FULLTEXT"] == ["fact", "group_id", "name"]


@pytest.mark.online
def test_a_rebuild_saved_halfway_is_finished_on_the_next_open(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.infrastructure import falkor

    with monkeypatch.context() as stopped:
        stopped.setattr(falkor, "rebuild_edge_indexes", lambda *_: 0)
        with falkor.FalkorLiteRepository(path) as repo:
            before = _edge_indexes(repo)
            # What a snapshot taken after the drops of an interrupted rebuild holds.
            db = repo._get_db()
            real, statements = db.select_graph(repo.database), []

            def query(q: str) -> Any:
                if q.startswith("CREATE"):
                    raise ConnectionError("stopped")
                statements.append(q)
                return real.query(q)

            halfway = SimpleNamespace(
                client=db.client, select_graph=lambda _name: SimpleNamespace(query=query)
            )
            with pytest.raises(ConnectionError):
                rebuild_edge_indexes(halfway, repo.database)
            assert [q for q in statements if q.startswith("DROP")]
            assert _edge_indexes(repo) == {}

    with falkor.FalkorLiteRepository(path) as repo:
        assert _edge_indexes(repo) == before
        assert _reads(repo) == EXPECTED




@pytest.mark.online
def test_opening_a_new_file_creates_no_graph(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    with FalkorLiteRepository(tmp_path / "new.rdb") as repo:
        assert repo._get_db().list_graphs() == []
