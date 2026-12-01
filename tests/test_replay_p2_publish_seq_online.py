"""Online tests for the per-namespace publish sequence and the candidate-universe fields (#469 Phase 2)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from menhir.infrastructure.graphiti_candidate_capture import (
    CANDIDATE_COMPLETE,
    CANDIDATE_INCOMPLETE,
    CandidateCapture,
)
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.publish_fence import GateFence, MenhirPublishFence, PublishFenced, _tx_run
from tests.test_graphiti_dependency_fingerprints_online import (
    WORKER,
    Seed,
    _drive,
)
from tests.test_graphiti_dependency_fingerprints_online import seed as _seed_fixture

pytestmark = [pytest.mark.online]

seed = _seed_fixture  # re-exported so pytest finds the fixture in this module

FIELDS = (
    "ingest_graphiti_publish_seq",
    "ingest_graphiti_candidate_status",
    "ingest_graphiti_universe_sha256",
    "ingest_graphiti_candidate_incomplete_reasons",
)
_RETURN = ", ".join(f"g.{f} AS {f}" for f in FIELDS)


def _fence(s: Seed, capture: CandidateCapture | None) -> MenhirPublishFence:
    return MenhirPublishFence(s.claim(), GateFence(epoch=0), candidate_capture=capture)


def _row(repo: Any, s: Seed) -> dict[str, Any] | None:
    rows = repo.execute(f"MATCH (g:Episodic {{uuid: $t}}) RETURN {_RETURN}", params={"t": s.twin})
    return dict(rows[0]) if rows else None


def _capture() -> CandidateCapture:
    capture = CandidateCapture()
    capture.record_node_candidates("n0", [])
    return capture


def _sibling(repo: Any, first: Seed, tag: str) -> Seed:
    """A second claimed episode and twin in the same namespace (cleaned up with the first seed)."""
    s = Seed()
    s.tag, s.ns = f"{first.tag}-{tag}", first.ns
    s.q, s.twin = f"{s.tag}-q", f"{s.tag}-twin"
    repo.execute(
        "CREATE (q:Episodic {uuid: $q, group_id: $ns, namespace: $ns, processing_state: 'ENRICHING', "
        "processing_owner: $worker, processing_started_at: $started, processing_attempts: 1, "
        "reserved_twin_uuids: [$twin], publish_protocol: 2})",
        params={"q": s.q, "ns": s.ns, "worker": WORKER, "started": s.started, "twin": s.twin},
    )
    return s


def _namespace_seq(repo: Any, s: Seed) -> int | None:
    rows = repo.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) RETURN f.publish_seq AS seq",
        params={"ns": s.ns},
    )
    return rows[0]["seq"] if rows else None


def test_publish_stamps_seq_status_and_universe(test_neo4j_repo, seed) -> None:
    capture = _capture()
    _drive(test_neo4j_repo, _fence(seed, capture), seed, [])
    summary = capture.summary()
    assert summary["status"] == CANDIDATE_COMPLETE
    assert _row(test_neo4j_repo, seed) == {
        "ingest_graphiti_publish_seq": 1,
        "ingest_graphiti_candidate_status": CANDIDATE_COMPLETE,
        "ingest_graphiti_universe_sha256": summary["universe_sha256"],
        "ingest_graphiti_candidate_incomplete_reasons": None,
    }
    assert _namespace_seq(test_neo4j_repo, seed) == 1


def test_an_incomplete_capture_stamps_the_status_without_a_digest(test_neo4j_repo, seed) -> None:
    capture = _capture()
    capture.mark_incomplete("view_node_in_pool")
    capture.mark_incomplete("no_reference_time")
    _drive(test_neo4j_repo, _fence(seed, capture), seed, [])
    assert _row(test_neo4j_repo, seed) == {
        "ingest_graphiti_publish_seq": 1,
        "ingest_graphiti_candidate_status": CANDIDATE_INCOMPLETE,
        "ingest_graphiti_universe_sha256": None,
        # Persisted so an unavailable replay can be diagnosed from data (#469).
        "ingest_graphiti_candidate_incomplete_reasons": ["no_reference_time", "view_node_in_pool"],
    }


def test_capture_off_writes_none_of_the_new_fields(test_neo4j_repo, seed) -> None:
    _drive(test_neo4j_repo, _fence(seed, None), seed, [])
    assert _row(test_neo4j_repo, seed) == dict.fromkeys(FIELDS)
    assert _namespace_seq(test_neo4j_repo, seed) is None


def test_sequential_publishes_get_strictly_increasing_seqs(test_neo4j_repo, seed) -> None:
    other = _sibling(test_neo4j_repo, seed, "b")
    _drive(test_neo4j_repo, _fence(seed, _capture()), seed, [])
    _drive(test_neo4j_repo, _fence(other, _capture()), other, [])
    first, second = _row(test_neo4j_repo, seed), _row(test_neo4j_repo, other)
    assert (first["ingest_graphiti_publish_seq"], second["ingest_graphiti_publish_seq"]) == (1, 2)


def test_concurrent_publishes_in_one_namespace_get_distinct_increasing_seqs(
    test_neo4j_repo, seed
) -> None:
    seeds = [seed] + [_sibling(test_neo4j_repo, seed, f"c{i}") for i in range(3)]

    def publish(s: Seed) -> None:
        _drive(test_neo4j_repo, _fence(s, _capture()), s, [])

    with ThreadPoolExecutor(max_workers=len(seeds)) as pool:
        for future in [pool.submit(publish, s) for s in seeds]:
            future.result()
    seqs = sorted(_row(test_neo4j_repo, s)["ingest_graphiti_publish_seq"] for s in seeds)
    assert seqs == [1, 2, 3, 4]
    assert _namespace_seq(test_neo4j_repo, seed) == 4


def test_a_retried_publish_of_the_same_twin_keeps_its_seq(test_neo4j_repo, seed) -> None:
    other = _sibling(test_neo4j_repo, seed, "b")
    _drive(test_neo4j_repo, _fence(seed, _capture()), seed, [])
    _drive(test_neo4j_repo, _fence(other, _capture()), other, [])
    # The pre-write check already refuses a second publish of a linked twin; the seq must survive it.
    with pytest.raises(PublishFenced):
        _drive(test_neo4j_repo, _fence(seed, _capture()), seed, [])
    assert _row(test_neo4j_repo, seed)["ingest_graphiti_publish_seq"] == 1
    assert _row(test_neo4j_repo, other)["ingest_graphiti_publish_seq"] == 2
    assert _namespace_seq(test_neo4j_repo, seed) == 2


def test_after_write_run_twice_in_one_transaction_keeps_the_seq(test_neo4j_repo, seed) -> None:
    fence = _fence(seed, _capture())

    async def hooks(tx: Any) -> None:
        await fence.before_write(tx, episode_uuid=seed.twin, previous_episode_uuids=[])
        await _tx_run(tx, "MERGE (g:Episodic {uuid: $t}) SET g.group_id = $ns", {"t": seed.twin, "ns": seed.ns})
        for _ in range(2):
            await fence.after_write(
                tx, episode_uuid=seed.twin, entity_node_uuids=[], entity_edge_uuids=[],
                previous_episode_uuids=[],
            )

    def work(tx: Any) -> None:
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(hooks(tx))
        finally:
            loop.close()

    test_neo4j_repo.execute_write(work)
    assert _row(test_neo4j_repo, seed)["ingest_graphiti_publish_seq"] == 1
    assert _namespace_seq(test_neo4j_repo, seed) == 1


def test_rolled_back_publish_writes_nothing_and_does_not_burn_a_seq(test_neo4j_repo, seed) -> None:
    with pytest.raises(RuntimeError):
        _drive(test_neo4j_repo, _fence(seed, _capture()), seed, [], then_raise=True)
    assert _row(test_neo4j_repo, seed) is None
    assert _namespace_seq(test_neo4j_repo, seed) is None
    other = _sibling(test_neo4j_repo, seed, "b")
    _drive(test_neo4j_repo, _fence(other, _capture()), other, [])
    assert _row(test_neo4j_repo, other)["ingest_graphiti_publish_seq"] == 1


def _erase_and_read(repo: Any, s: Seed) -> dict[str, Any]:
    repo.execute(
        "MATCH (g:Episodic {uuid: $t}) SET g.processing_state = 'PENDING', "
        "g.ingest_graphiti_replay_outcome = 'unavailable'",
        params={"t": s.twin},
    )
    MemoryQueryRepository(repo).delete_memory_with_scalar_cascade(
        s.twin, operation_id=f"{s.tag}-erase", scope_namespace=s.ns
    )
    rows = repo.execute(
        f"MATCH (g:Episodic {{uuid: $t}}) RETURN g.processing_substage AS stage, {_RETURN}",
        params={"t": s.twin},
    )
    assert len(rows) == 1  # the tombstone is kept
    row = dict(rows[0])
    assert row.pop("stage") == "deleted_by_user"
    return row


def test_erasure_tombstone_removes_the_new_fields(test_neo4j_repo, seed) -> None:
    _drive(test_neo4j_repo, _fence(seed, _capture()), seed, [])
    before = _row(test_neo4j_repo, seed)
    assert all(before[f] is not None for f in FIELDS[:3])
    assert _erase_and_read(test_neo4j_repo, seed) == dict.fromkeys(FIELDS)


def test_erasure_tombstone_removes_the_incomplete_reasons(test_neo4j_repo, seed) -> None:
    capture = _capture()
    capture.mark_incomplete("no_reference_time")
    _drive(test_neo4j_repo, _fence(seed, capture), seed, [])
    assert _row(test_neo4j_repo, seed)["ingest_graphiti_candidate_incomplete_reasons"] == [
        "no_reference_time"
    ]
    assert _erase_and_read(test_neo4j_repo, seed) == dict.fromkeys(FIELDS)
