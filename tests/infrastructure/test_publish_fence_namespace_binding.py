"""Online tests for namespace binding in the publish fence (run_fenced, requeue_fenced, execute_copy_fenced).

Plan: menhir-erasure-rebuild-plan-v2 sections 2.2 and 3.2; P4 design note, "Fence side".

The fence key is always taken from the queue node (or Entity) and never from the claim or a
"default" fallback. A mismatched claim is refused before any write; a blank claim is refused;
requeue_fenced checks the queue node's fence for erasing_ops and markers; execute_copy_fenced
binds the copy to the source's namespace and never falls back to "default".
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.publish_fence import (
    ClaimFence,
    CopyFenced,
    FenceLost,
    execute_copy_fenced,
    requeue_fenced,
    run_fenced,
)


STARTED = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture(params=["neo4j", "falkor"])
def erasure_repo(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[Neo4jRepository | FalkorLiteRepository]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        repo = FalkorLiteRepository(tmp_path / "x.rdb")
        try:
            yield repo
        finally:
            repo.close()


def _seed_queue_and_fences(
    repo: Any,
    ns: str,
    q_uuid: str,
    erasing_ops: list[str] | None = None,
) -> None:
    """Seed a queue node and its namespace fence with optional erasing ops."""
    repo.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "ON CREATE SET f.generation = 0 "
        "SET f.erasure_epoch = 0, f.erasing_ops = $erasing_ops",
        {"ns": ns, "erasing_ops": erasing_ops or []},
    )
    repo.execute(
        "CREATE (q:Episodic {uuid: $q, namespace: $ns, processing_state: 'ENRICHING', "
        "processing_owner: $owner, processing_started_at: $started, "
        "reserved_twin_uuids: []})",
        {"q": q_uuid, "ns": ns, "owner": "worker", "started": encode_instant(STARTED) if isinstance(repo, FalkorLiteRepository) else STARTED},
    )


@pytest.mark.online
def test_run_fenced_namespace_mismatch(erasure_repo) -> None:
    """Old code locked the claim's namespace and could apply a statement to a different node."""
    repo = erasure_repo
    tag = f"pf-{uuid4().hex[:8]}"
    ns_a = f"{tag}-A"
    ns_b = f"{tag}-B"
    q_uuid = f"{tag}-q"
    _seed_queue_and_fences(repo, ns_b, q_uuid, erasing_ops=["op"])
    claim = ClaimFence(q_uuid, "worker", STARTED, ns_a, "twin")
    statements = [("MATCH (n) SET n.test = 1 RETURN count(n) AS c", {})]
    with pytest.raises(FenceLost) as exc:
        run_fenced(repo, claim, None, statements)
    assert exc.value.reason == "namespace_mismatch"
    rows = repo.execute("MATCH (n) WHERE n.test = 1 RETURN count(n) AS c")
    assert rows[0]["c"] == 0


@pytest.mark.online
def test_run_fenced_blank_namespace_claim(erasure_repo) -> None:
    """Old code created a 'default' fence for a blank claim; new code refuses it."""
    repo = erasure_repo
    tag = f"pf-{uuid4().hex[:8]}"
    ns_a = f"{tag}-A"
    q_uuid = f"{tag}-q"
    _seed_queue_and_fences(repo, ns_a, q_uuid, erasing_ops=[])
    claim = ClaimFence(q_uuid, "worker", STARTED, "", "twin")
    with pytest.raises(FenceLost) as exc:
        run_fenced(repo, claim, None, [])
    assert exc.value.reason == "claim_namespace_blank"
    rows = repo.execute("MATCH (f:EvidenceNamespaceFence {namespace_key: 'default'}) RETURN count(f) AS c")
    assert rows[0]["c"] == 0


@pytest.mark.online
def test_requeue_fenced_refuses_marker_and_wrong_namespace_but_not_erasing_ops(erasure_repo) -> None:
    """A requeue writes no content, so an in-flight erase does not block it (CF-324); an erased
    episode (marker) or a claim bound to another namespace is refused and nothing is mutated."""
    repo = erasure_repo
    tag = f"pf-{uuid4().hex[:8]}"
    ns_a = f"{tag}-A"
    q_uuid = f"{tag}-q"
    _seed_queue_and_fences(repo, ns_a, q_uuid, erasing_ops=["op"])

    def state() -> str:
        rows = repo.execute(
            "MATCH (q:Episodic {uuid: $q}) RETURN q.processing_state AS state", {"q": q_uuid}
        )
        return rows[0]["state"]

    wrong = ClaimFence(q_uuid, "worker", STARTED, f"{tag}-other", "twin")
    assert requeue_fenced(repo, wrong, "test") is False  # fails on base: no namespace binding
    assert state() == "ENRICHING"
    repo.execute("CREATE (:ErasureMarker {subject_uuid: $q})", {"q": q_uuid})
    claim = ClaimFence(q_uuid, "worker", STARTED, ns_a, "twin")
    assert requeue_fenced(repo, claim, "test") is False
    assert state() == "ENRICHING"


@pytest.mark.online
def test_requeue_fenced_proceeds_while_its_own_namespace_is_erasing(erasure_repo) -> None:
    """erasing_ops on the node's own namespace does not refuse a requeue (finding 146/147 scope)."""
    repo = erasure_repo
    tag = f"pf-{uuid4().hex[:8]}"
    ns_a = f"{tag}-A"
    q_uuid = f"{tag}-q"
    _seed_queue_and_fences(repo, ns_a, q_uuid, erasing_ops=["op"])
    claim = ClaimFence(q_uuid, "worker", STARTED, ns_a, "twin")
    assert requeue_fenced(repo, claim, "test") is True
    rows = repo.execute(
        "MATCH (q:Episodic {uuid: $q}) RETURN q.processing_state AS state", {"q": q_uuid}
    )
    assert rows[0]["state"] == "PENDING"


@pytest.mark.online
def test_requeue_fenced_isolated_from_other_namespace_erasing_ops(erasure_repo) -> None:
    """Old code did not bind requeue to the queue node's namespace, so B's erasing_ops could affect A."""
    repo = erasure_repo
    tag = f"pf-{uuid4().hex[:8]}"
    ns_a = f"{tag}-A"
    ns_b = f"{tag}-B"
    q_uuid = f"{tag}-q"
    _seed_queue_and_fences(repo, ns_a, q_uuid, erasing_ops=[])
    repo.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "ON CREATE SET f.generation = 0 "
        "SET f.erasure_epoch = 0, f.erasing_ops = $erasing_ops",
        {"ns": ns_b, "erasing_ops": ["op"]},
    )
    claim = ClaimFence(q_uuid, "worker", STARTED, ns_a, "twin")
    result = requeue_fenced(repo, claim, "test")
    assert result is True
    row = repo.execute("MATCH (q:Episodic {uuid: $q}) RETURN q.processing_state AS state", {"q": q_uuid})
    assert row[0]["state"] == "PENDING"


@pytest.mark.online
def test_execute_copy_fenced_key_binding(erasure_repo) -> None:
    """Old code fell back to 'default' for blank keys and accepted explicit keys that mismatched the Entity."""
    repo = erasure_repo
    tag = f"pf-{uuid4().hex[:8]}"
    ns_a = f"{tag}-A"
    ns_b = f"{tag}-B"
    entity_uuid = f"{tag}-entity"
    repo.execute("CREATE (:Entity {uuid: $e, namespace: $ns})", {"e": entity_uuid, "ns": ns_a})
    repo.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "ON CREATE SET f.generation = 0 "
        "SET f.erasure_epoch = 0, f.erasing_ops = []",
        {"ns": ns_a},
    )
    work_called: list[bool] = []
    def work(tx: Any) -> None:
        work_called.append(True)
        tx.execute("MATCH (n) SET n.test = 1 RETURN count(n) AS c", {})
    with pytest.raises(CopyFenced) as exc:
        execute_copy_fenced(repo, None, 0, [], work, key_from_uuid=None)
    assert exc.value.reason == "key_node_missing"
    assert not work_called
    rows = repo.execute("MATCH (f:EvidenceNamespaceFence {namespace_key: 'default'}) RETURN count(f) AS c")
    assert rows[0]["c"] == 0
    with pytest.raises(CopyFenced) as exc:
        execute_copy_fenced(repo, ns_b, 0, [], work, key_from_uuid=entity_uuid)
    assert exc.value.reason == "key_mismatch"
    assert not work_called
    rows = repo.execute("MATCH (f:EvidenceNamespaceFence {namespace_key: 'default'}) RETURN count(f) AS c")
    assert rows[0]["c"] == 0


@pytest.mark.online
def test_execute_copy_fenced_stale_read_epoch(erasure_repo) -> None:
    """Old code could bind the copy to the wrong/default fence, so a stale epoch was not necessarily checked."""
    repo = erasure_repo
    tag = f"pf-{uuid4().hex[:8]}"
    ns_a = f"{tag}-A"
    repo.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "ON CREATE SET f.generation = 0 "
        "SET f.erasure_epoch = 1, f.erasing_ops = []",
        {"ns": ns_a},
    )
    work_called: list[bool] = []
    def work(tx: Any) -> None:
        work_called.append(True)
        tx.execute("MATCH (n) SET n.test = 1 RETURN count(n) AS c", {})
    with pytest.raises(CopyFenced) as exc:
        execute_copy_fenced(repo, ns_a, 0, [], work)
    assert exc.value.reason == "epoch_moved"
    assert not work_called
