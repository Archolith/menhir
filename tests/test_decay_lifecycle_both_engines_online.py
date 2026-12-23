"""S1 W35/W36/W8 online counterexamples on Neo4j and embedded FalkorDBLite.

compress_node refuses an exempt node and a moved epoch; update_sharpness and complete_rehydration
refuse a memory-retired node; bridge_and_delete holds the node's real fence key and refuses a
parallel-edge swap (multiset fingerprint).
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

pytestmark = pytest.mark.online

_OLD = "2024-01-01T00:00:00Z"
_NS = "default"


@pytest.fixture(params=["neo4j", "falkor"])
def engine_repo(request, tmp_path):
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "w35.rdb")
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


def _prop(repo: Any, uid: str, key: str) -> Any:
    return repo.execute(
        f"MATCH (e:Entity {{uuid:$u}}) RETURN e.{key} AS v", params={"u": uid}
    )[0]["v"]


def _exists(repo: Any, uid: str) -> bool:
    return repo.execute(
        "MATCH (e:Entity {uuid:$u}) RETURN count(e) AS c", params={"u": uid}
    )[0]["c"] > 0


def test_compress_refuses_an_exempt_node_and_compresses_a_plain_one(engine_repo) -> None:
    adapter = MemoryGraphAdapter(neo4j=engine_repo)
    exempt = _seed(engine_repo, decay_exempt=True)
    plain = _seed(engine_repo)

    assert adapter.compress_node(exempt, "gist", read_content="the body",
                                 min_days_since_accessed=30.0, read_epoch=0) is False
    assert _prop(engine_repo, exempt, "freshness") == "ACTIVE"
    assert adapter.compress_node(plain, "gist", read_content="the body",
                                 min_days_since_accessed=30.0, read_epoch=0) is True
    assert _prop(engine_repo, plain, "freshness") == "COMPRESSED"


def test_compress_refuses_when_the_epoch_moved_since_the_read(engine_repo) -> None:
    adapter = MemoryGraphAdapter(neo4j=engine_repo)
    uid = _seed(engine_repo)
    engine_repo.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $k}) SET f.erasure_epoch = 1",
        params={"k": _NS},
    )

    assert adapter.compress_node(uid, "gist", read_content="the body",
                                 min_days_since_accessed=30.0, read_epoch=0) is False
    assert _prop(engine_repo, uid, "content") == "the body"
    assert adapter.compress_node(uid, "gist", read_content="the body",
                                 min_days_since_accessed=30.0, read_epoch=1) is True


def test_update_sharpness_skips_a_memory_retired_node(engine_repo) -> None:
    """Fails on base: the sharpness write ignored the retired marker."""
    adapter = MemoryGraphAdapter(neo4j=engine_repo)
    retired = _seed(engine_repo, memory_retired=True)
    live = _seed(engine_repo)

    assert adapter.update_sharpness(retired, 0.9) is False
    assert _prop(engine_repo, retired, "sharpness") == 0.05
    assert adapter.update_sharpness(live, 0.9) is True
    assert _prop(engine_repo, live, "sharpness") == 0.9


@pytest.mark.parametrize("with_text", [False, True])
def test_complete_rehydration_skips_a_memory_retired_node(engine_repo, with_text) -> None:
    """Fails on base: a retired COMPRESSED node was flipped ACTIVE."""
    adapter = MemoryGraphAdapter(neo4j=engine_repo)
    retired = _seed(engine_repo, freshness="COMPRESSED", content="gist",
                    original_content="the body", memory_retired=True)
    live = _seed(engine_repo, freshness="COMPRESSED", content="gist", original_content="the body")
    text = "merged" if with_text else None

    assert adapter.complete_rehydration(
        retired, text, read_summary="gist", read_base="the body", read_epoch=0) is False
    assert _prop(engine_repo, retired, "freshness") == "COMPRESSED"
    assert adapter.complete_rehydration(
        live, text, read_summary="gist", read_base="the body", read_epoch=0) is True
    assert _prop(engine_repo, live, "freshness") == "ACTIVE"


def _gate(repo: Any, uid: str, sigs: list[str], rel_count: int) -> dict[str, Any]:
    return {
        "min_days": 90.0, "max_edge_count": 3, "max_sharpness": 0.1,
        "read_type": "SEMANTIC", "read_edge_count": 0, "read_sharpness": 0.05,
        "read_recency": "2024-06-01T00:00:00Z", "requires_target_date": False,
        "read_rel_count": rel_count, "read_rel_signatures": sigs,
    }


def _link(repo: Any, src: str, dst: str) -> None:
    repo.execute(
        "MATCH (a:Entity {uuid:$a}), (b:Entity {uuid:$b}) CREATE (a)-[:RELATES_TO {weight: 0.5}]->(b)",
        params={"a": src, "b": dst},
    )


def test_bridge_and_delete_refuses_a_parallel_edge_swap(engine_repo) -> None:
    """Fails on base: the fingerprint was a set, so two edges to p1 equalled one to p1 + one to p2."""
    adapter = MemoryGraphAdapter(neo4j=engine_repo)
    node = _seed(engine_repo, freshness="COMPRESSED")
    p1 = _seed(engine_repo)
    p2 = _seed(engine_repo)
    _link(engine_repo, node, p1)
    _link(engine_repo, node, p1)
    sigs = sorted([f"RELATES_TO|out|{p1}", f"RELATES_TO|out|{p1}"])
    engine_repo.execute(
        "MATCH (:Entity {uuid:$n})-[r:RELATES_TO]->(:Entity {uuid:$p}) "
        "WITH r LIMIT 1 DELETE r", params={"n": node, "p": p1})
    _link(engine_repo, node, p2)

    result = adapter.bridge_and_delete(node, **_gate(engine_repo, node, sigs, 2))

    assert result["deleted"] == 0
    assert _exists(engine_repo, node)


def test_bridge_and_delete_deletes_when_the_multiset_matches(engine_repo) -> None:
    adapter = MemoryGraphAdapter(neo4j=engine_repo)
    node = _seed(engine_repo, freshness="COMPRESSED")
    p1 = _seed(engine_repo)
    _link(engine_repo, node, p1)
    _link(engine_repo, node, p1)
    sigs = [f"RELATES_TO|out|{p1}", f"RELATES_TO|out|{p1}"]

    result = adapter.bridge_and_delete(node, **_gate(engine_repo, node, sigs, 2))

    assert result["deleted"] == 1, result
    assert not _exists(engine_repo, node)


def test_session_consolidation_skips_a_memory_retired_node(engine_repo) -> None:
    """Fails on base: a retired SESSION node was listed and promoted."""
    adapter = MemoryGraphAdapter(neo4j=engine_repo)
    retired = _seed(engine_repo, scope="SESSION", memory_retired=True)
    live = _seed(engine_repo, scope="SESSION")

    listed = {row["uuid"] for row in adapter.fetch_session_entities()}
    assert live in listed and retired not in listed

    promoted = adapter.promote_to_persistent([retired, live])
    assert live in promoted and retired not in promoted
    assert _prop(engine_repo, retired, "scope") == "SESSION"


def test_falkor_bridge_and_delete_holds_the_nodes_real_fence_key(tmp_path, monkeypatch) -> None:
    """Fails on base: hold() received one string, i.e. one lock per character of 'decay:<uuid>'."""
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "w35-lock.rdb")
    try:
        held: list[list[str]] = []
        real_hold = repo.fence_locks.hold

        def spy(keys, **kwargs):
            held.append(list(keys))
            return real_hold(keys, **kwargs)

        monkeypatch.setattr(repo.fence_locks, "hold", spy)
        node = _seed(repo, freshness="COMPRESSED")

        MemoryGraphAdapter(neo4j=repo).bridge_and_delete(node, **_gate(repo, node, [], 0))

        assert held == [[_NS]]
    finally:
        repo.close()
