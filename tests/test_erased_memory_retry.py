"""A memory submit refused by an erase (ADR 0028), offline: the intake mapping and the write itself.

The graph behaviour on both engines is in ``test_erased_memory_retry_online.py``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock

import pytest

from menhir.domain import IngestStatus
from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.ingest import CopySource, episode_ingest_key
from menhir.infrastructure import publish_fence
from menhir.infrastructure.episode_lifecycle import EpisodeLifecycleRepository
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import CopyFenced
from tests.test_idempotent_episode_submit import _anchor, _ConstraintError, _Intake, _session

pytestmark = pytest.mark.unit

COPY = CopySource(erasure_epoch=5, source_uuids=("cand",))
ANSWERS = [
    ("erasing_ops", "erase_in_progress"),
    ("retry_key_erased", "erased"),
    ("source_marked", "erased"),
]


def _fenced_adapter(place: str, reason: str) -> MagicMock:
    """An adapter whose admission refuses at ``place``: the re-read, the create or the winner read."""
    adapter = MagicMock()
    refused = CopyFenced(reason)
    if place == "re-read":
        adapter.find_episode_by_ingest_key.side_effect = [_anchor("body"), refused]
    elif place == "create":
        adapter.find_episode_by_ingest_key.return_value = None
        adapter.create_pending_episode.side_effect = refused
    else:
        adapter.find_episode_by_ingest_key.side_effect = [None, refused]
        adapter.create_pending_episode.side_effect = _ConstraintError("dup")
    return adapter


async def _submit(intake: _Intake, **kwargs: Any) -> Any:
    kwargs.setdefault("idempotency_key", "secret-key")
    return await intake.queue_episode_for_enrichment(
        "body", _session(), "claude-code", namespace="secret-ns", **kwargs
    )


@pytest.mark.parametrize("place", ["re-read", "create", "winner"])
@pytest.mark.parametrize("reason,code", ANSWERS)
async def test_a_refused_admission_reaches_the_caller_as_a_refusal(place, reason, code) -> None:
    adapter = _fenced_adapter(place, reason)
    with pytest.raises(ErasedWriteRefusedError) as raised:
        await _submit(_Intake(adapter, enrichment=True))
    assert (raised.value.code, raised.value.reason) == (code, reason)
    assert raised.value.__suppress_context__


@pytest.mark.parametrize("place", ["re-read", "create", "winner"])
async def test_a_reason_that_is_no_erase_answer_stays_copy_fenced(place) -> None:
    with pytest.raises(CopyFenced):
        await _submit(_Intake(_fenced_adapter(place, "epoch_moved")))


@pytest.mark.parametrize("place", ["create", "winner"])
@pytest.mark.parametrize("reason,code", ANSWERS)
async def test_a_copied_episode_keeps_the_fence_reason(place, reason, code) -> None:
    adapter = _fenced_adapter(place, reason)
    if place == "winner":
        adapter.find_episode_by_ingest_key.side_effect = [None, CopyFenced(reason)]
    with pytest.raises(CopyFenced) as raised:
        await _submit(_Intake(adapter), copy_source=COPY)
    assert raised.value.reason == reason
    for lookup in adapter.find_episode_by_ingest_key.call_args_list:
        assert lookup.kwargs == {}


async def test_a_resumed_candidate_adopts_its_committed_episode_during_an_erase() -> None:
    adapter = MagicMock()

    def find(_key: str, *, admitted_namespace: str | None = None) -> dict:
        if admitted_namespace is not None:
            raise CopyFenced("erasing_ops")
        return _anchor("body", "ep-committed")

    adapter.find_episode_by_ingest_key.side_effect = find
    result = await _submit(_Intake(adapter), copy_source=COPY)
    assert (result.episode_id, result.idempotent_replay) == ("ep-committed", True)
    adapter.create_pending_episode.assert_not_called()


async def test_a_hit_is_re_read_under_the_admission_and_a_node_that_is_gone_is_created() -> None:
    adapter = MagicMock()
    adapter.find_episode_by_ingest_key.side_effect = [_anchor("body"), None]
    result = await _submit(_Intake(adapter))
    assert result.status == IngestStatus.QUEUED and result.idempotent_replay is False
    key = episode_ingest_key("secret-key", "secret-ns")
    reread = adapter.find_episode_by_ingest_key.call_args_list[1]
    assert (reread.args, reread.kwargs) == ((key,), {"admitted_namespace": "secret-ns"})
    adapter.create_pending_episode.assert_called_once()


async def test_a_driver_error_in_the_re_read_is_failed_without_the_driver_text() -> None:
    adapter = MagicMock()
    adapter.find_episode_by_ingest_key.side_effect = [
        _anchor("body"),
        RuntimeError("bolt://secret-host refused"),
    ]
    result = await _submit(_Intake(adapter))
    assert result.status == IngestStatus.FAILED
    assert "RuntimeError" in result.error and "secret-host" not in result.error
    adapter.create_pending_episode.assert_not_called()


@pytest.mark.parametrize("key", ["secret-key", None])
async def test_a_refused_write_records_and_enqueues_nothing(key, caplog) -> None:
    adapter = MagicMock()
    adapter.find_episode_by_ingest_key.return_value = None
    adapter.create_pending_episode.side_effect = CopyFenced("erasing_ops")
    intake = _Intake(adapter, enrichment=True)
    caplog.set_level(logging.WARNING, logger="menhir.services.ingest_intake")
    with pytest.raises(ErasedWriteRefusedError):
        await _submit(intake, idempotency_key=key, user_statement="body")
    adapter.record_turn_evidence.assert_not_called()
    adapter.link_episode_admission.assert_not_called()
    adapter.create_evidence_projection.assert_not_called()
    adapter.record_admission_audit.assert_not_called()
    intake._enqueue_pending_episode.assert_not_awaited()
    intake._ensure_enrichment_worker.assert_not_awaited()
    [warning] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    message = warning.getMessage()
    assert "session-1" in message and "erasing_ops" in message
    assert not any(text in message for text in ("body", "secret-key", "secret-ns"))


async def test_the_synchronous_ingest_does_not_turn_a_refusal_into_failed() -> None:
    adapter = MagicMock()
    adapter.create_pending_episode.side_effect = CopyFenced("erasing_ops")
    with pytest.raises(ErasedWriteRefusedError):
        await _Intake(adapter, enrichment=True).ingest_episode("body", _session(), "claude-code")


class _FencedGraph:
    """A Neo4j-shaped double holding one anchor, recording every statement."""

    ROW = {
        "uuid": "ep-old",
        "processing_state": "READY",
        "namespace": "ns-a",
        "ingest_request_sha256": "D",
    }

    def __init__(self, erasing_ops: int = 0) -> None:
        self.erasing_ops = erasing_ops
        self.statements: list[str] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_: Any) -> list[dict]:
        self.statements.append(query)
        if "MATCH (n:Episodic {ingest_key" in query:
            return [dict(self.ROW)]
        return [{"epoch": 3, "erasing_ops": self.erasing_ops, "marked": []}]

    def execute_write(self, work: Any) -> Any:
        return work(self)


def _lookup_on(graph: _FencedGraph, **kwargs: Any) -> dict | None:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = graph
    return repo.find_episode_by_ingest_key("K", **kwargs)


def test_the_admitted_lookup_reads_the_same_row_after_the_fence_statements() -> None:
    plain, admitted = _FencedGraph(), _FencedGraph()
    row = _lookup_on(admitted, admitted_namespace="ns-a")
    assert row == _lookup_on(plain) and row["uuid"] == "ep-old"
    assert len(plain.statements) == 1
    assert len(admitted.statements) == 3  # fence lock, recheck, then the read
    assert "EvidenceNamespaceFence" in admitted.statements[0]
    assert admitted.statements[-1] == plain.statements[0]


def test_the_admitted_lookup_is_not_read_while_an_erase_is_listed() -> None:
    graph = _FencedGraph(erasing_ops=1)
    with pytest.raises(CopyFenced, match="erasing_ops"):
        _lookup_on(graph, admitted_namespace="ns-a")
    assert not any("ingest_key" in statement for statement in graph.statements)


def test_the_admitted_lookup_is_admitted_as_new_text_without_retry_keys(monkeypatch) -> None:
    admissions: list[tuple] = []

    def admit(_neo4j: Any, key: str, epoch: Any, sources: Any, work: Any, **kwargs: Any) -> list:
        admissions.append((key, epoch, tuple(sources), kwargs))
        return []

    monkeypatch.setattr(publish_fence, "execute_copy_fenced", admit)
    assert _lookup_on(_FencedGraph(), admitted_namespace="ns-a") is None
    assert admissions == [("ns-a", publish_fence.NEW_TEXT, (), {})]


def test_the_adapter_forwards_admitted_namespace_only_when_set() -> None:
    adapter = object.__new__(MemoryGraphAdapter)
    adapter._episodes = MagicMock()
    adapter.find_episode_by_ingest_key("K")
    adapter.find_episode_by_ingest_key("K", admitted_namespace="ns-a")
    calls = adapter._episodes.find_episode_by_ingest_key.call_args_list
    assert [(c.args, c.kwargs) for c in calls] == [
        (("K",), {}),
        (("K",), {"admitted_namespace": "ns-a"}),
    ]


@pytest.mark.parametrize("ingest_key", ["k", None])
def test_falkor_reads_the_episode_clock_while_the_lock_is_held(
    ingest_key, tmp_path, monkeypatch
) -> None:
    """A queue stamp read before the wait would predate the episodes written meanwhile."""
    from menhir.infrastructure import episode_lifecycle_core
    from menhir.infrastructure.falkor import FalkorLiteRepository

    store = FalkorLiteRepository(tmp_path / "unused.rdb")
    held: list[Any] = []
    written: list[dict[str, Any]] = []
    real_hold = store.fence_locks.hold

    @contextmanager
    def hold(keys: Any) -> Iterator[None]:
        with real_hold(keys):
            held.append(keys)
            try:
                yield
            finally:
                held.pop()

    def execute(query: str, params: dict[str, Any] | None = None, **_: Any) -> list[dict]:
        if "MERGE (n:Episodic" in query:
            written.append(params or {})
        return []

    def clock(_now: Any) -> str:
        assert held, "the clock was read outside the fence lock"
        return "2026-12-23T00:00:00.000000Z"

    monkeypatch.setattr(store.fence_locks, "hold", hold)
    monkeypatch.setattr(store, "execute", execute)
    monkeypatch.setattr(episode_lifecycle_core, "encode_instant", clock)
    repo = EpisodeLifecycleRepository()
    repo.neo4j = store

    repo.create_pending_episode(
        episode_uuid="u1", name="n", content="c", session_id="s", user_id="u",
        source="x", source_confidence=0.5, ingest_key=ingest_key,
    )

    assert [params["episode_now"] for params in written] == ["2026-12-23T00:00:00.000000Z"]
