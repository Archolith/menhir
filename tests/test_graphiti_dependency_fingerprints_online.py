"""Online tests for the Graphiti dependency fingerprints written by the publish fence (#469)."""

from __future__ import annotations

import asyncio
import uuid as uuidlib
from datetime import datetime, timezone
from typing import Any

import pytest

from menhir.infrastructure.graphiti_request_log import (
    GRAPHITI_REQUEST_DIGEST_VERSION,
    LOG_COMPLETE,
    LOG_INCOMPLETE,
    LOG_NOT_CAPTURED,
    GraphitiRequestLog,
    causal_prefix_sha256,
)
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.publish_fence import (
    ClaimFence,
    GateFence,
    MenhirPublishFence,
    _tx_run,
)

pytestmark = [pytest.mark.online]

WORKER = "fp-worker"

FIELDS = (
    "ingest_graphiti_request_digest_version",
    "ingest_graphiti_request_log_status",
    "ingest_graphiti_causal_prefix_sha256",
    "ingest_graphiti_request_count",
    "ingest_graphiti_requests_sha256",
    "ingest_graphiti_request_models",
)
_RETURN = ", ".join(f"g.{f} AS {f}" for f in FIELDS)


class Seed:
    def __init__(self) -> None:
        self.tag = f"fp-{uuidlib.uuid4().hex[:8]}"
        self.ns = f"{self.tag}-ns"
        self.q = f"{self.tag}-q"
        self.twin = f"{self.tag}-twin"
        self.started = datetime.now(timezone.utc)
        self.prev = [f"{self.tag}-{x}" for x in ("a", "b", "c")]

    def claim(self) -> ClaimFence:
        return ClaimFence(
            q_uuid=self.q,
            worker_id=WORKER,
            claim_started_at=self.started,
            namespace_key=self.ns,
            reserved_twin_uuid=self.twin,
        )


@pytest.fixture
def seed(test_neo4j_repo):
    s = Seed()
    test_neo4j_repo.execute(
        """
        MERGE (f:EvidenceNamespaceFence {namespace_key: $ns})
          ON CREATE SET f.generation = 0, f.created_at = datetime()
        SET f.erasure_epoch = 0, f.erasing_ops = []
        CREATE (q:Episodic {uuid: $q, group_id: $ns, namespace: $ns,
            processing_state: 'ENRICHING', processing_owner: $worker,
            processing_started_at: $started, processing_attempts: 1,
            reserved_twin_uuids: [$twin], publish_protocol: 2})
        WITH 1 AS _
        UNWIND $prev AS p
        CREATE (:Episodic {uuid: p, group_id: $ns, name: 'previous'})
        """,
        params={
            "ns": s.ns,
            "q": s.q,
            "worker": WORKER,
            "started": s.started,
            "twin": s.twin,
            "prev": s.prev,
        },
    )
    try:
        yield s
    finally:
        test_neo4j_repo.execute(
            "MATCH (n) WHERE n.uuid STARTS WITH $tag OR n.namespace_key = $ns "
            "OR n.group_id = $ns DETACH DELETE n",
            params={"tag": s.tag, "ns": s.ns},
        )


def _drive(
    repo: Any, fence: MenhirPublishFence, s: Seed, previous: list[str], *, then_raise: bool = False
) -> None:
    async def hooks(tx: Any) -> None:
        await fence.before_write(tx, episode_uuid=s.twin, previous_episode_uuids=previous)
        await _tx_run(
            tx,
            "MERGE (g:Episodic {uuid: $t}) SET g.group_id = $ns, g.name = 'twin'",
            {"t": s.twin, "ns": s.ns},
        )
        await fence.after_write(
            tx,
            episode_uuid=s.twin,
            entity_node_uuids=[],
            entity_edge_uuids=[],
            previous_episode_uuids=previous,
        )
        if then_raise:
            raise RuntimeError("late failure after the hooks")

    def work(tx: Any) -> None:
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(hooks(tx))
        finally:
            loop.close()

    repo.execute_write(work)


def _fence(s: Seed, log: GraphitiRequestLog | None) -> MenhirPublishFence:
    return MenhirPublishFence(s.claim(), GateFence(epoch=0), request_log=log)


def _twin_fields(repo: Any, s: Seed) -> dict[str, Any] | None:
    rows = repo.execute(
        f"MATCH (g:Episodic {{uuid: $t}}) RETURN {_RETURN}", params={"t": s.twin}
    )
    return dict(rows[0]) if rows else None


def _positions(repo: Any, s: Seed) -> dict[str, int]:
    rows = repo.execute(
        "MATCH (:Episodic {uuid: $t})-[r:READ_CONTEXT {kind: 'previous_episode'}]->(x) "
        "RETURN x.uuid AS uuid, r.position AS pos",
        params={"t": s.twin},
    )
    return {r["uuid"]: r["pos"] for r in rows}


def _log_with_two() -> GraphitiRequestLog:
    log = GraphitiRequestLog()
    log.record(prompt_name="extract.nodes", model="m-b", digest="d1")
    log.record(prompt_name="extract.edges", model="m-a", digest="d2")
    return log


def test_after_write_writes_all_the_fingerprints(test_neo4j_repo, seed) -> None:
    log = _log_with_two()
    previous = [seed.prev[2], seed.prev[0], seed.prev[1]]
    _drive(test_neo4j_repo, _fence(seed, log), seed, previous)
    row = _twin_fields(test_neo4j_repo, seed)
    summary = log.summary()
    assert row == {
        "ingest_graphiti_request_digest_version": GRAPHITI_REQUEST_DIGEST_VERSION,
        "ingest_graphiti_request_log_status": LOG_COMPLETE,
        "ingest_graphiti_causal_prefix_sha256": causal_prefix_sha256(previous),
        "ingest_graphiti_request_count": 2,
        "ingest_graphiti_requests_sha256": summary["requests_sha256"],
        "ingest_graphiti_request_models": ["m-a", "m-b"],
    }


def test_read_context_positions_follow_passed_order(test_neo4j_repo, seed) -> None:
    a, b, c = seed.prev
    _drive(test_neo4j_repo, _fence(seed, None), seed, [c, a, b])
    assert _positions(test_neo4j_repo, seed) == {c: 0, a: 1, b: 2}


def test_duplicate_previous_keeps_first_position(test_neo4j_repo, seed) -> None:
    a, b, c = seed.prev
    previous = [b, a, b, c]
    _drive(test_neo4j_repo, _fence(seed, None), seed, previous)
    assert _positions(test_neo4j_repo, seed) == {b: 0, a: 1, c: 2}
    # The causal prefix still fingerprints the list as passed, duplicate included.
    row = _twin_fields(test_neo4j_repo, seed)
    assert row["ingest_graphiti_causal_prefix_sha256"] == causal_prefix_sha256(previous)


def test_no_request_log_omits_request_fields_but_keeps_prefix(test_neo4j_repo, seed) -> None:
    previous = [seed.prev[1], seed.prev[0]]
    _drive(test_neo4j_repo, _fence(seed, None), seed, previous)
    assert _twin_fields(test_neo4j_repo, seed) == {
        "ingest_graphiti_request_digest_version": GRAPHITI_REQUEST_DIGEST_VERSION,
        "ingest_graphiti_request_log_status": LOG_NOT_CAPTURED,
        "ingest_graphiti_causal_prefix_sha256": causal_prefix_sha256(previous),
        "ingest_graphiti_request_count": None,
        "ingest_graphiti_requests_sha256": None,
        "ingest_graphiti_request_models": None,
    }


def test_incomplete_log_omits_request_fields(test_neo4j_repo, seed) -> None:
    log = _log_with_two()
    log.mark_incomplete()
    _drive(test_neo4j_repo, _fence(seed, log), seed, [])
    row = _twin_fields(test_neo4j_repo, seed)
    assert row["ingest_graphiti_request_log_status"] == LOG_INCOMPLETE
    assert row["ingest_graphiti_request_count"] is None
    assert row["ingest_graphiti_requests_sha256"] is None


def test_a_complete_log_with_no_requests_writes_a_zero_count(test_neo4j_repo, seed) -> None:
    # Review F10: zero requests is recorded as zero, not as unknown.
    _drive(test_neo4j_repo, _fence(seed, GraphitiRequestLog()), seed, [])
    row = _twin_fields(test_neo4j_repo, seed)
    assert row["ingest_graphiti_request_log_status"] == LOG_COMPLETE
    assert row["ingest_graphiti_request_count"] == 0
    assert row["ingest_graphiti_requests_sha256"] is not None
    assert row["ingest_graphiti_request_models"] == []


def test_empty_previous_still_writes_prefix_digest(test_neo4j_repo, seed) -> None:
    _drive(test_neo4j_repo, _fence(seed, _log_with_two()), seed, [])
    row = _twin_fields(test_neo4j_repo, seed)
    assert row["ingest_graphiti_causal_prefix_sha256"] == causal_prefix_sha256([])
    assert row["ingest_graphiti_request_digest_version"] == GRAPHITI_REQUEST_DIGEST_VERSION
    assert _positions(test_neo4j_repo, seed) == {}


def test_with_extras_keeps_the_request_log() -> None:
    log = GraphitiRequestLog()
    fence = MenhirPublishFence(
        ClaimFence("q", "w", datetime.now(timezone.utc), "ns", "twin"),
        GateFence(0),
        request_log=log,
    )

    async def extra(tx: Any, **_kw: Any) -> None:
        return None

    derived = fence.with_extras(extra)
    assert derived is not fence
    assert derived.request_log is log


def test_rolled_back_publish_leaves_no_fingerprints(test_neo4j_repo, seed) -> None:
    with pytest.raises(RuntimeError):
        _drive(
            test_neo4j_repo,
            _fence(seed, _log_with_two()),
            seed,
            [seed.prev[0]],
            then_raise=True,
        )
    assert _twin_fields(test_neo4j_repo, seed) is None
    assert _positions(test_neo4j_repo, seed) == {}


def test_erasure_tombstone_removes_all_fingerprints(test_neo4j_repo, seed) -> None:
    _drive(test_neo4j_repo, _fence(seed, _log_with_two()), seed, [seed.prev[0]])
    before = _twin_fields(test_neo4j_repo, seed)
    assert all(before[f] is not None for f in FIELDS)
    # Older graphs can have queue-default state stamped on Graphiti twins (keeps a tombstone).
    test_neo4j_repo.execute(
        "MATCH (g:Episodic {uuid: $t}) SET g.processing_state = 'PENDING', "
        "g.ingest_graphiti_replay_outcome = 'unavailable'",
        params={"t": seed.twin},
    )
    MemoryQueryRepository(test_neo4j_repo).delete_memory_with_scalar_cascade(
        seed.twin, operation_id=f"{seed.tag}-erase", scope_namespace=seed.ns
    )
    rows = test_neo4j_repo.execute(
        "MATCH (g:Episodic {uuid: $t}) "
        f"RETURN g.processing_substage AS stage, g.ingest_graphiti_replay_outcome AS replay, {_RETURN}",
        params={"t": seed.twin},
    )
    assert len(rows) == 1  # the tombstone is kept
    row = dict(rows[0])
    assert row.pop("stage") == "deleted_by_user"
    assert row.pop("replay") is None
    assert row == dict.fromkeys(FIELDS)
