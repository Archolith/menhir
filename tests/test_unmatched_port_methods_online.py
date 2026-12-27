"""Online proof of the read-only unmatched-uuid port methods (#895 PR 3).

Runs only with ``--run-online``: each read is checked against the stood-up TEST Neo4j
(:7688) and against the embedded FalkorDB.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from tests._falkor_indexes import build_installed_indexes

pytestmark = pytest.mark.online


class _Rig:
    def __init__(self, repo: Any, prefix: str) -> None:
        self.repo = repo
        self.adapter = MemoryGraphAdapter(neo4j=repo)
        self.prefix = prefix

    def uid(self, name: str) -> str:
        return f"{self.prefix}-{name}"


@pytest.fixture(params=["neo4j", "falkor"])
def rig(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_Rig]:
    prefix = f"unmatched-{uuidlib.uuid4().hex[:8]}"
    if request.param == "neo4j":
        yield _Rig(request.getfixturevalue("test_neo4j_repo"), prefix)
    else:
        pytest.importorskip("redislite.falkordb_client")
        repo = FalkorLiteRepository(
            tmp_path / "unmatched.rdb", database="menhir_unmatched_port_methods_test"
        )
        try:
            build_installed_indexes(repo)
            yield _Rig(repo, prefix)
        finally:
            repo.close(force=True)


def _entity(
    rig: _Rig, uuid: str, *, ns: str, created_at: str | None = None
) -> None:
    props = "uuid: $u, namespace: $ns, group_id: $ns"
    params: dict[str, object] = {"u": uuid, "ns": ns}
    if created_at is not None:
        props += ", created_at: $at"
        params["at"] = created_at
    rig.repo.execute(f"CREATE (n:Entity {{{props}}})", params=params)


def _episodic(
    rig: _Rig,
    uuid: str,
    *,
    ns: str,
    reserved: list[str] | None = None,
    resolved: str | None = None,
    created_at: str | None = None,
) -> None:
    props = "uuid: $u, namespace: $ns, group_id: $ns"
    params: dict[str, object] = {
        "u": uuid,
        "ns": ns,
        "t": list(reserved or []),
        "r": resolved,
    }
    if created_at is not None:
        props += ", created_at: $at"
        params["at"] = created_at
    rig.repo.execute(
        f"CREATE (n:Episodic {{{props}}}) "
        "SET n.reserved_twin_uuids = $t, n.resolved_episode_uuid = $r",
        params=params,
    )


def _relationship(rig: _Rig, left: str, right: str, edge: str, *, rel_type: str) -> None:
    rig.repo.execute(
        f"MATCH (a:Entity {{uuid: $a}}), (b:Entity {{uuid: $b}}) "
        f"CREATE (a)-[r:{rel_type} {{uuid: $edge}}]->(b)",
        params={"a": left, "b": right, "edge": edge},
    )


def test_live_relationship_uuids_finds_any_relationship_type(rig: _Rig) -> None:
    left = rig.uid("left")
    right = rig.uid("right")
    custom = rig.uid("custom-edge")
    relates = rig.uid("relates-edge")
    _entity(rig, left, ns=rig.prefix)
    _entity(rig, right, ns=rig.prefix)
    _relationship(rig, left, right, custom, rel_type="CUSTOM_EDGE")
    _relationship(rig, right, left, relates, rel_type="RELATES_TO")

    assert rig.adapter.live_relationship_uuids(
        [custom, relates, left, rig.uid("missing")]
    ) == {custom, relates}


def test_reserved_episode_uuids_among_finds_values_in_another_namespace(
    rig: _Rig,
) -> None:
    twin = rig.uid("twin")
    resolved = rig.uid("resolved")
    queue_ns = f"{rig.prefix}-queue"
    other_ns = f"{rig.prefix}-other"
    _entity(rig, twin, ns=other_ns)
    _entity(rig, resolved, ns=other_ns)
    _episodic(rig, rig.uid("queue"), ns=queue_ns, reserved=[twin], resolved=resolved)

    assert rig.adapter.reserved_episode_uuids_among(
        [twin, resolved, rig.uid("missing")]
    ) == {twin, resolved}


def test_oldest_item_created_at_returns_oldest_entity_or_episodic(rig: _Rig) -> None:
    oldest = "2019-01-02T03:04:05Z"
    rig.repo.execute("MATCH (n) DETACH DELETE n")
    _entity(
        rig,
        rig.uid("newer-entity"),
        ns=rig.prefix,
        created_at="2022-06-01T00:00:00Z",
    )
    _episodic(rig, rig.uid("oldest-episode"), ns=rig.prefix, created_at=oldest)
    _entity(rig, rig.uid("undated-entity"), ns=rig.prefix)

    assert rig.adapter.oldest_item_created_at() == oldest


def test_empty_graph_answers_empty_sets_and_none(rig: _Rig) -> None:
    rig.repo.execute("MATCH (n) DETACH DELETE n")
    missing = rig.uid("missing")

    assert rig.adapter.live_relationship_uuids([missing]) == set()
    assert rig.adapter.reserved_episode_uuids_among([missing]) == set()
    assert rig.adapter.oldest_item_created_at() is None
