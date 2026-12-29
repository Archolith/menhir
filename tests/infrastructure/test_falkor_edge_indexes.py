"""Facts of the first entity (node id 0) are found by range and full-text index after a restart."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

FACTS = 4
_FIRST_ENTITY_READS = {
    "labelled ends": "MATCH (n:Entity)-[e:RELATES_TO]->(m:Entity) WHERE e.group_id = 'g' RETURN e.uuid AS uuid",
    "outgoing": "MATCH (n:Entity {uuid: 'n0'})-[e:RELATES_TO]->() WHERE e.group_id = 'g' RETURN e.uuid AS uuid",
    "incoming": "MATCH (n:Entity {uuid: 'n0'})<-[e:RELATES_TO]-() WHERE e.group_id = 'g' RETURN e.uuid AS uuid",
}
OUT = [f"out{i}" for i in range(1, FACTS + 1)]
IN = [f"in{i}" for i in range(1, FACTS + 1)]
EXPECTED = {
    "labelled ends": sorted(IN + OUT),
    "outgoing": OUT,
    "incoming": IN,
}
_FULLTEXT_READ = (
    "CALL db.idx.fulltext.queryRelationships('RELATES_TO', 'f') YIELD relationship "
    "RETURN relationship.uuid AS uuid"
)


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
    yield file


def _reads(repo: Any) -> dict[str, list[str]]:
    return {
        name: sorted(row["uuid"] for row in repo.execute(query))
        for name, query in _FIRST_ENTITY_READS.items()
    }


@pytest.mark.online
def test_facts_of_the_first_entity_are_found_after_a_restart(path: Path) -> None:
    from menhir.infrastructure.falkor import FalkorLiteRepository

    for _restart in range(2):
        with FalkorLiteRepository(path) as repo:
            assert _reads(repo) == EXPECTED
            found = sorted(row["uuid"] for row in repo.execute(_FULLTEXT_READ))
            assert found == sorted(IN + OUT)


@pytest.mark.online
def test_opening_a_new_file_creates_no_graph(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    with FalkorLiteRepository(tmp_path / "new.rdb") as repo:
        assert repo._get_db().list_graphs() == []
