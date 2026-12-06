"""State machine of in-place re-extraction (#469); no graph, no model.

``reextract_episode`` decides, from the queue node's state, whether to detach a READY episode,
resume one this run already detached, or report the episode unavailable -- and only then calls
``migrate_episode``. Every branch is pinned here against fakes: the graph, its backend and the
run are plain objects, ``prepare`` and ``migrate_episode`` are replaced on the module, and the
async entry point is driven with ``asyncio.run`` from sync tests. ``plan_sources``,
``reextract_done`` and ``queue_access_probe`` are pure over the same fakes.
"""

from __future__ import annotations

import asyncio

import pytest

from menhir.infrastructure.episode_reextract_detach import DetachRefused
from menhir.services import graphiti_reextract as mod
from menhir.services.graphiti_replay import (
    REUSED,
    UNAVAILABLE,
    ReplayBlocked,
    ReplayResult,
    SourceEpisode,
    classify_blocked,
)
from menhir.services.graphiti_reextract import (
    plan_sources,
    queue_access_probe,
    reextract_done,
    reextract_episode,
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
    def __init__(self, backend: _Backend, *, refuse: str | None = None, reset_ok: bool = True):
        self.backend = backend
        self._refuse = refuse
        self._reset_ok = reset_ok
        self.detach_calls: list[dict] = []
        self.reset_calls: list[str] = []

    def detach_ready_episode_for_reextraction(
        self, q: str, *, namespace_key: str, max_unknown: int, run_id: str
    ) -> object:
        self.detach_calls.append(
            {"q": q, "namespace_key": namespace_key, "max_unknown": max_unknown, "run_id": run_id}
        )
        if self._refuse is not None:
            raise DetachRefused(self._refuse)
        return object()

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
        namespace="ns1", queue_uuid="q1", twin_uuid="t1",
        queue={"uuid": "q1"}, twin_row={"uuid": "t1"},
    )


def _call(graph: _Graph, run: _Run | None = None) -> ReplayResult:
    return asyncio.run(
        reextract_episode(
            _source(), worker=object(), graph=graph, source_sidecar="x.db",
            run=run or _Run(), run_id="R",
        )
    )


def _ready_other_run() -> tuple[_Graph, _Run]:
    backend = _Backend(state={"state": "READY", "resolved": "t1", "run_id": "OTHER"})
    graph, run = _Graph(backend), _Run()
    return graph, run


# --------------------------------------------------------------------------- detach path


def test_1_ready_other_run_detaches_then_migrates(rec: _Recorder) -> None:
    graph, run = _ready_other_run()
    result = _call(graph, run)
    assert result.outcome == "reused"
    assert graph.detach_calls == [
        {"q": "q1", "namespace_key": "ns1", "max_unknown": 0, "run_id": "R"}
    ]
    assert len(rec.migrate_calls) == 1
    call = rec.migrate_calls[0]
    assert call["target_graph"] is graph
    assert call["worker"] is not None
    assert isinstance(call["twin_uuid"], str) and call["twin_uuid"]
    assert call["twin_uuid"] != "t1"
    assert run.setups == ["ns1"]


def test_2_ready_never_reextracted_detaches(rec: _Recorder) -> None:
    backend = _Backend(state={"state": "READY", "resolved": "t1", "run_id": None})
    graph = _Graph(backend)
    result = _call(graph)
    assert result.outcome == "reused"
    assert len(graph.detach_calls) == 1
    assert graph.detach_calls[0]["run_id"] == "R"


def test_3_detach_refused_reports_unavailable(rec: _Recorder) -> None:
    backend = _Backend(state={"state": "READY", "resolved": "t1", "run_id": "OTHER"})
    graph = _Graph(backend, refuse="erasing_ops")
    result = _call(graph)
    assert result.outcome == UNAVAILABLE
    assert result.reason == "detach_refused: erasing_ops"
    assert rec.migrate_calls == []


def test_4_prepare_blocked_stops_before_detach(rec: _Recorder) -> None:
    graph, _run = _ready_other_run()
    rec.prepare_error = ReplayBlocked("observation missing")
    result = _call(graph)
    assert graph.detach_calls == []
    assert rec.migrate_calls == []
    expected_outcome, expected_reason = classify_blocked("observation missing")
    assert result.outcome == expected_outcome
    assert result.reason == expected_reason
    assert result.outcome != "reused"


# --------------------------------------------------------------------------- resume path


def _resume_backend(state: str) -> _Backend:
    return _Backend(
        state={
            "state": state, "resolved": None, "run_id": "R",
            "reextracted_from": ["t0:3", "t1:7"],
        }
    )


def test_5_resume_pending_migrates_without_detach(rec: _Recorder) -> None:
    graph = _Graph(_resume_backend("PENDING"))
    result = _call(graph)
    assert result.outcome == "reused"
    assert graph.detach_calls == []
    assert graph.reset_calls == []
    assert len(rec.migrate_calls) == 1


def test_6_resume_failed_resets_then_migrates(rec: _Recorder) -> None:
    graph = _Graph(_resume_backend("FAILED"))
    result = _call(graph)
    assert result.outcome == "reused"
    assert graph.reset_calls == ["q1"]
    assert graph.detach_calls == []
    assert len(rec.migrate_calls) == 1


def test_6b_resume_failed_reset_refused(rec: _Recorder) -> None:
    graph = _Graph(_resume_backend("FAILED"), reset_ok=False)
    result = _call(graph)
    assert result.outcome == UNAVAILABLE
    assert result.reason == "reset_refused"
    assert graph.reset_calls == ["q1"]
    assert rec.migrate_calls == []


def test_7_resume_enriching_is_reported(rec: _Recorder) -> None:
    graph = _Graph(_resume_backend("ENRICHING"))
    result = _call(graph)
    assert result.outcome == UNAVAILABLE
    assert result.reason == "in_place_state: ENRICHING"
    assert graph.detach_calls == []
    assert rec.migrate_calls == []


def test_8_detached_for_another_twin_is_reported(rec: _Recorder) -> None:
    backend = _Backend(
        state={"state": "PENDING", "resolved": None, "run_id": "R", "reextracted_from": ["t9:1"]}
    )
    graph = _Graph(backend)
    result = _call(graph)
    assert result.outcome == UNAVAILABLE
    assert result.reason.startswith("in_place_state")
    assert graph.detach_calls == []
    assert rec.migrate_calls == []


def test_9_linked_by_this_run_without_ready_is_finalize_interrupted(rec: _Recorder) -> None:
    backend = _Backend(state={"state": "ENRICHING", "resolved": "tNEW", "run_id": "R"})
    graph = _Graph(backend)
    result = _call(graph)
    assert result.outcome == UNAVAILABLE
    assert result.reason.startswith("finalize_interrupted")
    assert graph.detach_calls == []
    assert rec.migrate_calls == []


def test_10_own_finished_work_is_never_detached(rec: _Recorder) -> None:
    backend = _Backend(state={"state": "READY", "resolved": "t1", "run_id": "R"})
    graph = _Graph(backend)
    result = _call(graph)
    assert result.outcome == UNAVAILABLE
    assert result.reason == "in_place_state: READY"
    assert graph.detach_calls == []
    assert rec.migrate_calls == []


def test_11_missing_queue_node(rec: _Recorder) -> None:
    graph = _Graph(_Backend(state=None))
    result = _call(graph)
    assert result.outcome == UNAVAILABLE
    assert result.reason == "queue_node_missing"
    assert rec.prepare_calls == []
    assert graph.detach_calls == []
    assert rec.migrate_calls == []


def test_12_each_call_gets_a_fresh_twin_uuid(rec: _Recorder) -> None:
    graph, run = _ready_other_run()
    first = _call(graph, run)
    second = _call(graph, run)
    assert first.outcome == second.outcome == "reused"
    assert len(rec.migrate_calls) == 2
    assert rec.migrate_calls[0]["twin_uuid"] != rec.migrate_calls[1]["twin_uuid"]


# --------------------------------------------------------------------------- helpers


def test_13_reextract_done() -> None:
    done = {"state": "READY", "resolved": "x", "run_id": "R"}
    assert reextract_done(_Backend(state=done), "q1", "R") is True
    assert reextract_done(_Backend(state=done), "q1", "OTHER") is False
    assert reextract_done(_Backend(state={"state": "PENDING", "resolved": "x", "run_id": "R"}),
                          "q1", "R") is False
    assert reextract_done(_Backend(state={"state": "READY", "resolved": None, "run_id": "R"}),
                          "q1", "R") is False
    assert reextract_done(_Backend(state=None), "q1", "R") is False


def test_14_queue_access_probe() -> None:
    def probe(access: dict) -> str:
        return queue_access_probe(_Backend(access=access), "q1")()

    assert probe({"tu": "q1"}) == "allowed"
    assert probe({"tu": None}) == "erased"
    assert probe({"tu": "q1", "qe": "2026-01-01"}) == "erased"
    assert probe({"tu": "q1", "qs": "deleted_by_user"}) == "erased"


def test_15_plan_sources_order_receipt_copy_and_only() -> None:
    backend = _Backend(
        published=[
            {"twin": {"uuid": "t1", "ingest_graphiti_publish_seq": 5},
             "queue": {"uuid": "q1", "processing_state": "READY"}},
            {"twin": {"uuid": "t2", "ingest_graphiti_publish_seq": 2},
             "queue": {"uuid": "q2", "processing_state": "READY", "reextract_run_id": "R"}},
        ],
        run_queues=[
            {"uuid": "q3", "processing_state": "PENDING", "resolved_episode_uuid": None,
             "reextracted_from": ["t3:1"],
             "reextract_src_ingest_graphiti_publish_seq": 1,
             "reextract_src_ingest_graphiti_observation_sha256": "abc"},
        ],
    )
    sources = plan_sources(backend, "ns1", "R", store_id="s1")
    assert [s.queue_uuid for s in sources] == ["q3", "q1"]
    q3 = sources[0]
    assert q3.twin_uuid == "t3"
    assert q3.twin_row["ingest_graphiti_observation_sha256"] == "abc"
    assert q3.twin_row["uuid"] == "t3"
    assert q3.twin_row["namespace"] == "ns1"
    assert q3.twin_row["episode_id"] == "q3"
    assert q3.seq == 1
    assert [s.queue_uuid for s in plan_sources(backend, "ns1", "R", store_id="s1",
                                               only={"q1"})] == ["q1"]
