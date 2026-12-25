"""#1347: exercise publication commit markers when an after-write statement fails."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.domain.graphiti_replay_receipt import PENDING_FINALIZE
from menhir.infrastructure import publish_fence as pf
from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.graphiti_candidate_capture import CandidateCapture
from menhir.infrastructure.neo4j import Neo4jRepository

_WORKER = "after-write-test"
_PRIOR_SEQ = 7
_EXTRA = "MATCH (g:Episodic {uuid: $episode_uuid}) SET g.test_extra_ran = true"

_NATIVE_PREREQUISITES = (
    pf.PENDING_FINALIZE_CYPHER,
    pf._READ_CONTEXT_EPISODES_CYPHER_NATIVE,
    pf._READ_CONTEXT_TURNS_CYPHER_NATIVE,
    _EXTRA,
)
_NATIVE_COMMIT = pf._PUBLISH_COMMIT_CYPHER_NATIVE
_NEO4J_STATEMENTS = (
    ("link", pf.LINK_CYPHER),
    ("sequence", pf.PUBLISH_SEQ_CYPHER),
    ("pending-finalize", pf.PENDING_FINALIZE_CYPHER),
    ("episode-context", pf.READ_CONTEXT_EPISODES_CYPHER),
    ("turn-context", pf.READ_CONTEXT_TURNS_CYPHER),
    ("extra", _EXTRA),
)
_FALKOR_STATEMENTS = (
    ("pending-finalize", _NATIVE_PREREQUISITES[0]),
    ("episode-context", _NATIVE_PREREQUISITES[1]),
    ("turn-context", _NATIVE_PREREQUISITES[2]),
    ("extra", _NATIVE_PREREQUISITES[3]),
    ("commit", _NATIVE_COMMIT),
)


class InjectedStatementFailure(RuntimeError):
    """A statement was refused before dispatch; this is not an ambiguous commit."""


def _fence(claim: pf.ClaimFence, *, repair: str) -> pf.MenhirPublishFence:
    capture = CandidateCapture()
    capture.record_node_candidates("fixture", [])

    async def extra(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
        await pf._tx_run(tx, _EXTRA, {"episode_uuid": episode_uuid})

    return pf.MenhirPublishFence(
        claim,
        pf.GateFence(epoch=0),
        candidate_capture=capture,
        repair_turn_ids_provider=lambda: [repair],
        after_write_extras=(extra,),
    )


async def _after_write(fence: pf.MenhirPublishFence, tx: Any, previous: str) -> None:
    await fence.after_write(
        tx,
        episode_uuid=fence.claim.reserved_twin_uuid,
        entity_node_uuids=[],
        entity_edge_uuids=[],
        previous_episode_uuids=[previous],
    )


@pytest.mark.parametrize("fail_at", [None, *[query for _, query in _FALKOR_STATEMENTS]],
                         ids=["success", *[name for name, _ in _FALKOR_STATEMENTS]])
async def test_falkor_after_write_dispatches_commit_last(
    monkeypatch: pytest.MonkeyPatch, fail_at: str | None,
) -> None:
    """Exercise statement ordering even in environments without a native database."""
    tx = object()
    monkeypatch.setattr(pf, "_is_falkor_tx", lambda got: got is tx)
    sent: list[str] = []

    async def execute(got: Any, query: str, params: dict[str, Any]) -> list[dict[str, int]]:
        assert got is tx
        sent.append(query)
        if query == fail_at:
            raise InjectedStatementFailure("test statement refused")
        return [{"pending": 1, "linked": 1}]

    monkeypatch.setattr(pf, "_tx_run", execute)
    claim = pf.ClaimFence("q", _WORKER, "2026-12-20T00:00:00Z", "fixture", "twin")
    fence = _fence(claim, repair="repair")
    expected = [*_NATIVE_PREREQUISITES, _NATIVE_COMMIT]
    if fail_at is None:
        await _after_write(fence, tx, "previous")
        assert sent == expected
    else:
        with pytest.raises(InjectedStatementFailure, match="test statement refused"):
            await _after_write(fence, tx, "previous")
        assert sent == expected[:expected.index(fail_at) + 1]


@pytest.fixture
def publication_store(
    request: pytest.FixtureRequest, tmp_path: Path,
) -> Iterator[Neo4jRepository | FalkorLiteRepository]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    store = FalkorLiteRepository(tmp_path / "publication-rollback.rdb")
    try:
        yield store
    finally:
        store.close()


def _queue(store: Neo4jRepository | FalkorLiteRepository, q_uuid: str) -> dict[str, Any]:
    rows = store.execute(
        "MATCH (q:Episodic {uuid: $q}) RETURN properties(q) AS props",
        {"q": q_uuid},
    )
    assert len(rows) == 1
    return rows[0]["props"]


def _sequence(store: Neo4jRepository | FalkorLiteRepository, ns: str) -> int:
    [row] = store.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) RETURN f.publish_seq AS seq",
        {"ns": ns},
    )
    return row["seq"]


def _twin(store: Neo4jRepository | FalkorLiteRepository, uuid: str) -> list[dict[str, Any]]:
    return store.execute(
        "MATCH (g:Episodic {uuid: $twin}) "
        "RETURN g.menhir_memory_uuid AS back_link, g.ingest_graphiti_publish_seq AS seq, "
        "g.ingest_graphiti_replay_reason AS reason, g.test_extra_ran AS extra",
        {"twin": uuid},
    )


@pytest.mark.online
@pytest.mark.parametrize(
    ("publication_store", "failed_query"),
    [
        pytest.param(backend, query, id=f"{backend}-{stage}")
        for backend, stages in (("neo4j", _NEO4J_STATEMENTS), ("falkor", _FALKOR_STATEMENTS))
        for stage, query in stages
    ],
    indirect=["publication_store"],
)
async def test_failed_statement_leaves_publication_uncommitted(
    publication_store: Neo4jRepository | FalkorLiteRepository,
    failed_query: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check real Neo4j rollback and real Falkor commit-marker ordering/cleanup."""
    store = publication_store
    native = isinstance(store, FalkorLiteRepository)
    ns = "publish-rollback-" + uuid4().hex
    q, twin, previous, repair = (f"{ns}-{part}" for part in ("queue", "twin", "prev", "turn"))
    now = datetime(2026, 12, 20, tzinfo=UTC)
    started = encode_instant(now) if native else now
    claim = pf.ClaimFence(q, _WORKER, started, ns, twin)
    store.execute(
        "CREATE (:EvidenceNamespaceFence {namespace_key: $ns, erasure_epoch: 0, "
        "erasing_ops: [], publish_seq: $seq}) "
        "CREATE (:Episodic {uuid: $q, group_id: $ns, namespace: $ns, "
        "processing_state: 'ENRICHING', processing_owner: $worker, "
        "processing_started_at: $started, processing_attempts: 2, "
        "reserved_twin_uuids: [$twin], publish_protocol: 2}) "
        "CREATE (:Episodic {uuid: $prev, group_id: $ns}) "
        "CREATE (:TurnEvidence {turn_id: $repair, namespace: $ns})",
        {"ns": ns, "seq": _PRIOR_SEQ, "q": q, "twin": twin, "worker": _WORKER,
         "started": started, "prev": previous, "repair": repair},
    )
    before = _queue(store, q)

    async def publish_body(tx: Any, *, publish_fence: pf.MenhirPublishFence) -> None:
        await publish_fence.before_write(tx, episode_uuid=twin, previous_episode_uuids=[previous])
        await pf._tx_run(
            tx, "CREATE (:Episodic {uuid: $twin, group_id: $ns})", {"twin": twin, "ns": ns},
        )
        await _after_write(publish_fence, tx, previous)

    driver = store.graphiti_driver() if native else None

    async def attempt() -> None:
        fence = _fence(claim, repair=repair)
        if driver is not None:
            await driver.session().execute_write(publish_body, publish_fence=fence)
        else:
            await asyncio.to_thread(
                store.execute_write,
                lambda tx: asyncio.run(publish_body(tx, publish_fence=fence)),
            )

    execute = pf._tx_run

    async def inject(tx: Any, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if query == failed_query:
            raise InjectedStatementFailure("test statement refused")
        return await execute(tx, query, params)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(pf, "_tx_run", inject)
            with pytest.raises(InjectedStatementFailure, match="test statement refused"):
                await attempt()
        assert _queue(store, q) == before
        assert _sequence(store, ns) == _PRIOR_SEQ
        assert _twin(store, twin) == []

        # The same claim can now publish, using the very next sequence rather than burning one.
        await attempt()
        assert _queue(store, q)["resolved_episode_uuid"] == twin
        assert _sequence(store, ns) == _PRIOR_SEQ + 1
        assert _twin(store, twin) == [
            {"back_link": q, "seq": _PRIOR_SEQ + 1, "reason": PENDING_FINALIZE, "extra": True},
        ]
        rows = store.execute(
            "MATCH (:Episodic {uuid: $twin})-[r:READ_CONTEXT]->() RETURN r.kind AS kind",
            {"twin": twin},
        )
        assert sorted(row["kind"] for row in rows) == ["previous_episode", "repair_turn"]
    finally:
        if driver is not None:
            await driver.close()
