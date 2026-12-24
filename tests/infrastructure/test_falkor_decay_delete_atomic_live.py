"""Live FalkorDBLite checks for the atomic decay delete: guards, bridges, delete in one command.

``bridge_and_delete`` reads the decay gate, the eligible neighbours and the pair links, then
dispatches the guards, the bridge writes and the delete as ONE composed native command. A failure
in the delete therefore leaves no bridge edge behind, and a change between the reads and the
command trips the guard in the command. Every expectation is read back from the store; a wrapper
on ``repo.execute`` rewrites or mutates the graph just before the first DETACH DELETE query runs.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

pytestmark = pytest.mark.online

_OLD = "2024-01-01T00:00:00Z"
_NS = "default"


@pytest.fixture
def falkor_repo(tmp_path: Path) -> Iterator[Any]:
    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "x.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _seed(repo: Any, **props: Any) -> str:
    uid = str(uuid4())
    base = {
        "uuid": uid, "name": "n", "group_id": _NS, "namespace": _NS, "scope": "PERSISTENT",
        "freshness": "ACTIVE", "content": "the body", "summary": "s", "type": "SEMANTIC",
        "edge_count": 0, "sharpness": 0.05, "last_accessed": _OLD, "created_at": _OLD,
    }
    repo.execute("CREATE (n:Entity) SET n = $p", params={"p": {**base, **props}})
    return uid


def _gate(repo: Any, uid: str, sigs: list[str], rel_count: int) -> dict[str, Any]:
    return {
        "min_days": 90.0, "max_edge_count": 3, "max_sharpness": 0.1,
        "read_type": "SEMANTIC", "read_edge_count": 0, "read_sharpness": 0.05,
        "read_recency": "2024-06-01T00:00:00Z", "requires_target_date": False,
        "read_rel_count": rel_count, "read_rel_signatures": sigs,
    }


def _link_via(execute: Any, src: str, dst: str) -> None:
    execute(
        "MATCH (a:Entity {uuid:$a}), (b:Entity {uuid:$b}) "
        "CREATE (a)-[:RELATES_TO {weight: 0.5}]->(b)",
        params={"a": src, "b": dst},
    )


def _link(repo: Any, src: str, dst: str) -> None:
    _link_via(repo.execute, src, dst)


def _peer_gate(repo: Any, node: str, peers: list[str]) -> dict[str, Any]:
    """The gate read for one node->peer edge per entry of ``peers`` (duplicates included)."""
    sigs = [f"RELATES_TO|out|{peer}" for peer in peers]
    return _gate(repo, node, sigs, len(sigs))


def _seed_node_with_peers(repo: Any, peers: int) -> tuple[str, list[str]]:
    node = _seed(repo, freshness="COMPRESSED")
    ids = [_seed(repo) for _ in range(peers)]
    for peer in ids:
        _link(repo, node, peer)
    return node, ids


def _exists(repo: Any, uid: str) -> bool:
    rows = repo.execute(
        "MATCH (e:Entity {uuid:$u}) RETURN count(e) AS c", params={"u": uid}
    )
    return int(rows[0]["c"]) > 0


def _out_peers(repo: Any, node: str) -> list[str]:
    rows = repo.execute(
        "MATCH (n:Entity {uuid:$n})-[r:RELATES_TO]->(p:Entity) RETURN p.uuid AS uuid",
        params={"n": node},
    )
    return [str(row["uuid"]) for row in rows]


def _bridge_uuids(repo: Any, node: str) -> list[str]:
    rows = repo.execute(
        "MATCH ()-[r:RELATES_TO {bridged_from: $n}]->() RETURN r.uuid AS uuid",
        params={"n": node},
    )
    return [str(row["uuid"]) for row in rows]


def _bridge_rows(repo: Any, node: str) -> list[dict[str, Any]]:
    return list(repo.execute(
        "MATCH ()-[r:RELATES_TO {bridged_from: $n}]->() RETURN r.uuid AS uuid, "
        "r.type AS edge_type, r.weight AS weight, r.source AS source, r.scope AS scope",
        params={"n": node},
    ))


def _edges_between(repo: Any, a: str, b: str) -> int:
    rows = repo.execute(
        "MATCH (:Entity {uuid:$a})-[r:RELATES_TO]-(:Entity {uuid:$b}) RETURN count(r) AS c",
        params={"a": a, "b": b},
    )
    return int(rows[0]["c"])


def _intercept_delete(
    repo: Any, monkeypatch: pytest.MonkeyPatch, act: Callable[[Any, str], str]
) -> list[bool]:
    """Act once on the first query carrying DETACH DELETE; everything runs on the original."""
    real = repo.execute
    fired: list[bool] = []

    def wrapper(
        query: str, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        if not fired and "DETACH DELETE" in query:
            fired.append(True)
            query = act(real, query)
        return real(query, params, **kwargs)

    monkeypatch.setattr(repo, "execute", wrapper)
    return fired


def test_a_server_error_in_the_delete_leaves_no_bridge_and_the_node_intact(
    falkor_repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delete that raises after the bridges rolls the whole command back, bridges included."""
    node, [p1, p2] = _seed_node_with_peers(falkor_repo, 2)

    def rewrite(_real: Any, query: str) -> str:
        return query.replace(
            "DETACH DELETE n", "WITH n, 1 / n.edge_count AS boom DETACH DELETE n"
        )

    fired = _intercept_delete(falkor_repo, monkeypatch, rewrite)
    with pytest.raises(Exception, match="(?i)division by zero"):
        MemoryGraphAdapter(neo4j=falkor_repo).bridge_and_delete(
            node, **_peer_gate(falkor_repo, node, [p1, p2])
        )

    assert fired
    assert _bridge_uuids(falkor_repo, node) == []
    assert _exists(falkor_repo, node)
    assert sorted(_out_peers(falkor_repo, node)) == sorted([p1, p2])


def _case_rehydrated(repo: Any) -> tuple[str, dict[str, Any], Callable[[Any], None]]:
    node, [p1, p2] = _seed_node_with_peers(repo, 2)

    def mutate(execute: Any) -> None:
        execute(
            "MATCH (n:Entity {uuid:$u}) SET n.freshness = 'ACTIVE'", params={"u": node}
        )

    return node, _peer_gate(repo, node, [p1, p2]), mutate


def _case_neighbour_gone(repo: Any) -> tuple[str, dict[str, Any], Callable[[Any], None]]:
    node, [p1, p2] = _seed_node_with_peers(repo, 2)

    def mutate(execute: Any) -> None:
        execute("MATCH (n:Entity {uuid:$u}) SET n.freshness = 'GONE'", params={"u": p1})

    return node, _peer_gate(repo, node, [p1, p2]), mutate


def _case_pair_linked(repo: Any) -> tuple[str, dict[str, Any], Callable[[Any], None]]:
    node, [p1, p2] = _seed_node_with_peers(repo, 2)

    def mutate(execute: Any) -> None:
        _link_via(execute, p1, p2)

    return node, _peer_gate(repo, node, [p1, p2]), mutate


def _case_pair_unlinked(repo: Any) -> tuple[str, dict[str, Any], Callable[[Any], None]]:
    node, [p1, p2, p3] = _seed_node_with_peers(repo, 3)
    _link(repo, p1, p2)

    def mutate(execute: Any) -> None:
        execute(
            "MATCH (a:Entity {uuid:$a})-[r:RELATES_TO]-(b:Entity {uuid:$b}) DELETE r",
            params={"a": p1, "b": p2},
        )

    return node, _peer_gate(repo, node, [p1, p2, p3]), mutate


def _case_peer_swapped(repo: Any) -> tuple[str, dict[str, Any], Callable[[Any], None]]:
    node = _seed(repo, freshness="COMPRESSED")
    p1 = _seed(repo)
    p2 = _seed(repo)
    _link(repo, node, p1)
    _link(repo, node, p1)
    _link(repo, node, p2)

    def mutate(execute: Any) -> None:
        execute(
            "MATCH (:Entity {uuid:$n})-[r:RELATES_TO]->(:Entity {uuid:$p}) "
            "WITH r LIMIT 1 DELETE r",
            params={"n": node, "p": p1},
        )
        _link_via(execute, node, p2)

    return node, _peer_gate(repo, node, [p1, p1, p2]), mutate


_CASES: dict[str, Callable[[Any], tuple[str, dict[str, Any], Callable[[Any], None]]]] = {
    "rehydrated": _case_rehydrated,
    "neighbour_gone": _case_neighbour_gone,
    "pair_linked": _case_pair_linked,
    "pair_unlinked": _case_pair_unlinked,
    "peer_swapped": _case_peer_swapped,
}


@pytest.mark.parametrize("case", sorted(_CASES))
def test_a_change_before_the_command_vetoes_the_delete(
    falkor_repo: Any, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A change committed between the reads and the command trips its own guard and writes nothing."""
    node, gate, mutate = _CASES[case](falkor_repo)

    def act(real: Any, query: str) -> str:
        mutate(real)
        return query

    fired = _intercept_delete(falkor_repo, monkeypatch, act)
    result = MemoryGraphAdapter(neo4j=falkor_repo).bridge_and_delete(node, **gate)

    assert fired
    assert result["deleted"] == 0
    assert _bridge_uuids(falkor_repo, node) == []
    assert _exists(falkor_repo, node)


def test_zero_edges_deletes_the_node_without_bridges(falkor_repo: Any) -> None:
    node = _seed(falkor_repo, freshness="COMPRESSED")

    result = MemoryGraphAdapter(neo4j=falkor_repo).bridge_and_delete(
        node, **_peer_gate(falkor_repo, node, [])
    )

    assert result["deleted"] == 1
    assert result["edges_bridged"] == 0
    assert result["bridge_uuids"] == []
    assert not _exists(falkor_repo, node)


def test_three_neighbours_bridge_only_unlinked_pairs(falkor_repo: Any) -> None:
    node, [p1, p2, p3] = _seed_node_with_peers(falkor_repo, 3)
    _link(falkor_repo, p1, p2)

    result = MemoryGraphAdapter(neo4j=falkor_repo).bridge_and_delete(
        node, **_peer_gate(falkor_repo, node, [p1, p2, p3])
    )

    assert result["deleted"] == 1
    assert result["edges_bridged"] == 2
    stored = _bridge_uuids(falkor_repo, node)
    assert sorted(result["bridge_uuids"]) == sorted(stored)
    assert len(stored) == 2
    assert _edges_between(falkor_repo, p1, p2) == 1
    assert not _exists(falkor_repo, node)
    rows = _bridge_rows(falkor_repo, node)
    assert len(rows) == 2
    for row in rows:
        assert row["edge_type"] == "bridged"
        assert row["weight"] == 1.0
        assert row["source"] == "system-derived"
        assert row["scope"] == "PERSISTENT"


def test_twenty_neighbours_bridge_every_pair(falkor_repo: Any) -> None:
    node, peers = _seed_node_with_peers(falkor_repo, 20)

    result = MemoryGraphAdapter(neo4j=falkor_repo).bridge_and_delete(
        node, **_peer_gate(falkor_repo, node, peers)
    )

    assert result["deleted"] == 1
    assert result["edges_bridged"] == 190
    stored = _bridge_uuids(falkor_repo, node)
    assert set(result["bridge_uuids"]) == set(stored)
    assert len(stored) == 190
    assert not _exists(falkor_repo, node)


def test_twenty_one_neighbours_is_refused_over_the_cap(falkor_repo: Any) -> None:
    node, peers = _seed_node_with_peers(falkor_repo, 21)

    result = MemoryGraphAdapter(neo4j=falkor_repo).bridge_and_delete(
        node, **_peer_gate(falkor_repo, node, peers)
    )

    assert result["reason"] == "bridge_cap_exceeded"
    assert result["deleted"] == 0
    assert _bridge_uuids(falkor_repo, node) == []
    assert _exists(falkor_repo, node)
    assert sorted(_out_peers(falkor_repo, node)) == sorted(peers)
