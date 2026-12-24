"""S1 W2 online counterexamples on Neo4j and embedded FalkorDBLite (no LLM, no datetime()).

A rederive_pending (erased) node is never touched by a rehydrate, text or state flip, and the
state read always returns an integer fence epoch so the G-copy epoch check cannot be disabled.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

pytestmark = pytest.mark.online


@pytest.fixture(params=["neo4j", "falkor"])
def engine_repo(request, tmp_path):
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "w2.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _seed_compressed(repo: Any, **extra: Any) -> str:
    uid = str(uuid4())
    repo.execute(
        """
        CREATE (:Entity {uuid:$u, name:'n', group_id:'ns-w2', namespace:'ns-w2', scope:'PERSISTENT',
                         freshness:'COMPRESSED', content:'gist', summary:'s',
                         original_content:'the body'})
        """,
        params={"u": uid},
    )
    for key, value in extra.items():
        repo.execute(f"MATCH (e:Entity {{uuid:$u}}) SET e.{key} = $v", params={"u": uid, "v": value})
    return uid


def _freshness(repo: Any, uid: str) -> str:
    return repo.execute(
        "MATCH (e:Entity {uuid:$u}) RETURN e.freshness AS f", params={"u": uid}
    )[0]["f"]


def test_a_state_flip_refuses_a_rederive_pending_node(engine_repo) -> None:
    """Fails on main: the rederive_pending guard sat inside the text-copying branch only."""
    uid = _seed_compressed(engine_repo, rederive_pending=True)

    assert MemoryGraphAdapter(neo4j=engine_repo).complete_rehydration(
        uid, read_summary="gist", read_base="the body", read_epoch=0) is False
    assert _freshness(engine_repo, uid) == "COMPRESSED"


def test_the_state_read_returns_an_integer_epoch_and_flags_the_pending_node(engine_repo) -> None:
    """Fails on Neo4j main: head(COLLECT{...}) is null when no fence node exists."""
    live = _seed_compressed(engine_repo)
    pending = _seed_compressed(engine_repo, rederive_pending=True)
    repo = MemoryGraphAdapter(neo4j=engine_repo)

    state = repo.fetch_rehydration_state(live)
    assert state["found"] is True and state["rederive_pending"] is False
    assert isinstance(state["fence_epoch"], int)
    assert repo.fetch_rehydration_state(pending)["rederive_pending"] is True
    assert repo.fetch_rehydration_state(str(uuid4()))["found"] is False


def test_a_moved_epoch_refuses_the_restore_even_when_no_fence_node_existed(engine_repo) -> None:
    uid = _seed_compressed(engine_repo)
    repo = MemoryGraphAdapter(neo4j=engine_repo)
    read_epoch = repo.fetch_rehydration_state(uid)["fence_epoch"]
    engine_repo.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: 'ns-w2'}) SET f.erasure_epoch = 1"
    )

    assert repo.complete_rehydration(
        uid, "the body", read_summary="gist", read_base="the body", read_epoch=read_epoch) is False
    assert _freshness(engine_repo, uid) == "COMPRESSED"
