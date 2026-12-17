"""Offline tests for the replay receipt capture side (#469 Phase 4a)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, MagicMock

import pytest
from pydantic import TypeAdapter

from menhir.domain.graphiti_observation import GraphitiObservation
from menhir.domain.graphiti_replay_receipt import (
    FINALIZE_INTERRUPTED,
    PENDING_FINALIZE,
    TWIN_PREFIX,
    BlockedOutcome,
    ObservedUniverse,
    PreExecutionState,
    ReplayBlocked,
    ReusableOutcome,
    authorize_observation,
    receipt_from_twin,
    verify_candidate_universe,
)
from menhir.infrastructure import graphiti_observation_store as store
from menhir.infrastructure.circuit_breaker import CircuitBreaker, CircuitState
from menhir.infrastructure.episode_lifecycle import (
    READY_QUEUE_CYPHER,
    READY_TWIN_READ_CYPHER,
    EpisodeLifecycleRepository,
)
from menhir.infrastructure.erasure_fence import FENCE_LOCK_ON_EVENT_LOOP
from menhir.infrastructure.graphiti_candidate_capture import CandidateCapture, bound_candidate_capture
from menhir.domain.graphiti_observation import OBSERVATION_SCHEMA_ID
from menhir.infrastructure.graphiti_replay_serving import ReplayMiss
from menhir.infrastructure.graphiti_request_log import GraphitiRequestLog
from menhir.infrastructure.publish_fence import (
    LOCK_CYPHER,
    RECHECK_CYPHER,
    ClaimFence,
    FenceLost,
    GateFence,
)
from menhir.services import enrichment_steps
from menhir.services.ingest_worker import IngestWorkerMixin

D = "a" * 64
E = "b" * 64


# --------------------------------------------------------------------------- receipt_from_twin


def _twin_row(**over: Any) -> dict[str, Any]:
    names = {
        "receipt_schema_version": 1,
        "publish_seq": 7,
        "source_revision_sha256": D,
        "stage_contract_version": "graphiti-extraction-1",
        "graphiti_build": "build1",
        "model_identities": ["gpt-x"],
        "model_contract_sha256": D,
        "prompt_bundle_sha256": D,
        "menhir_build": "1.0",
        "candidate_scope": "graphiti-job",
        "causal_prefix_sha256": E,
        "universe_sha256": D,
        "finalize_universe_sha256": E,
        "effective_inputs_sha256": D,
        "observation_schema_id": OBSERVATION_SCHEMA_ID,
        "observation_sha256": E,
        "output_sha256": D,
        "replay_outcome": "complete",
        "replay_reason": None,
    }
    names.update(over)
    row: dict[str, Any] = {TWIN_PREFIX + k: v for k, v in names.items()}
    row["namespace"] = "ns"
    row["episode_id"] = "q1"
    return row


def test_receipt_from_twin_complete() -> None:
    receipt = receipt_from_twin(_twin_row())
    assert isinstance(receipt.result, ReusableOutcome)
    assert receipt.result.observation.sha256 == E
    assert receipt.result.dependencies.finalize_universe_sha256 == E
    assert receipt.result.output_sha256 == D
    assert receipt.source.causal_position == 7


def test_receipt_from_twin_unavailable_with_reason() -> None:
    receipt = receipt_from_twin(_twin_row(replay_outcome="unavailable", replay_reason=FINALIZE_INTERRUPTED))
    assert isinstance(receipt.result, BlockedOutcome)
    assert receipt.result.reason == FINALIZE_INTERRUPTED


def test_receipt_from_twin_pending_finalize_is_blocked() -> None:
    row = _twin_row(
        replay_outcome="unavailable", replay_reason=PENDING_FINALIZE, source_revision_sha256=None,
        stage_contract_version=None, graphiti_build=None, model_identities=None,
        model_contract_sha256=None, prompt_bundle_sha256=None, menhir_build=None,
    )
    with pytest.raises(ReplayBlocked):
        receipt_from_twin(row)


def test_receipt_from_twin_reusable_without_digest_is_blocked() -> None:
    with pytest.raises(ReplayBlocked):
        receipt_from_twin(_twin_row(observation_sha256=None))


# --------------------------------------------------------------------------- S1 truth table


class _Tx:
    def __init__(self, twin: dict[str, Any], log: list[tuple[str, dict[str, Any]]]) -> None:
        self.twin, self.log = twin, log

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        params = dict(params or {})
        self.log.append((query, params))
        if query == LOCK_CYPHER:
            return []
        if query == RECHECK_CYPHER:
            return [{
                "q_found": True, "node_key": "ns", "state": "ENRICHING", "owner": "w", "instant_ok": True,
                "no_marker": True, "epoch": 3, "erasing_ops": 0,
            }]
        if query == READY_TWIN_READ_CYPHER:
            return [self.twin] if self.twin else []
        if query == READY_QUEUE_CYPHER:
            return [{"updated": 1}]
        return [{"written": 1}]


class _Neo4j:
    def __init__(self, twin: dict[str, Any]) -> None:
        self.twin = twin
        self.log: list[tuple[str, dict[str, Any]]] = []

    def execute_write(self, work: Any) -> Any:
        return work(_Tx(self.twin, self.log))


def _fields(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "outcome": "complete", "unavailable_reason": None, "observation_sha256": E,
        "observation_schema_id": OBSERVATION_SCHEMA_ID, "effective_inputs_sha256": D,
        "finalize_universe_sha256": E, "source_revision_sha256": D,
        "stage_contract_version": "c1", "graphiti_build": "g", "model_identities": ["m"],
        "model_contract_sha256": D, "prompt_bundle_sha256": D, "menhir_build": "1",
        "candidate_scope": "graphiti-job", "output_sha256": D,
    }
    base.update(over)
    return base


def _ready(neo: _Neo4j, capture_id: str | None, fields: dict[str, Any]) -> str:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = neo
    return repo.mark_episode_ready_with_receipt(
        "q1", worker_id="w", claim_started_at="2026-01-01T00:00:00Z", twin_uuid="t1",
        namespace="ns", gate_epoch=3, capture_id=capture_id, receipt_fields=fields,
        resolved_episode_uuid="t1", nodes_touched=1, edges_touched=2,
    )


def _twin_write(neo: _Neo4j) -> dict[str, Any]:
    return neo.log[-1][1]


@pytest.mark.parametrize(
    ("pending", "call_id", "fields", "outcome", "reason"),
    [
        ("X", "X", _fields(), "complete", None),
        ("X", "Y", _fields(), "unavailable", FINALIZE_INTERRUPTED),
        (None, "X", _fields(), "unavailable", FINALIZE_INTERRUPTED),
        ("X", None, _fields(), "unavailable", FINALIZE_INTERRUPTED),
        ("X", "X", _fields(unavailable_reason="request_log_incomplete", observation_sha256=None),
         "unavailable", "request_log_incomplete"),
        ("X", "X", _fields(unavailable_reason="candidates_not_captured", observation_sha256=None),
         "unavailable", "candidates_not_captured"),
        ("X", "X", _fields(observation_sha256=None), "unavailable", "observation_not_staged"),
        ("X", "Y", _fields(unavailable_reason="candidates_incomplete"), "unavailable", FINALIZE_INTERRUPTED),
    ],
)
def test_ready_receipt_truth_table(pending: Any, call_id: Any, fields: dict[str, Any], outcome: str, reason: Any) -> None:
    neo = _Neo4j({"pending_capture_id": pending, "no_marker": True})
    assert _ready(neo, call_id, fields) == "ready"
    written = _twin_write(neo)
    assert written["replay_outcome"] == outcome
    assert written["replay_reason"] == reason
    if outcome == "complete":
        assert written["observation_sha256"] == E
    else:
        assert written["observation_sha256"] is None
        assert written["output_sha256"] is None
    assert written["source_revision_sha256"] == D  # context fields are written either way


def test_ready_receipt_twin_marker_is_fenced() -> None:
    neo = _Neo4j({"pending_capture_id": "X", "no_marker": False})
    with pytest.raises(FenceLost):
        _ready(neo, "X", _fields())
    assert all(q != READY_QUEUE_CYPHER for q, _ in neo.log)


def test_ready_receipt_missing_twin_is_fenced() -> None:
    with pytest.raises(FenceLost):
        _ready(_Neo4j({}), "X", _fields())


def test_ready_receipt_on_the_event_loop_trips_the_guard(caplog: pytest.LogCaptureFixture) -> None:
    neo = _Neo4j({"pending_capture_id": "X", "no_marker": True})

    async def go() -> str:
        return _ready(neo, "X", _fields())  # deliberately sync, on the loop

    with caplog.at_level(logging.ERROR):
        asyncio.run(go())
    assert any(FENCE_LOCK_ON_EVENT_LOOP in r.getMessage() for r in caplog.records)


def test_ready_receipt_off_the_loop_does_not_trip_the_guard(caplog: pytest.LogCaptureFixture) -> None:
    neo = _Neo4j({"pending_capture_id": "X", "no_marker": True})

    async def go() -> str:
        return await asyncio.to_thread(_ready, neo, "X", _fields())

    with caplog.at_level(logging.ERROR):
        assert asyncio.run(go()) == "ready"
    assert not any(FENCE_LOCK_ON_EVENT_LOOP in r.getMessage() for r in caplog.records)


# --------------------------------------------------------------------------- authorize / verify


def _staged(tmp_path: Path, body: str = "src") -> tuple[GraphitiObservation, str, Path]:
    db = tmp_path / "obs.db"
    obs = GraphitiObservation(namespace="ns", source_episode_uuid=body, capture_id="c1")
    digest = store.stage(obs, [store.ObservationSubject(body, "source")], [], 0, db_path=db)
    return obs, digest, db


def _receipt_for(digest: str) -> Any:
    return receipt_from_twin(_twin_row(observation_sha256=digest))


def _pre(receipt: Any, **over: Any) -> PreExecutionState:
    result = receipt.result
    base: dict[str, Any] = {
        "source": receipt.source, "contract": receipt.contract,
        "effective_inputs_sha256": result.dependencies.effective_inputs_sha256,
        "causal_prefix_sha256": result.dependencies.causal_prefix_sha256,
        "observation_schema_id": result.observation.schema_id,
        "evidence_access": "allowed",
    }
    base.update(over)
    return PreExecutionState(**base)


_ADAPTERS = {OBSERVATION_SCHEMA_ID: TypeAdapter(GraphitiObservation)}


def test_authorize_loads_the_artifact_before_any_universe_exists(tmp_path: Path) -> None:
    obs, digest, db = _staged(tmp_path)
    receipt = _receipt_for(digest)
    loaded = authorize_observation(
        receipt, lambda: _pre(receipt), lambda _s, ref: store.read("ns", None, ref.sha256, db_path=db), _ADAPTERS
    )
    assert loaded == obs  # compressed in storage, hashed after decompression


def test_authorize_blocks_changed_effective_inputs(tmp_path: Path) -> None:
    _obs, digest, db = _staged(tmp_path)
    receipt = _receipt_for(digest)
    with pytest.raises(ReplayBlocked, match="effective inputs"):
        authorize_observation(
            receipt, lambda: _pre(receipt, effective_inputs_sha256=E),
            lambda _s, ref: store.read("ns", None, ref.sha256, db_path=db), _ADAPTERS,
        )


def test_authorize_blocks_erased_evidence(tmp_path: Path) -> None:
    _obs, digest, db = _staged(tmp_path)
    receipt = _receipt_for(digest)
    with pytest.raises(ReplayBlocked, match="erased"):
        authorize_observation(
            receipt, lambda: _pre(receipt, evidence_access="erased"),
            lambda _s, ref: store.read("ns", None, ref.sha256, db_path=db), _ADAPTERS,
        )


def test_authorize_blocks_a_decompression_cap_breach(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _obs, digest, db = _staged(tmp_path)
    receipt = _receipt_for(digest)
    monkeypatch.setattr(store, "MAX_DECOMPRESSED_BYTES", 8)
    with pytest.raises(ReplayBlocked, match="unavailable"):
        authorize_observation(
            receipt, lambda: _pre(receipt),
            lambda _s, ref: store.read("ns", None, ref.sha256, db_path=db), _ADAPTERS,
        )


def test_authorize_blocks_bytes_that_do_not_hash_to_the_digest(tmp_path: Path) -> None:
    obs, digest, _db = _staged(tmp_path)
    receipt = _receipt_for(digest)
    other = zlib.decompress(obs.compressed_bytes()) + b" "
    assert hashlib.sha256(other).hexdigest() != digest
    with pytest.raises(ReplayBlocked, match="digest"):
        authorize_observation(receipt, lambda: _pre(receipt), lambda _s, _r: other, _ADAPTERS)


def test_verify_candidate_universe_sections() -> None:
    receipt = _receipt_for(E)
    ok_add = ObservedUniverse(candidate_scope="graphiti-job", universe_sha256=D, causal_prefix_sha256=E)
    verify_candidate_universe(receipt, ok_add, "add_episode")
    verify_candidate_universe(
        receipt, ObservedUniverse(candidate_scope="graphiti-job", universe_sha256=E), "finalize"
    )
    with pytest.raises(ReplayBlocked):
        verify_candidate_universe(
            receipt, ObservedUniverse(candidate_scope="graphiti-job", universe_sha256=E, causal_prefix_sha256=E),
            "add_episode",
        )
    with pytest.raises(ReplayBlocked):
        verify_candidate_universe(
            receipt, ObservedUniverse(candidate_scope="graphiti-job", universe_sha256=D, causal_prefix_sha256=D),
            "add_episode",
        )
    with pytest.raises(ReplayBlocked):
        verify_candidate_universe(
            receipt, ObservedUniverse(candidate_scope="other", universe_sha256=D, causal_prefix_sha256=E),
            "add_episode",
        )


# --------------------------------------------------------------------------- ReplayMiss


def test_replay_miss_is_not_an_exception() -> None:
    assert not issubclass(ReplayMiss, Exception)
    assert issubclass(ReplayMiss, BaseException)


@pytest.mark.asyncio
async def test_breaker_replay_miss_frees_the_half_open_probe() -> None:
    breaker = CircuitBreaker(name="t", failure_threshold=3, cooldown_seconds=0.0)

    async def timeout() -> str:
        raise asyncio.TimeoutError("down")

    for _ in range(3):
        with pytest.raises(asyncio.TimeoutError):
            await breaker.call(timeout)
    assert breaker._failures == 3

    async def miss() -> str:
        raise ReplayMiss()

    with pytest.raises(ReplayMiss):
        await breaker.call(miss)
    assert breaker._failures == 3  # no failure counted
    assert breaker._probe_in_flight is False
    assert breaker._state == CircuitState.HALF_OPEN  # not reopened

    async def ok() -> str:
        return "ok"

    assert await breaker.call(ok) == "ok"  # the next caller may probe
    assert breaker._state == CircuitState.CLOSED


class _Worker(IngestWorkerMixin):
    def __init__(self) -> None:
        self.q: asyncio.Queue[str] = asyncio.Queue()
        self._lease_recovery_poll_s = 0.05
        self._worker_id = "w1"
        self._queued_episode_ids: set[str] = set()
        self.graph_adapter = MagicMock()
        self.processed: list[str] = []

    def _queue(self) -> asyncio.Queue[str]:
        return self.q

    async def _recover_stale_episode_leases(self, limit: int = 100) -> None:
        return None

    async def _process_pending_episode(self, episode_uuid: str) -> None:
        if episode_uuid == "miss":
            raise ReplayMiss()
        self.processed.append(episode_uuid)


@pytest.mark.asyncio
async def test_worker_releases_the_claim_on_replay_miss_and_keeps_running() -> None:
    worker = _Worker()
    task = asyncio.create_task(worker._enrichment_worker_loop())
    worker.q.put_nowait("miss")
    worker.q.put_nowait("after")
    await asyncio.wait_for(worker.q.join(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    worker.graph_adapter.mark_episode_failed.assert_called_once_with("miss", "replay_miss", worker_id="w1")
    assert worker.processed == ["after"]


# --------------------------------------------------------------------------- READY call sites


def _ctx(capture: bool | None, adapter: Any) -> Any:
    return SimpleNamespace(
        episode_uuid="q1", worker_id="w", claimed={"processing_started_at": "t0", "name": "n", "content": "c"},
        claim_fence=ClaimFence(
            q_uuid="q1", worker_id="w", claim_started_at="t0", namespace_key="ns", reserved_twin_uuid="t1"
        ),
        gate_fence=GateFence(epoch=3), graph_adapter=adapter, graphiti_replay_capture=capture,
    )


@pytest.mark.asyncio
async def test_capture_off_still_calls_mark_episode_ready() -> None:
    adapter = MagicMock()
    adapter.mark_episode_ready.return_value = True
    ok = await enrichment_steps._mark_ready(
        _ctx(False, adapter), resolved_episode_uuid="t1", nodes_touched=2, edges_touched=3,
        node_uuids=["a"], edge_uuids=["b"], policy_empty_reason="why",
    )
    assert ok is True
    adapter.mark_episode_ready.assert_called_once_with(
        "q1", worker_id="w", resolved_episode_uuid="t1", nodes_touched=2, edges_touched=3,
        claim_started_at="t0", policy_empty_reason="why", coverage=ANY,
    )
    adapter.mark_episode_ready_with_receipt.assert_not_called()


@pytest.mark.asyncio
async def test_capture_off_without_a_policy_label_passes_no_reason_kwarg() -> None:
    adapter = MagicMock()
    adapter.mark_episode_ready.return_value = True
    await enrichment_steps._mark_ready(
        _ctx(False, adapter), resolved_episode_uuid="t1", nodes_touched=0, edges_touched=0,
        node_uuids=[], edge_uuids=[],
    )
    assert "policy_empty_reason" not in adapter.mark_episode_ready.call_args.kwargs


@pytest.mark.asyncio
async def test_capture_on_without_a_bound_capture_is_unavailable_and_off_the_loop() -> None:
    adapter = MagicMock()
    seen: list[int] = []

    def ready(*_a: Any, **kw: Any) -> str:
        seen.append(threading.get_ident())
        seen.append(kw["receipt_fields"]["unavailable_reason"])  # type: ignore[arg-type]
        assert kw["capture_id"] is None
        return "ready"

    adapter.mark_episode_ready_with_receipt.side_effect = ready
    ok = await enrichment_steps._mark_ready(
        _ctx(True, adapter), resolved_episode_uuid="t1", nodes_touched=1, edges_touched=1,
        node_uuids=["a"], edge_uuids=[], from_link=True,
    )
    assert ok is True
    assert seen[0] != threading.get_ident()
    assert seen[1] == "request_log_not_captured"
    adapter.mark_episode_ready.assert_not_called()


def _patch_staging(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {"stage": [], "delete": [], "subjects": []}
    monkeypatch.setattr("menhir.services.enrichment_steps_finalize.capture_unavailable_reason", lambda _l, _c: None)
    monkeypatch.setattr(
        "menhir.services.enrichment_steps_finalize.build_observation",
        lambda *_a, **_k: (GraphitiObservation(namespace="ns", source_episode_uuid="q1", capture_id="c"), [], []),
    )

    def stage(*a: Any, **k: Any) -> str:
        assert threading.get_ident() != main_thread
        calls["stage"].append((a, k))
        return D

    monkeypatch.setattr(enrichment_steps.observation_store, "stage", stage)
    monkeypatch.setattr(
        enrichment_steps.observation_store, "delete", lambda d, **_k: calls["delete"].append(d) or 1
    )
    monkeypatch.setattr(
        enrichment_steps.observation_store, "add_subjects",
        lambda ns, d, uuids, **_k: calls["subjects"].append((ns, d, list(uuids))) or len(list(uuids)),
    )
    return calls


main_thread = threading.get_ident()


async def _run_ready(adapter: Any) -> bool:
    capture, log = CandidateCapture(), GraphitiRequestLog()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("menhir.services.enrichment_steps_finalize.active_request_log", lambda: log)
        async with bound_candidate_capture(capture):
            return await enrichment_steps._mark_ready(
                _ctx(True, adapter), resolved_episode_uuid="t1", nodes_touched=1, edges_touched=1,
                node_uuids=["n1"], edge_uuids=["e1"],
            )


@pytest.mark.asyncio
async def test_capture_on_commit_keeps_the_staged_row_and_indexes_the_written_uuids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_staging(monkeypatch)
    adapter = MagicMock()
    adapter.mark_episode_ready_with_receipt.return_value = "ready"
    assert await _run_ready(adapter) is True
    assert calls["stage"][0][1] == {"twin_uuid": "t1", "queue_uuid": "q1"}
    assert calls["stage"][0][0][3] == 3  # gate epoch
    assert calls["delete"] == []
    assert calls["subjects"] == [("ns", D, ["n1", "e1"])]
    kw = adapter.mark_episode_ready_with_receipt.call_args.kwargs
    assert kw["gate_epoch"] == 3 and kw["namespace"] == "ns" and kw["twin_uuid"] == "t1"
    assert kw["receipt_fields"]["observation_sha256"] == D


@pytest.mark.asyncio
async def test_capture_on_not_owner_deletes_the_staged_row(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch_staging(monkeypatch)
    adapter = MagicMock()
    adapter.mark_episode_ready_with_receipt.return_value = "not_owner"
    assert await _run_ready(adapter) is False
    assert calls["delete"] == [D]
    assert calls["subjects"] == []


@pytest.mark.asyncio
async def test_capture_on_fenced_ready_deletes_the_staged_row_and_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_staging(monkeypatch)
    adapter = MagicMock()
    adapter.mark_episode_ready_with_receipt.side_effect = FenceLost("erasure_marker")
    with pytest.raises(FenceLost):
        await _run_ready(adapter)
    assert calls["delete"] == [D]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["ready", "not_owner"])
async def test_cancel_during_the_ready_write_settles_the_staged_row_by_its_outcome(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """Shutdown cancels the worker while its READY thread runs on. The row must survive a commit."""
    calls = _patch_staging(monkeypatch)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    settle = "add_subjects" if outcome == "ready" else "delete"
    recorded = getattr(store, settle)

    def settled(*args: Any, **kw: Any) -> Any:
        try:
            return recorded(*args, **kw)
        finally:
            finished.set()

    monkeypatch.setattr(store, settle, settled)

    def ready(*_a: Any, **_kw: Any) -> str:
        started.set()
        assert release.wait(10)
        return outcome

    adapter = MagicMock()
    adapter.mark_episode_ready_with_receipt.side_effect = ready
    task = asyncio.create_task(_run_ready(adapter))
    assert await asyncio.to_thread(started.wait, 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    assert await asyncio.to_thread(finished.wait, 10)

    assert bool(calls["delete"]) is (outcome == "not_owner")
    assert bool(calls["subjects"]) is (outcome == "ready")


@pytest.mark.asyncio
async def test_unknown_ready_outcome_keeps_the_staged_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """A connection lost around the commit may have committed, so nothing is deleted."""
    calls = _patch_staging(monkeypatch)
    adapter = MagicMock()
    adapter.mark_episode_ready_with_receipt.side_effect = ConnectionError("lost")
    with pytest.raises(ConnectionError):
        await _run_ready(adapter)
    assert not calls["delete"] and not calls["subjects"]


@pytest.mark.asyncio
async def test_stage_refused_propagates_and_nothing_is_written(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_staging(monkeypatch)

    def refuse(*_a: Any, **_k: Any) -> str:
        raise store.StageRefused("payload_missing")

    monkeypatch.setattr(enrichment_steps.observation_store, "stage", refuse)
    adapter = MagicMock()
    with pytest.raises(store.StageRefused):
        await _run_ready(adapter)
    adapter.mark_episode_ready_with_receipt.assert_not_called()


@pytest.mark.asyncio
async def test_observation_incomplete_makes_an_unavailable_receipt_and_stages_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_staging(monkeypatch)

    def incomplete(*_a: Any, **_k: Any) -> Any:
        raise store.ObservationIncomplete("x")

    monkeypatch.setattr("menhir.services.enrichment_steps_finalize.build_observation", incomplete)
    adapter = MagicMock()
    adapter.mark_episode_ready_with_receipt.return_value = "ready"
    assert await _run_ready(adapter) is True
    assert calls["stage"] == []
    fields = adapter.mark_episode_ready_with_receipt.call_args.kwargs["receipt_fields"]
    assert fields["unavailable_reason"] == "observation_incomplete"
    assert fields["observation_sha256"] is None


def test_add_subjects_indexes_written_uuids(tmp_path: Path) -> None:
    obs, digest, db = _staged(tmp_path)
    assert store.add_subjects("ns", digest, ["w1", "w2", "w1"], db_path=db) == 2
    import sqlite3

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT subject_uuid, role FROM graphiti_replay_subjects WHERE observation_sha256 = ? "
            "ORDER BY subject_uuid", (digest,),
        ).fetchall()
    finally:
        conn.close()
    assert ("w1", "written") in rows and ("w2", "written") in rows
    assert obs.digest() == digest


def test_capture_id_is_stable_and_random() -> None:
    a, b = CandidateCapture(), CandidateCapture()
    assert a.capture_id == a.capture_id and a.capture_id != b.capture_id
