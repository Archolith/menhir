"""#469 resume: an episode whose publish committed but whose READY did not is reported, not retried."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.graph_backend import GraphBackend, GraphOperationNotImplemented
from menhir.infrastructure.graphiti_migrate_paid_store import PaidAnswerStore
from menhir.infrastructure.graphiti_replay_serving import (
    ReplayBudgetExhausted,
    ReplayContext,
    active_replay_context,
)
from menhir.services import graphiti_replay as svc

D = "d" * 64


class _Worker:
    def __init__(self, job: Any = None) -> None:
        self.job = job
        self.processed: list[str] = []
        self.released: list[str] = []

    async def _process_pending_episode(self, queue_uuid: str) -> None:
        self.processed.append(queue_uuid)
        if self.job is not None:
            self.job(active_replay_context())

    async def _release_replay_failure(self, _queue_uuid: str, reason: str) -> None:
        self.released.append(reason)


class _Backend:
    """Records the calls seed_target makes; ``link`` is what replay_queue_link_state reports."""

    def __init__(self, link: str | None) -> None:
        self.link = link
        self.calls: list[str] = []

    def replay_queue_link_state(self, _queue_uuid: str) -> str | None:
        self.calls.append("replay_queue_link_state")
        return self.link

    def prepare_replay_seed(self, episode: Any, turns: Any) -> tuple[Any, Any]:
        return dict(episode), turns

    def reset_incomplete_replay_episode(self, _queue_uuid: str) -> None:
        self.calls.append("reset_incomplete_replay_episode")

    def restore_replay_episode_metadata(self, *_a: Any) -> None:
        self.calls.append("restore_replay_episode_metadata")


class _Target:
    def __init__(self, link: str | None) -> None:
        self.backend = _Backend(link)

    def create_pending_episode(self, **_kw: Any) -> None:
        self.backend.calls.append("create_pending_episode")


def _source() -> svc.SourceEpisode:
    return svc.SourceEpisode(namespace="n", queue_uuid="q", twin_uuid="t", queue={}, twin_row={})


def _prepare(monkeypatch: pytest.MonkeyPatch, *, migrate: bool) -> None:
    def prepare(source: Any, _sidecar: Any, *, mode: str, migration: Any = None) -> Any:
        if migrate:
            ctx = ReplayContext(mode=mode, budget=migration.budget,
                                source_identical=migration.source_identical,
                                on_leave=migration.on_leave)
        else:
            ctx = ReplayContext(mode=mode)
        return SimpleNamespace(context=ctx, attempts=0)

    monkeypatch.setattr(svc, "prepare", prepare)


def _migrate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, job: Any, *, link: str | None,
    state: str = "READY", seed: Any = None,
) -> tuple[svc.ReplayResult, svc.MigrationRun, _Worker]:
    store = PaidAnswerStore(tmp_path / "run.db")
    store.sink("r", "n", "q")("x", 0, {"kept": True}, 0.0)
    run = svc.MigrationRun.open(
        "r", store, max_spend_usd=1.0, settings_sha256="s", embedding_model="m",
        embedding_dimensions=8,
    )
    _prepare(monkeypatch, migrate=True)
    monkeypatch.setattr(svc, "_target_output_sha", lambda *_a: (D, state))
    worker = _Worker(job)
    result = asyncio.run(svc.migrate_episode(
        _source(), worker=worker, target_graph=_Target(link), source_sidecar="s.db", run=run,
        seed=seed or (lambda *_a: None),
    ))
    return result, run, worker


def _spend_cap(_ctx: ReplayContext) -> None:
    raise ReplayBudgetExhausted(1.0, 0.1)


# --------------------------------------------------------------------------- migrate_episode


def test_a_spend_cap_after_the_publish_is_unavailable_not_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def job(ctx: ReplayContext) -> None:
        ctx.charged("chat", 0.01)
        _spend_cap(ctx)

    result, _run, worker = _migrate(tmp_path, monkeypatch, job, link="ENRICHING")
    assert result.outcome == svc.UNAVAILABLE
    assert result.reason.startswith("finalize_interrupted: spend_cap")
    assert worker.released == ["migrate_spend_cap"]
    assert result.paid_usd == pytest.approx(0.01)


def test_a_spend_cap_before_the_publish_stays_stopped_and_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _run, worker = _migrate(tmp_path, monkeypatch, _spend_cap, link=None)
    assert result.outcome == svc.STOPPED and result.reason.startswith("spend_cap")
    assert worker.released == ["migrate_spend_cap"]


def test_a_requeued_episode_that_is_linked_but_pending_is_unavailable_and_keeps_its_paid_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, run, _w = _migrate(tmp_path, monkeypatch, lambda ctx: None, link="PENDING", state="PENDING")
    assert result.outcome == svc.UNAVAILABLE
    assert result.reason == "finalize_interrupted: not_ready: PENDING"
    # Current behavior: the interrupted episode's paid rows are not dropped (drop_episode only
    # runs on READY), so they stay in the run store until the run completes.
    assert run.store.answers("r", "n", "q") != []


def test_a_linked_ready_episode_is_not_reported_as_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _run, _w = _migrate(tmp_path, monkeypatch, lambda ctx: None, link="READY", state="READY")
    assert result.outcome != svc.UNAVAILABLE


def test_a_stop_before_publish_with_an_unlinked_not_ready_node_stays_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _run, _w = _migrate(tmp_path, monkeypatch, lambda ctx: None, link=None, state="FAILED")
    assert result.outcome == svc.STOPPED and result.reason == "not_ready: FAILED"


def _interrupted_seed(_target: Any, _source: Any) -> None:
    raise svc.ReplayInterrupted("ENRICHING")


def test_migrate_reports_a_seed_interruption_without_running_the_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _run, worker = _migrate(
        tmp_path, monkeypatch, lambda ctx: None, link="ENRICHING", seed=_interrupted_seed
    )
    assert (result.outcome, result.reason) == (svc.UNAVAILABLE, "finalize_interrupted: ENRICHING")
    assert worker.processed == [] and worker.released == []


def test_replay_reports_a_seed_interruption_without_running_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepare(monkeypatch, migrate=False)
    worker = _Worker()
    result = asyncio.run(svc.replay_episode(
        _source(), worker=worker, target_graph=_Target("ENRICHING"), source_sidecar="s.db",
        seed=_interrupted_seed,
    ))
    assert (result.outcome, result.reason) == (svc.UNAVAILABLE, "finalize_interrupted: ENRICHING")
    assert worker.processed == [] and worker.released == []


@pytest.mark.parametrize("migrate", [False, True])
def test_the_seed_runs_off_the_event_loop(
    migrate: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The seed writes an episode, so it waits on the sync namespace fence lock."""
    threads: list[int] = []

    def seed(_target: Any, _source: Any) -> None:
        threads.append(threading.get_ident())
        raise svc.ReplayInterrupted("ENRICHING")

    if migrate:
        _migrate(tmp_path, monkeypatch, lambda ctx: None, link="ENRICHING", seed=seed)
    else:
        _prepare(monkeypatch, migrate=False)
        asyncio.run(svc.replay_episode(
            _source(), worker=_Worker(), target_graph=_Target("ENRICHING"),
            source_sidecar="s.db", seed=seed,
        ))
    assert threads and threads != [threading.get_ident()]


def test_the_interruption_reason_names_the_state() -> None:
    assert svc.ReplayInterrupted("FAILED").reason == "finalize_interrupted: FAILED"


# --------------------------------------------------------------------------- seed_target


@pytest.mark.parametrize("state", ["ENRICHING", "FAILED", "PENDING", "READY"])
def test_seed_target_refuses_a_linked_queue_node_and_writes_nothing(state: str) -> None:
    target = _Target(state)
    with pytest.raises(svc.ReplayInterrupted) as info:
        svc.seed_target(target, _source())
    assert info.value.reason == f"finalize_interrupted: {state}"
    assert target.backend.calls == ["replay_queue_link_state"]


def test_seed_target_redoes_an_unlinked_queue_node() -> None:
    target = _Target(None)
    svc.seed_target(target, _source())
    assert target.backend.calls == [
        "replay_queue_link_state", "reset_incomplete_replay_episode",
        "create_pending_episode", "restore_replay_episode_metadata",
    ]


# --------------------------------------------------------------------------- apply_replay


def test_an_interrupted_episode_stops_only_its_namespace() -> None:
    entries = [
        svc.PlanEntry("a", "a1", "ta1", 1, None),
        svc.PlanEntry("a", "a2", "ta2", 2, None),
        svc.PlanEntry("a", "a3", "ta3", 3, None),
        svc.PlanEntry("b", "b1", "tb1", 1, None),
    ]
    results = {
        "a1": svc.ReplayResult(svc.REUSED),
        "a2": svc.ReplayResult(svc.UNAVAILABLE, "finalize_interrupted: ENRICHING"),
        "a3": svc.ReplayResult(svc.REUSED),
        "b1": svc.ReplayResult(svc.PARTIAL),
    }
    recorded: list[tuple[str, str, str | None]] = []
    ran: list[str] = []

    async def run_episode(entry: svc.PlanEntry) -> svc.ReplayResult:
        ran.append(entry.queue_uuid)
        return results[entry.queue_uuid]

    out = asyncio.run(svc.apply_replay(
        entries, run_episode=run_episode, target_has_twin=lambda _t: False,
        record=lambda e, o, r: recorded.append((e.queue_uuid, o, r)), heartbeat=lambda: None,
        semantic_digest_matches=lambda _ns: True, migrate=True,
    ))
    assert out["state"] == "INCOMPLETE"
    assert ran == ["a1", "a2", "b1"]
    assert ("a2", svc.UNAVAILABLE, "finalize_interrupted: ENRICHING") in recorded
    assert ("a3", svc.NOT_REACHED, None) in recorded
    assert [r[:2] for r in recorded if r[0] == "b1"] == [("b1", svc.PARTIAL)]


# --------------------------------------------------------------------------- base backend


def test_the_base_backend_does_not_implement_replay_queue_link_state() -> None:
    with pytest.raises(GraphOperationNotImplemented):
        GraphBackend.replay_queue_link_state(SimpleNamespace(name="stub"), "q")  # type: ignore[arg-type]
