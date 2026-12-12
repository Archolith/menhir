"""Ordered namespace rebuild for re-extraction (#469); no graph, no model.

``rebuild_episode`` decides, from the queue node's state, whether to resume a PENDING episode,
reset a FAILED one, or report it unavailable -- and only then calls ``migrate_episode`` with the
original twin uuid (no new twin). Every branch is pinned here against fakes: the graph, its
backend and the run are plain objects, ``prepare`` and ``migrate_episode`` are replaced on the
module, and the async entry point is driven with ``asyncio.run`` from sync tests.
``plan_namespace``, ``plan_rows``, ``plan_from_rows``, ``namespace_erased``, ``rebuild_done`` and
``queue_access_probe`` are pure over the same fakes, with the plan round-tripped through a real
PaidAnswerStore.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from menhir.infrastructure.graphiti_migrate_paid_store import PaidAnswerStore
from menhir.services import graphiti_reextract as mod
from menhir.services.graphiti_replay import (
    FINALIZE_INTERRUPTED,
    REUSED,
    UNAVAILABLE,
    ReplayBlocked,
    ReplayRefused,
    ReplayResult,
    SourceEpisode,
    classify_blocked,
)


# --------------------------------------------------------------------------- fakes


class _Run:
    def __init__(self) -> None:
        self.setups: list[str] = []

    def setup(self, namespace: str) -> object:
        self.setups.append(namespace)
        return object()


class _Backend:
    def __init__(
        self,
        *,
        state: dict | None = None,
        access: dict | None = None,
        published: list | None = None,
        run_queues: list | None = None,
    ) -> None:
        self.state = state
        self.access = access if access is not None else {"tu": "q1"}
        self.published = published or []
        self.run_queues = run_queues or []
        self.state_calls: list[str] = []

    def reextract_queue_state(self, q: str) -> dict | None:
        self.state_calls.append(q)
        return self.state

    def replay_source_access(self, q: str, t: str) -> dict:
        return dict(self.access)

    def replay_published_sources(self, ns: str) -> list:
        return list(self.published)

    def reextract_run_queues(self, ns: str, run_id: str) -> list:
        return list(self.run_queues)


class _Graph:
    def __init__(self, backend: _Backend, *, reset_ok: bool = True):
        self.backend = backend
        self._reset_ok = reset_ok
        self.reset_calls: list[str] = []

    def force_reset_failed_episode(self, q: str) -> bool:
        self.reset_calls.append(q)
        return self._reset_ok


class _Recorder:
    def __init__(self) -> None:
        self.prepare_calls: list[dict] = []
        self.migrate_calls: list[dict] = []
        self.prepare_error: Exception | None = None


@pytest.fixture()
def rec(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    r = _Recorder()

    def fake_prepare(source: SourceEpisode, sidecar: object, *, mode: str, migration: object):
        r.prepare_calls.append({"source": source, "sidecar": sidecar, "mode": mode})
        if r.prepare_error is not None:
            raise r.prepare_error
        return None

    async def fake_migrate(source: SourceEpisode, **kwargs: object) -> ReplayResult:
        r.migrate_calls.append({"source": source, **kwargs})
        return ReplayResult(REUSED)

    monkeypatch.setattr(mod, "prepare", fake_prepare)
    monkeypatch.setattr(mod, "migrate_episode", fake_migrate)
    return r


def _source() -> SourceEpisode:
    return SourceEpisode(
        namespace="ns1",
        queue_uuid="q1",
        twin_uuid="t1",
        queue={"uuid": "q1"},
        twin_row={"uuid": "t1"},
    )


def _call(graph: _Graph, run: _Run | None = None) -> ReplayResult:
    return asyncio.run(
        mod.rebuild_episode(
            _source(),
            worker=object(),
            graph=graph,
            source_sidecar="x.db",
            run=run or _Run(),
            run_id="R",
        )
    )


def _ready_other_run() -> tuple[_Graph, _Run]:
    backend = _Backend(state={"state": "READY", "resolved": "t1", "run_id": "OTHER"})
    return _Graph(backend), _Run()


def _published(twin, queue):
    return {"twin": twin, "queue": queue}


# --------------------------------------------------------------------------- rebuild_episode


def test_rebuild_queue_missing(rec: _Recorder) -> None:
    graph = _Graph(_Backend(state=None))
    result = _call(graph)
    assert result.outcome == UNAVAILABLE
    assert result.reason == "queue_node_missing"
    assert rec.prepare_calls == []
    assert graph.reset_calls == []
    assert rec.migrate_calls == []


def test_rebuild_prepare_blocked(rec: _Recorder) -> None:
    graph, _run = _ready_other_run()
    rec.prepare_error = ReplayBlocked("observation missing")
    result = _call(graph)
    assert rec.prepare_calls
    assert rec.migrate_calls == []
    expected_outcome, expected_reason = classify_blocked("observation missing")
    assert result.outcome == expected_outcome
    assert result.reason == expected_reason


def test_rebuild_not_erased_by_run(rec: _Recorder) -> None:
    graph, run = _ready_other_run()
    result = _call(graph, run)
    assert result.outcome == UNAVAILABLE
    assert result.reason == "not_erased_by_run"
    assert rec.migrate_calls == []


def test_rebuild_pending_migrates_with_original_twin(rec: _Recorder) -> None:
    backend = _Backend(state={"state": "PENDING", "resolved": None, "run_id": "R"})
    graph = _Graph(backend)
    result = _call(graph)
    assert result.outcome == REUSED
    assert graph.reset_calls == []
    assert len(rec.migrate_calls) == 1
    call = rec.migrate_calls[0]
    assert call["seed"] is mod._no_seed
    assert "twin_uuid" not in call
    assert call["target_graph"] is graph


def test_rebuild_failed_resets_then_migrates(rec: _Recorder) -> None:
    backend = _Backend(state={"state": "FAILED", "resolved": None, "run_id": "R"})
    graph = _Graph(backend)
    result = _call(graph)
    assert result.outcome == REUSED
    assert graph.reset_calls == ["q1"]
    assert len(rec.migrate_calls) == 1


def test_rebuild_failed_reset_refused(rec: _Recorder) -> None:
    backend = _Backend(state={"state": "FAILED", "resolved": None, "run_id": "R"})
    graph = _Graph(backend, reset_ok=False)
    result = _call(graph)
    assert result.outcome == UNAVAILABLE
    assert result.reason == "reset_refused"
    assert graph.reset_calls == ["q1"]
    assert rec.migrate_calls == []


def test_rebuild_enriching_unresolved(rec: _Recorder) -> None:
    backend = _Backend(state={"state": "ENRICHING", "resolved": None, "run_id": "R"})
    graph = _Graph(backend)
    result = _call(graph)
    assert result.outcome == UNAVAILABLE
    assert result.reason.startswith("in_place_state")
    assert graph.reset_calls == []
    assert rec.migrate_calls == []


def test_rebuild_resolved_not_ready(rec: _Recorder) -> None:
    backend = _Backend(state={"state": "ENRICHING", "resolved": "tNEW", "run_id": "R"})
    graph = _Graph(backend)
    result = _call(graph)
    assert result.outcome == UNAVAILABLE
    assert result.reason.startswith(FINALIZE_INTERRUPTED)
    assert graph.reset_calls == []
    assert rec.migrate_calls == []


def test_rebuild_resolved_ready_already_linked(rec: _Recorder) -> None:
    backend = _Backend(state={"state": "READY", "resolved": "t1", "run_id": "R"})
    graph = _Graph(backend)
    result = _call(graph)
    assert result.outcome == UNAVAILABLE
    assert result.reason == "already_linked"
    assert graph.reset_calls == []
    assert rec.migrate_calls == []


# --------------------------------------------------------------------------- plan_namespace


def test_plan_namespace_seq_order_and_twin_row() -> None:
    backend = _Backend(
        published=[
            _published(
                {"uuid": "t1", "ingest_graphiti_publish_seq": 5, "content": "dropped"},
                {"uuid": "q1", "processing_state": "READY", "resolved_episode_uuid": "t1"},
            ),
            _published(
                {"uuid": "t2", "ingest_graphiti_publish_seq": 2},
                {"uuid": "q2", "processing_state": "READY", "resolved_episode_uuid": "t2"},
            ),
        ]
    )
    sources = mod.plan_namespace(backend, "ns1", store_id="s1")
    assert [s.queue_uuid for s in sources] == ["q2", "q1"]
    s = sources[0]
    assert s.twin_uuid == "t2"
    assert s.seq == 2
    assert s.twin_row == {
        "ingest_graphiti_publish_seq": 2,
        "uuid": "t2",
        "namespace": "ns1",
        "episode_id": "q2",
    }
    assert "content" not in s.twin_row


def test_plan_namespace_no_queue() -> None:
    backend = _Backend(published=[_published({"uuid": "t1"}, None)])
    with pytest.raises(ReplayRefused):
        mod.plan_namespace(backend, "ns1", store_id="s1")


def test_plan_namespace_queue_not_ready() -> None:
    backend = _Backend(
        published=[_published(
            {"uuid": "t1"},
            {"uuid": "q1", "processing_state": "PENDING", "resolved_episode_uuid": "t1"},
        )]
    )
    with pytest.raises(ReplayRefused):
        mod.plan_namespace(backend, "ns1", store_id="s1")


def test_plan_namespace_queue_linked_to_another_twin() -> None:
    backend = _Backend(
        published=[_published(
            {"uuid": "t1"},
            {"uuid": "q1", "processing_state": "READY", "resolved_episode_uuid": "t9"},
        )]
    )
    with pytest.raises(ReplayRefused):
        mod.plan_namespace(backend, "ns1", store_id="s1")


# --------------------------------------------------------------------------- plan_rows / plan_from_rows round trip


def _plan_backend(run_queues):
    class _PlanBackend:
        def replay_published_sources(self, ns):
            return []

        def reextract_run_queues(self, ns, run_id):
            return list(run_queues)

        def replay_source_access(self, q, t):
            return {"tu": q}

    return _PlanBackend()


def test_plan_rows_from_rows_round_trip(tmp_path: Path) -> None:
    store = PaidAnswerStore(tmp_path / "run.db")
    backend = _Backend(
        published=[
            _published(
                {
                    "uuid": "t1",
                    "ingest_graphiti_publish_seq": 3,
                    "ingest_graphiti_observation_sha256": "sha1",
                },
                {"uuid": "q1", "processing_state": "READY", "resolved_episode_uuid": "t1"},
            ),
        ]
    )
    sources = mod.plan_namespace(backend, "ns1", store_id="s1")
    rows = mod.plan_rows(sources)
    store.save_rebuild_plan("run", "ns1", rows, entity_scope="SESSION")
    assert store.load_rebuild_plan("run", "ns1") == rows
    plan_backend = _plan_backend(
        [
            {
                "uuid": "q1",
                "processing_state": "READY",
                "resolved_episode_uuid": "t1",
            }
        ]
    )
    restored = mod.plan_from_rows(plan_backend, "ns1", rows, "run", store_id="s1")
    assert [s.queue_uuid for s in restored] == ["q1"]
    assert restored[0].twin_uuid == "t1"
    assert restored[0].seq == 3
    assert restored[0].twin_row == sources[0].twin_row


def test_plan_from_rows_missing_queue(tmp_path: Path) -> None:
    store = PaidAnswerStore(tmp_path / "run.db")
    rows = [
        {
            "queue_uuid": "qgone",
            "twin_uuid": "t1",
            "seq": 1,
            "observation_sha256": "sha",
            "twin_row": {"uuid": "t1"},
        }
    ]
    store.save_rebuild_plan("run", "ns1", rows, entity_scope="SESSION")
    plan_backend = _plan_backend([])
    with pytest.raises(ReplayRefused):
        mod.plan_from_rows(plan_backend, "ns1", rows, "run", store_id="s1")


def test_save_rebuild_plan_different_plan_raises(tmp_path: Path) -> None:
    store = PaidAnswerStore(tmp_path / "run.db")
    rows = [
        {
            "queue_uuid": "q1",
            "twin_uuid": "t1",
            "seq": 1,
            "observation_sha256": "sha",
            "twin_row": {"uuid": "t1"},
        }
    ]
    store.save_rebuild_plan("run", "ns1", rows, entity_scope="SESSION")
    with pytest.raises(ValueError):
        store.save_rebuild_plan("run", "ns1", [dict(rows[0], twin_uuid="t2")], entity_scope="SESSION")


def test_save_rebuild_plan_same_plan_twice_noop(tmp_path: Path) -> None:
    store = PaidAnswerStore(tmp_path / "run.db")
    rows = [
        {
            "queue_uuid": "q1",
            "twin_uuid": "t1",
            "seq": 1,
            "observation_sha256": "sha",
            "twin_row": {"uuid": "t1"},
        }
    ]
    first = store.save_rebuild_plan("run", "ns1", rows, entity_scope="SESSION")
    second = store.save_rebuild_plan("run", "ns1", rows, entity_scope="SESSION")
    assert first == second


def test_save_rebuild_plan_not_json_safe(tmp_path: Path) -> None:
    store = PaidAnswerStore(tmp_path / "run.db")
    rows = [
        {
            "queue_uuid": "q1",
            "twin_uuid": "t1",
            "seq": 1,
            "observation_sha256": "sha",
            "twin_row": {"uuid": "t1", "bad": object()},
        }
    ]
    with pytest.raises(TypeError):
        store.save_rebuild_plan("run", "ns1", rows, entity_scope="SESSION")


# --------------------------------------------------------------------------- namespace_erased


def test_namespace_erased_true() -> None:
    backend = _Backend(run_queues=[{"uuid": "q1"}, {"uuid": "q2"}])
    assert mod.namespace_erased(backend, "ns1", ["q1", "q2"], "R") is True


def test_namespace_erased_false_empty_plan() -> None:
    backend = _Backend(run_queues=[{"uuid": "q1"}])
    assert mod.namespace_erased(backend, "ns1", [], "R") is False


def test_namespace_erased_false_missing() -> None:
    backend = _Backend(run_queues=[{"uuid": "q1"}])
    assert mod.namespace_erased(backend, "ns1", ["q1", "q2"], "R") is False


# --------------------------------------------------------------------------- rebuild_done


def test_rebuild_done() -> None:
    done = {"state": "READY", "resolved": "t1", "run_id": "R"}
    assert mod.rebuild_done(_Backend(state=done), "q1", "t1", "R") is True
    assert mod.rebuild_done(_Backend(state=done), "q1", "t1", "OTHER") is False
    assert (
        mod.rebuild_done(
            _Backend(state={"state": "PENDING", "resolved": "t1", "run_id": "R"}), "q1", "t1", "R"
        )
        is False
    )
    assert (
        mod.rebuild_done(
            _Backend(state={"state": "READY", "resolved": None, "run_id": "R"}), "q1", "t1", "R"
        )
        is False
    )
    assert mod.rebuild_done(_Backend(state=None), "q1", "t1", "R") is False


# --------------------------------------------------------------------------- queue_access_probe


def test_queue_access_probe() -> None:
    def probe(access: dict) -> str:
        return mod.queue_access_probe(_Backend(access=access), "q1")()

    assert probe({"tu": "q1"}) == "allowed"
    assert probe({"tu": None}) == "erased"
    assert probe({"tu": "q1", "qe": "2026-01-01"}) == "erased"
    assert probe({"tu": "q1", "qs": "deleted_by_user"}) == "erased"
