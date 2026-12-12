"""#469 version migration Phase 4: snapshot output, the run journal, outcomes and the CLI."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from menhir.domain.graphiti_observation import (
    GraphitiObservation,
    ObservationChatAttempt,
)
from menhir.domain.graphiti_replay_receipt import CONTEXT_TWIN_FIELDS
from menhir.infrastructure import graphiti_observation_store as observation_store
from menhir.infrastructure.graphiti_candidate_capture import CandidateCapture, bound_candidate_capture
from menhir.infrastructure.graphiti_migrate_paid_store import PaidAnswerStore
from menhir.infrastructure.graphiti_prompt_fingerprints import prompt_fingerprint
from menhir.infrastructure.graphiti_replay_serving import (
    MODE_MIGRATE,
    MigrationBudget,
    ReplayBudgetExhausted,
    ReplayContext,
    ReplayDiverged,
    ReplayMiss,
    active_replay_context,
    bound_replay_context,
)
from menhir.infrastructure.graphiti_request_log import GraphitiRequestLog
from menhir.infrastructure.publish_fence import ClaimFence, GateFence
from menhir.services import enrichment_steps
from menhir.services import graphiti_replay as svc

D = "d" * 64


# --------------------------------------------------------------------------- run store journal


def test_spend_is_journaled_per_charge_and_survives_dropping_the_paid_answers(tmp_path: Path) -> None:
    store = PaidAnswerStore(tmp_path / "run.db")
    store.sink("r", "n", "e")("d", 0, {"x": 1}, 0.01)
    charge = store.spend_sink("r", "n", "e")
    charge("chat", 0.01)
    charge("embedding", 0.002)
    store.spend_sink("other", "n", "e")("chat", 5.0)
    store.drop_episode("r", "n", "e")
    assert store.answers("r", "n", "e") == []
    assert store.spent_usd("r") == pytest.approx(0.012)
    store.close()


def test_the_first_reason_a_namespace_left_source_identical_is_kept(tmp_path: Path) -> None:
    store = PaidAnswerStore(tmp_path / "run.db")
    store.note_left_source_identical("r", "n", "chat:a")
    store.note_left_source_identical("r", "n", "chat:b")
    assert store.left_source_identical("r") == {"n": "chat:a"}
    assert store.left_source_identical("other") == {}
    store.close()


def test_every_charge_reaches_the_spend_sink_and_a_sink_failure_stops_the_job() -> None:
    seen: list[tuple[str, float]] = []
    ctx = ReplayContext(mode=MODE_MIGRATE, spend_sink=lambda k, u: seen.append((k, u)))
    ctx.charged("chat", 0.5)
    assert seen == [("chat", 0.5)] and ctx.paid_usd == 0.5

    def broken(_k: str, _u: float) -> None:
        raise OSError("disk")

    ctx = ReplayContext(mode=MODE_MIGRATE, spend_sink=broken)
    with pytest.raises(ReplayMiss):
        ctx.charged("embedding", 0.1)
    assert ctx.paid_failure == "spend_sink:OSError"


def test_a_resumed_run_seeds_its_cap_and_namespace_state_from_the_store(tmp_path: Path) -> None:
    store = PaidAnswerStore(tmp_path / "run.db")
    store.spend_sink("r", "n1", "e")("chat", 0.2)
    store.note_left_source_identical("r", "n1", "chat:x")
    run = svc.MigrationRun.open(
        "r", store, max_spend_usd=1.0, settings_sha256="s", embedding_model="m",
        embedding_dimensions=8,
    )
    assert run.budget.spent_usd == pytest.approx(0.2) and run.budget.cap_usd == 1.0
    assert run.setup("n1").source_identical is False
    assert run.setup("n2").source_identical is True
    store.close()


def test_the_run_journals_a_namespace_leaving_source_identical_once(tmp_path: Path) -> None:
    store = PaidAnswerStore(tmp_path / "run.db")
    run = svc.MigrationRun.open(
        "r", store, max_spend_usd=1.0, settings_sha256="s", embedding_model="m",
        embedding_dimensions=8,
    )
    ctx = ReplayContext(mode=MODE_MIGRATE)
    run.note("n", ctx)
    assert run.left == {}
    ctx.leave_source_identical("chat:a")
    run.note("n", ctx)
    run.note("n", ctx)
    assert store.left_source_identical("r") == {"n": "chat:a"}
    store.close()


# --------------------------------------------------------------------------- READY writes a full receipt


def test_a_migration_may_stage_its_observation_and_a_replay_may_not(tmp_path: Path) -> None:
    observation = GraphitiObservation(namespace="ns", source_episode_uuid="q", capture_id="c")
    with bound_replay_context(ReplayContext()), pytest.raises(ReplayMiss):
        observation_store.stage(observation, [], [], 0, db_path=tmp_path / "t.db")
    with bound_replay_context(ReplayContext(mode=MODE_MIGRATE)):
        digest = observation_store.stage(observation, [], [], 0, db_path=tmp_path / "t.db")
    assert digest == observation.digest()


def test_migrated_from_is_a_twin_receipt_field() -> None:
    assert "migrated_from" in CONTEXT_TWIN_FIELDS


def _ctx(adapter: Any) -> Any:
    return SimpleNamespace(
        episode_uuid="q1", worker_id="w", claimed={"processing_started_at": "t0", "name": "n", "content": "c"},
        claim_fence=ClaimFence(
            q_uuid="q1", worker_id="w", claim_started_at="t0", namespace_key="ns", reserved_twin_uuid="t1"
        ),
        gate_fence=GateFence(epoch=3), graph_adapter=adapter, graphiti_replay_capture=True,
    )


async def _ready(adapter: Any, replay: ReplayContext, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    staged: list[Any] = []
    monkeypatch.setattr("menhir.services.enrichment_steps_finalize.capture_unavailable_reason", lambda _l, _c: None)
    monkeypatch.setattr(
        "menhir.services.enrichment_steps_finalize.build_observation",
        lambda *_a, **_k: (GraphitiObservation(namespace="ns", source_episode_uuid="q1", capture_id="c"), [], []),
    )

    def stage(*a: Any, **k: Any) -> str:
        staged.append(active_replay_context())
        return D

    monkeypatch.setattr(enrichment_steps.observation_store, "stage", stage)
    monkeypatch.setattr(enrichment_steps.observation_store, "add_subjects", lambda *a, **k: 0)
    log = GraphitiRequestLog()
    monkeypatch.setattr("menhir.services.enrichment_steps_finalize.active_request_log", lambda: log)
    with bound_replay_context(replay):
        async with bound_candidate_capture(CandidateCapture()):
            await enrichment_steps._mark_ready(
                _ctx(adapter), resolved_episode_uuid="t1", nodes_touched=1, edges_touched=1,
                node_uuids=["n1"], edge_uuids=["e1"],
            )
    return staged


@pytest.mark.asyncio
async def test_a_migration_stages_its_own_observation_and_writes_a_full_receipt_with_lineage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = MagicMock()
    adapter.mark_episode_ready_with_receipt.return_value = "ready"
    replay = ReplayContext(mode=MODE_MIGRATE, source_identical=False)
    replay.reference = {"store_id": "src-store", "observation_sha256": "s" * 64, "replayed_from": "t1"}
    staged = await _ready(adapter, replay, monkeypatch)
    assert staged == [replay]
    fields = adapter.mark_episode_ready_with_receipt.call_args.kwargs["receipt_fields"]
    assert fields["observation_sha256"] == D and fields["unavailable_reason"] is None
    assert fields["migrated_from"] == f"src-store:{'s' * 64}"
    assert "replayed_from" not in fields and "observation_store_id" not in fields


@pytest.mark.asyncio
async def test_a_replay_still_writes_a_reference_receipt_without_staging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = MagicMock()
    adapter.mark_episode_ready_with_receipt.return_value = "ready"
    replay = ReplayContext(receipt=MagicMock())
    replay.check_universe = lambda *a, **k: None  # type: ignore[method-assign]
    replay.reference = {"store_id": "src-store", "observation_sha256": "s" * 64, "replayed_from": "t1"}
    assert await _ready(adapter, replay, monkeypatch) == []
    fields = adapter.mark_episode_ready_with_receipt.call_args.kwargs["receipt_fields"]
    assert fields["replayed_from"] == "t1" and "migrated_from" not in fields


@pytest.mark.asyncio
async def test_an_incomplete_capture_stops_a_migration_instead_of_an_unavailable_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = MagicMock()
    replay = ReplayContext(mode=MODE_MIGRATE)
    monkeypatch.setattr("menhir.services.enrichment_steps_finalize.capture_unavailable_reason", lambda _l, _c: "request_log_incomplete")
    monkeypatch.setattr("menhir.services.enrichment_steps_finalize.active_request_log", lambda: GraphitiRequestLog())
    with bound_replay_context(replay), pytest.raises(ReplayDiverged):
        async with bound_candidate_capture(CandidateCapture()):
            await enrichment_steps._mark_ready(
                _ctx(adapter), resolved_episode_uuid="t1", nodes_touched=1, edges_touched=1,
                node_uuids=["n1"], edge_uuids=[],
            )
    adapter.mark_episode_ready_with_receipt.assert_not_called()


@pytest.mark.asyncio
async def test_an_incomplete_observation_stops_a_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = MagicMock()
    replay = ReplayContext(mode=MODE_MIGRATE, source_identical=False)
    monkeypatch.setattr("menhir.services.enrichment_steps_finalize.capture_unavailable_reason", lambda _l, _c: None)

    def incomplete(*_a: Any, **_k: Any) -> Any:
        raise observation_store.ObservationIncomplete("x")

    monkeypatch.setattr("menhir.services.enrichment_steps_finalize.build_observation", incomplete)
    monkeypatch.setattr("menhir.services.enrichment_steps_finalize.active_request_log", lambda: GraphitiRequestLog())
    with bound_replay_context(replay), pytest.raises(ReplayDiverged):
        async with bound_candidate_capture(CandidateCapture()):
            await enrichment_steps._mark_ready(
                _ctx(adapter), resolved_episode_uuid="t1", nodes_touched=1, edges_touched=1,
                node_uuids=["n1"], edge_uuids=[],
            )


# --------------------------------------------------------------------------- migrate_episode outcomes


class _Worker:
    def __init__(self, job: Any) -> None:
        self.job = job
        self.released: list[str] = []

    async def _process_pending_episode(self, _queue_uuid: str) -> None:
        self.job(active_replay_context())

    async def _release_replay_failure(self, _queue_uuid: str, reason: str) -> None:
        self.released.append(reason)


def _source() -> svc.SourceEpisode:
    return svc.SourceEpisode(namespace="n", queue_uuid="q", twin_uuid="t", queue={}, twin_row={})


def _migrate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, job: Any, *, state: str = "READY",
    cap: float = 1.0, published: bool = False,
) -> tuple[svc.ReplayResult, svc.MigrationRun, _Worker]:
    store = PaidAnswerStore(tmp_path / "run.db")
    store.sink("r", "n", "q")("x", 0, {"kept": True}, 0.0)
    run = svc.MigrationRun.open(
        "r", store, max_spend_usd=cap, settings_sha256="s", embedding_model="m",
        embedding_dimensions=8,
    )

    def prepare(source: Any, _sidecar: Any, *, mode: str, migration: svc.MigrationSetup) -> Any:
        ctx = ReplayContext(mode=mode, budget=migration.budget,
                            source_identical=migration.source_identical,
                            on_leave=migration.on_leave)
        ctx.attempts[("held", 0)] = ("ok", {"x": 1})
        return SimpleNamespace(context=ctx)

    monkeypatch.setattr(svc, "prepare", prepare)
    monkeypatch.setattr(svc, "_target_output_sha", lambda *_a: (D, state))
    monkeypatch.setattr(svc, "_published_without_ready", lambda *_a: published)
    worker = _Worker(job)
    result = asyncio.run(svc.migrate_episode(
        _source(), worker=worker, target_graph=None, source_sidecar="s.db", run=run,
        seed=lambda *_a: None,
    ))
    return result, run, worker


def _serve(ctx: ReplayContext, paid: int = 0) -> None:
    ctx.ordinals["held"] = 1
    for _ in range(paid):
        ctx.paid_chat_calls += 1
        ctx.ordinals["new"] = ctx.ordinals.get("new", 0) + 1
        ctx.charged("chat", 0.01)
        ctx.leave_source_identical("chat:new")


def test_an_episode_that_pays_nothing_is_reused_and_its_paid_rows_are_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, run, _w = _migrate(tmp_path, monkeypatch, lambda ctx: _serve(ctx))
    assert (result.outcome, result.paid_usd, result.source_identical) == (svc.REUSED, 0.0, True)
    assert run.store.answers("r", "n", "q") == []


def test_an_episode_that_serves_and_pays_is_partial_and_journals_its_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, run, _w = _migrate(tmp_path, monkeypatch, lambda ctx: _serve(ctx, paid=1))
    assert result.outcome == svc.PARTIAL and result.reason == "chat:new"
    assert result.paid_usd == pytest.approx(0.01) and result.source_identical is False
    assert run.left == {"n": "chat:new"}


def test_an_episode_that_only_pays_is_paid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def job(ctx: ReplayContext) -> None:
        ctx.paid_chat_calls = 1
        ctx.ordinals["new"] = 1

    result, _run, _w = _migrate(tmp_path, monkeypatch, job)
    assert result.outcome == svc.PAID


def test_the_spend_cap_stops_the_episode_and_releases_the_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def job(_ctx: ReplayContext) -> None:
        raise ReplayBudgetExhausted(1.0, 0.1)

    result, _run, worker = _migrate(tmp_path, monkeypatch, job)
    assert result.outcome == svc.STOPPED and result.reason.startswith("spend_cap")
    assert worker.released == ["migrate_spend_cap"]


def test_a_paid_call_that_failed_after_retries_stops_the_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def job(ctx: ReplayContext) -> None:
        ctx.paid_failure = "APIError:abc#0"

    result, run, _w = _migrate(tmp_path, monkeypatch, job, state="FAILED")
    assert result.outcome == svc.STOPPED and "APIError" in result.reason
    assert run.store.answers("r", "n", "q") != []  # paid answers stay for the resume


def test_a_divergence_and_a_miss_stop_the_episode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def diverge(ctx: ReplayContext) -> None:
        raise ctx.note_divergence("finalize_candidates", "x")

    result, _run, _w = _migrate(tmp_path, monkeypatch, diverge)
    assert result.outcome == svc.DIFFERS

    def miss(ctx: ReplayContext) -> None:
        raise ctx.miss("unpriced:m")

    result, _run, _w = _migrate(tmp_path / "b", monkeypatch, miss)
    assert result.outcome == svc.MISS and result.reason == "unpriced:m"


def test_an_episode_that_did_not_reach_ready_is_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result, _run, _w = _migrate(tmp_path, monkeypatch, lambda ctx: _serve(ctx), state="FAILED")
    assert result.outcome == svc.STOPPED and result.reason == "not_ready: FAILED"


# --------------------------------------------------------------------------- apply


def _apply(results: dict[str, svc.ReplayResult], same: bool = False) -> tuple[dict[str, Any], list[Any]]:
    entries = [svc.PlanEntry("n", q, f"t{q}", i, None) for i, q in enumerate(results)]
    recorded: list[Any] = []

    async def run_episode(entry: svc.PlanEntry) -> svc.ReplayResult:
        return results[entry.queue_uuid]

    out = asyncio.run(svc.apply_replay(
        entries, run_episode=run_episode, target_has_twin=lambda _t: False,
        record=lambda e, o, r: recorded.append((e.queue_uuid, o)), heartbeat=lambda: None,
        semantic_digest_matches=lambda _ns: same, migrate=True,
    ))
    return out, recorded


def test_a_migration_is_applied_when_every_episode_migrated_whatever_the_semantic_digest() -> None:
    out, _ = _apply({"a": svc.ReplayResult(svc.REUSED), "b": svc.ReplayResult(svc.PARTIAL)})
    assert out["state"] == "APPLIED" and out["semantic_digest_equal"] is False


def test_a_stopped_episode_stops_its_namespace() -> None:
    out, recorded = _apply({
        "a": svc.ReplayResult(svc.STOPPED, "spend_cap"), "b": svc.ReplayResult(svc.REUSED),
    })
    assert out["state"] == "INCOMPLETE"
    assert recorded == [("a", svc.STOPPED), ("b", svc.NOT_REACHED)]


# --------------------------------------------------------------------------- dry-run estimate


def _attempt(name: str, prompt_tokens: int) -> ObservationChatAttempt:
    return ObservationChatAttempt(
        request_sha256=D, ordinal=0, outcome="ok", prompt_name=name,
        response={"model": "gpt-6-luna", "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 0}},
    )


def test_the_estimate_prices_changed_prompts_and_the_cascade_after_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    same, changed = "extract_nodes.extract_message", "dedupe_nodes.nodes"
    observations = {
        "t1": GraphitiObservation(
            namespace="n", source_episode_uuid="q1", capture_id="c",
            chat_attempts=[_attempt(same, 1_000_000), _attempt(changed, 2_000_000)],
            prompt_fingerprints={same: prompt_fingerprint(same), changed: "stale"},
        ),
        "t2": GraphitiObservation(
            namespace="n", source_episode_uuid="q2", capture_id="c",
            chat_attempts=[_attempt(same, 1_000_000)],
            prompt_fingerprints={same: prompt_fingerprint(same)},
        ),
    }
    monkeypatch.setattr(
        observation_store, "read_readonly",
        lambda _ns, twin, _sha, **_k: (observations[twin].canonical_bytes(), {}),
    )
    sources = [
        svc.SourceEpisode(namespace="n", queue_uuid=f"q{i}", twin_uuid=f"t{i}", queue={},
                          twin_row={"ingest_graphiti_observation_sha256": D})
        for i in (1, 2)
    ]
    estimate = svc.estimate_migration(sources, "s.db")
    assert estimate["changed_prompts"] == [changed] and estimate["changed_attempts"] == 1
    assert estimate["direct_usd"] == pytest.approx(0.20)
    assert estimate["cascade_ceiling_usd"] == pytest.approx(0.30)  # the change and every later attempt


# --------------------------------------------------------------------------- CLI


def test_the_migrate_cli_is_registered_and_requires_a_cap() -> None:
    import typer

    from menhir.cli import app

    command = typer.main.get_command(app).commands["ingest-migrate"]
    required = {opt for p in command.params if p.required for opt in p.opts}
    assert {"--max-spend", "--run-db", "--sidecar"} <= required


def test_the_run_store_may_not_be_the_source_sidecar(tmp_path: Path) -> None:
    import typer

    from menhir.cli.ingest_replay import refuse_sidecar_writes

    sidecar = tmp_path / "source.db"
    with pytest.raises(typer.BadParameter, match="--run-db"):
        refuse_sidecar_writes(sidecar, tmp_path / "journal.db", sidecar)


def test_semantic_rows_ignore_receipt_provenance() -> None:
    from menhir.cli.ingest_replay import semantic_rows

    class _Graph:
        def __init__(self, build: str) -> None:
            self.build = build

        def execute(self, query: str, params: Any = None) -> list[dict[str, Any]]:
            if "labels(n)" in query:
                return [{"labels": ["Episodic"], "node": {
                    "uuid": "t", "group_id": "n", "content": "c",
                    "ingest_graphiti_graphiti_build": self.build,
                    "ingest_graphiti_migrated_from": self.build,
                }}]
            return []

    assert semantic_rows(_Graph("1"), "n", migrate=True) == semantic_rows(_Graph("2"), "n", migrate=True)
    # A replay must reproduce its receipt: a provenance difference still fails verification.
    assert semantic_rows(_Graph("1"), "n") != semantic_rows(_Graph("2"), "n")


def test_budget_cap_is_unaffected_by_spend_from_other_runs(tmp_path: Path) -> None:
    store = PaidAnswerStore(tmp_path / "run.db")
    store.spend_sink("other", "n", "e")("chat", 9.0)
    run = svc.MigrationRun.open(
        "r", store, max_spend_usd=1.0, settings_sha256="s", embedding_model="m",
        embedding_dimensions=8,
    )
    assert isinstance(run.budget, MigrationBudget) and run.budget.spent_usd == 0
    store.close()


# --------------------------------------------------------------------------- review fixes


def test_a_paid_failure_that_a_retry_recovered_does_not_stop_a_ready_episode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def job(ctx: ReplayContext) -> None:
        _serve(ctx, paid=1)
        ctx.paid_failure = "APIError:abc#0"  # an earlier attempt failed; the retry paid and kept

    result, _run, _w = _migrate(tmp_path, monkeypatch, job)
    assert result.outcome == svc.PARTIAL


def test_a_resumed_episode_serving_only_its_own_paid_answers_is_paid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def job(ctx: ReplayContext) -> None:
        ctx.ordinals["kept"] = 1
        ctx.paid_served = 1

    result, _run, _w = _migrate(tmp_path, monkeypatch, job)
    assert result.outcome == svc.PAID


def test_loaded_paid_answers_that_were_not_served_do_not_make_an_episode_paid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def job(ctx: ReplayContext) -> None:
        ctx.paid_keys.add(("unused", 0))
        _serve(ctx)

    result, _run, _w = _migrate(tmp_path, monkeypatch, job)
    assert result.outcome == svc.REUSED


def test_leaving_source_identical_is_journaled_at_once_not_at_episode_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, str] = {}

    def job(ctx: ReplayContext) -> None:
        ctx.leave_source_identical("chat:x")
        seen.update(ctx_store.left_source_identical("r"))  # before the episode returns
        raise RuntimeError("crash")

    ctx_store = PaidAnswerStore(tmp_path / "run.db")
    with pytest.raises(RuntimeError):
        _migrate(tmp_path, monkeypatch, job)
    assert seen == {"n": "chat:x"}
    ctx_store.close()


def test_a_charge_is_journaled_even_when_the_paid_answer_cannot_be_kept() -> None:
    from menhir.infrastructure.graphiti_replay_serving import PaidChat, settle_paid_chat

    spent: list[tuple[str, float]] = []

    def broken(*_a: Any) -> None:
        raise OSError("disk")

    ctx = ReplayContext(
        mode=MODE_MIGRATE, budget=MigrationBudget(1.0), paid_sink=broken,
        spend_sink=lambda k, u: spent.append((k, u)),
    )
    ctx.budget.reserve(0.5)
    response = SimpleNamespace(
        model="gpt-6-luna", usage={"prompt_tokens": 1_000_000, "completion_tokens": 0},
        model_dump=lambda **_k: {"model": "gpt-6-luna"},
    )
    with pytest.raises(ReplayMiss):
        settle_paid_chat(PaidChat(ctx, D, 0, "gpt-6-luna", 0.5), response)
    assert spent == [("chat", pytest.approx(0.10))]
    assert ctx.paid_failure == "paid_sink:OSError"


@pytest.mark.parametrize("cap", ["nan", "inf"])
def test_a_non_finite_cap_is_refused(tmp_path: Path, cap: str) -> None:
    import typer

    from menhir.cli.ingest_replay import ingest_migrate

    with pytest.raises(typer.BadParameter, match="finite"):
        ingest_migrate(
            tmp_path / "m.json", "bolt://a:1", "bolt://b:2", namespace=["n"],
            max_spend=float(cap), sidecar=tmp_path / "s.db", run_db=tmp_path / "r.db",
        )


def test_the_estimate_counts_attempts_without_usage_as_unpriced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = "dedupe_nodes.nodes"
    attempt = ObservationChatAttempt(
        request_sha256=D, ordinal=0, outcome="ok", prompt_name=name,
        response={"model": "gpt-6-luna"},
    )
    observation = GraphitiObservation(
        namespace="n", source_episode_uuid="q1", capture_id="c", chat_attempts=[attempt],
        prompt_fingerprints={name: "stale"},
    )
    monkeypatch.setattr(
        observation_store, "read_readonly",
        lambda *_a, **_k: (observation.canonical_bytes(), {}),
    )
    source = svc.SourceEpisode(namespace="n", queue_uuid="q1", twin_uuid="t1", queue={},
                               twin_row={"ingest_graphiti_observation_sha256": D})
    assert svc.estimate_migration([source], "s.db")["unpriced_attempts"] == 1
