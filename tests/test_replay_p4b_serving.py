"""Offline tests for replay serving, tripwires and classification (#469 Phase 4b)."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.graphiti_replay_receipt import ReplayBlocked
from menhir.infrastructure import graphiti_observation_store as store
from menhir.infrastructure.graphiti_client import BreakerGuardedEmbedder
from menhir.infrastructure.graphiti_replay_serving import (
    ReplayContext,
    ReplayDiverged,
    ReplayMiss,
    active_replay_context,
    bound_replay_context,
)
from menhir.infrastructure.graphiti_request_log import (
    GraphitiRequestLog,
    capture_graphiti_requests,
    sent_request_digest,
    text_sha256,
)
from menhir.infrastructure.openai_calls import (
    acreate_chat_completion,
    acreate_embedding,
    create_chat_completion,
)
from menhir.services.graphiti_replay import DIFFERS, UNAVAILABLE, classify_blocked

BASE = "http://fake/v1"
REQ = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}


def _completion(text: str) -> dict[str, Any]:
    return {
        "id": "c1", "object": "chat.completion", "created": 1, "model": "m",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": text}}],
    }


def _ctx(attempts: dict[tuple[str, int], tuple[str, Any]], mode: str = "verify") -> ReplayContext:
    ctx = ReplayContext(mode=mode)
    ctx.attempts.update(attempts)
    return ctx


class _Net:
    calls = 0

    async def create(self, **kwargs: Any) -> Any:
        _Net.calls += 1
        raise AssertionError("network reached")


def test_chat_is_served_by_digest_and_ordinal_including_an_invalid_attempt() -> None:
    digest = sent_request_digest(REQ, BASE)
    ctx = _ctx({(digest, 0): ("invalid_response", _completion("bad")),
                (digest, 1): ("ok", _completion("good"))})
    log = GraphitiRequestLog(retain_bodies=True)
    seen: list[str] = []

    async def go() -> None:
        with bound_replay_context(ctx), capture_graphiti_requests(log):
            for _ in range(2):
                got = await acreate_chat_completion(
                    _Net().create, REQ, base_url=BASE, label="t", shape=False
                )
                seen.append(got.choices[0].message.content)

    _Net.calls = 0
    asyncio.run(go())
    assert seen == ["bad", "good"] and _Net.calls == 0 and ctx.misses == 0


def test_chat_miss_raises_and_is_sticky() -> None:
    ctx = _ctx({})
    with bound_replay_context(ctx):
        with pytest.raises(ReplayMiss):
            create_chat_completion(lambda **k: None, REQ, base_url=BASE, label="t", shape=False)
    assert ctx.misses == 1


def test_embeddings_are_served_by_input_sha_and_caches_are_bypassed() -> None:
    blob = struct.pack("<3f", 1.0, 2.0, 3.0)
    ctx = ReplayContext()
    ctx.vectors[text_sha256("hello")] = ("em", 3, blob)

    class _Cache:
        def get_all(self, *a: Any, **k: Any) -> Any:
            raise AssertionError("cache read under replay")

    class _Inner:
        config = SimpleNamespace(embedding_model="em", embedding_dim=3, base_url=BASE)

        async def create(self, x: Any) -> Any:
            raise AssertionError("inner reached")

    emb = BreakerGuardedEmbedder(_Inner(), cache=_Cache())

    async def go() -> list[float]:
        with bound_replay_context(ctx):
            return await emb.create("hello")

    assert asyncio.run(go()) == [1.0, 2.0, 3.0]
    assert text_sha256("hello") in ctx.served_vectors

    async def miss() -> None:
        with bound_replay_context(ctx):
            await emb.create("unknown")

    with pytest.raises(ReplayMiss):
        asyncio.run(miss())
    assert ctx.misses == 1


def test_embedding_tripwire_counts_a_network_call() -> None:
    ctx = ReplayContext()

    async def go() -> None:
        with bound_replay_context(ctx):
            await acreate_embedding(_Net().create, {"input": "x"}, label="e")

    with pytest.raises(ReplayMiss):
        asyncio.run(go())
    assert ctx.network_calls == 1 and ctx.misses == 1


def test_stage_raises_replay_miss_under_a_context() -> None:
    ctx = ReplayContext()
    with bound_replay_context(ctx):
        with pytest.raises(ReplayMiss):
            store.stage(None, [], [], 0)  # type: ignore[arg-type]
    assert ctx.misses == 1


def test_a_swallowed_miss_still_fails_through_the_sticky_counter() -> None:
    ctx = _ctx({})

    def best_effort() -> str:
        try:
            create_chat_completion(lambda **k: None, REQ, base_url=BASE, label="t", shape=False)
        except BaseException:  # noqa: BLE001 - a handler that swallows everything
            return "swallowed"
        return "ok"

    with bound_replay_context(ctx):
        assert best_effort() == "swallowed"
    assert ctx.misses == 1


def test_hooks_are_inert_with_no_context_bound() -> None:
    assert active_replay_context() is None
    calls: list[dict[str, Any]] = []

    def create(**kwargs: Any) -> str:
        calls.append(kwargs)
        return "live"

    assert create_chat_completion(create, REQ, base_url=BASE, label="t", shape=False) == "live"
    assert calls == [REQ]

    class _Inner:
        config = SimpleNamespace(embedding_model="em", embedding_dim=2, base_url=BASE)

        async def create(self, x: Any) -> list[float]:
            return [0.5, 0.5]

    assert asyncio.run(BreakerGuardedEmbedder(_Inner()).create("t")) == [0.5, 0.5]

    async def emb() -> str:
        async def create(**k: Any) -> str:
            return "net"

        return await acreate_embedding(create, {"input": "x"}, label="e")

    assert asyncio.run(emb()) == "net"


def test_pay_mode_does_not_trip_or_raise_on_a_miss() -> None:
    ctx = _ctx({}, mode="pay")
    with bound_replay_context(ctx):
        got = create_chat_completion(lambda **k: "paid", REQ, base_url=BASE, label="t", shape=False)
    assert got == "paid" and ctx.misses == 0


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("source identity, revision, or causal position changed", (DIFFERS, "source")),
        ("Graphiti, model, or prompt contract changed", (DIFFERS, "contract")),
        ("effective inputs changed", (DIFFERS, "inputs")),
        ("causal prefix changed", (DIFFERS, "causal_prefix")),
        ("observation artifact is unavailable", (UNAVAILABLE, "observation artifact is unavailable")),
        ("receipt outcome is unavailable", (UNAVAILABLE, "receipt outcome is unavailable")),
        ("evidence access is erased", (UNAVAILABLE, "evidence access is erased")),
    ],
)
def test_blocked_messages_are_classified(message: str, expected: tuple[str, str]) -> None:
    assert classify_blocked(message) == expected


def test_verification_points_raise_diverged_and_record_it() -> None:
    from menhir.domain.graphiti_replay_receipt import (
        BlockedOutcome,
        GraphitiReplayContract,
        GraphitiReplayReceipt,
        ReplaySource,
    )

    d = "a" * 64
    receipt = GraphitiReplayReceipt(
        receipt_schema_version=1,
        source=ReplaySource(namespace="n", episode_id="e", source_revision_sha256=d,
                            causal_scope="n", causal_position=1),
        menhir_build="1",
        contract=GraphitiReplayContract(
            stage_contract_version="2", graphiti_build="g", model_identities=("m",),
            model_contract_sha256=d, prompt_bundle_sha256=d),
        result=BlockedOutcome(outcome="unavailable", reason="x"),
    )
    ctx = ReplayContext(receipt=receipt)
    with pytest.raises(ReplayDiverged) as info:
        ctx.check_universe("add_episode", d, "graphiti-job", d)
    assert info.value.outcome == "candidates" and ctx.diverged is info.value
    with pytest.raises(ReplayDiverged) as info2:
        ReplayContext(receipt=receipt).check_universe("finalize", d, "graphiti-job", None)
    assert info2.value.outcome == "finalize_candidates"
    assert isinstance(ReplayBlocked("x"), ValueError)


# --------------------------------------------------------------------------- plan and apply


def _entries(*rows: tuple[str, str, int]) -> list[Any]:
    from menhir.services.graphiti_replay import PlanEntry

    return [PlanEntry(ns, f"q{seq}", f"t{seq}", seq, "d" * 64) for ns, _x, seq in rows]


def test_gap_check_allows_the_pre_capture_range_and_explained_gaps_only() -> None:
    from menhir.services.graphiti_replay import check_gaps

    assert check_gaps([5, 6, 7], set()) == []  # below the first captured seq is not a gap
    assert check_gaps([1, 2, 4], set()) == [3]
    assert check_gaps([1, 2, 4], {3}) == []


def test_approval_sha_is_stable_and_covers_every_input() -> None:
    from menhir.services.graphiti_replay import approval_sha

    base = {"store_id": "s", "scope": ["b", "a"], "entries": _entries(("a", "", 1)),
            "build": {"x": "1"}, "target_id": "t"}
    one = approval_sha(**base)
    assert one == approval_sha(**{**base, "scope": ["a", "b"]})
    for change in ({"store_id": "s2"}, {"target_id": "t2"}, {"build": {"x": "2"}},
                   {"entries": _entries(("a", "", 2))}):
        assert approval_sha(**{**base, **change}) != one


def test_a_replay_target_is_refused_as_a_source_naming_the_original() -> None:
    from menhir.services.graphiti_replay import ReplayRefused, refuse_reference_source

    refuse_reference_source([{"ingest_graphiti_replayed_from": None}])
    with pytest.raises(ReplayRefused, match="twin orig-1"):
        refuse_reference_source([{"ingest_graphiti_replayed_from": "orig-1"}])


def _run_apply(entries: list[Any], results: dict[str, Any], have: set[str]) -> tuple[dict[str, Any], list[Any]]:
    from menhir.services.graphiti_replay import apply_replay

    recorded: list[Any] = []
    ran: list[str] = []

    async def run(entry: Any) -> Any:
        ran.append(entry.queue_uuid)
        return results[entry.queue_uuid]

    out = asyncio.run(apply_replay(
        entries, run_episode=run, target_has_twin=lambda t: t in have,
        record=lambda e, o, r: recorded.append((e.queue_uuid, o)), heartbeat=lambda: None,
        semantic_digest_matches=lambda ns: True,
    ))
    return out, [recorded, ran]


def test_a_namespace_stops_at_its_first_failure_and_the_rest_are_not_reached() -> None:
    from menhir.services.graphiti_replay import DIFFERS, UNCHANGED, ReplayResult

    entries = _entries(("a", "", 1), ("a", "", 2), ("a", "", 3), ("b", "", 4))
    results = {"q1": ReplayResult(UNCHANGED), "q2": ReplayResult(DIFFERS, "candidates"),
               "q4": ReplayResult(UNCHANGED)}
    out, (recorded, ran) = _run_apply(entries, results, set())
    assert ran == ["q1", "q2", "q4"]
    assert ("q3", "not_reached") in recorded
    assert out["state"] == "INCOMPLETE"


def test_resume_skips_a_committed_twin_and_a_clean_run_is_applied() -> None:
    from menhir.services.graphiti_replay import UNCHANGED, ReplayResult

    entries = _entries(("a", "", 1), ("a", "", 2))
    out, (_recorded, ran) = _run_apply(entries, {"q2": ReplayResult(UNCHANGED)}, {"t1"})
    assert ran == ["q2"] and out["state"] == "APPLIED" and out["network_calls"] == 0


def test_a_miss_or_network_call_blocks_applied_even_when_unchanged() -> None:
    from menhir.services.graphiti_replay import UNCHANGED, ReplayResult

    out, _ = _run_apply(_entries(("a", "", 1)), {"q1": ReplayResult(UNCHANGED, misses=1)}, set())
    assert out["state"] == "INCOMPLETE"


def test_a_pending_finalize_twin_is_unavailable_without_running(tmp_path: Any) -> None:
    from menhir.services.graphiti_replay import SourceEpisode, replay_episode

    row = {"namespace": "n", "episode_id": "q", "ingest_graphiti_replay_outcome": "unavailable",
           "ingest_graphiti_replay_reason": "pending_finalize"}
    src = SourceEpisode("n", "q", "t", {}, row)

    class _Boom:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError("target touched")

    got = asyncio.run(replay_episode(src, worker=_Boom(), target_graph=_Boom(),
                                     source_sidecar=tmp_path / "none.db"))
    assert got.outcome == UNAVAILABLE


def test_the_cli_is_registered() -> None:
    from typer.testing import CliRunner

    from menhir.cli import app

    result = CliRunner().invoke(
        app, ["ingest-replay", "--help"], env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "400"}
    )
    assert result.exit_code == 0 and "--approval-sha" in result.output


@pytest.mark.parametrize("target_became_nonempty", [True, False])
def test_cli_apply_releases_failed_startup_and_refuses_unknown_nonempty_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target_became_nonempty: bool,
) -> None:
    import json
    from contextlib import nullcontext
    from importlib import import_module

    from menhir.core import bootstrap
    from menhir.infrastructure import graph_backend
    from menhir.infrastructure.ingest_apply_runs import IngestApplyRunStore
    from menhir.services import ingest_apply

    cli = import_module("menhir.cli.ingest_replay")
    source_uri, target_uri = "bolt://source:7687", "bolt://target:7687"
    source = SimpleNamespace(
        snapshot_store_identity=lambda: ("source", "2026-01-01"),
        replay_published_sources=lambda _ns: [],
        count_replay_erased_twins=lambda _ns: 0,
    )
    target = SimpleNamespace(
        snapshot_store_identity=lambda: ("target", "2026-01-01"),
        replay_target_is_empty=lambda: True,
    )
    endpoints = {source_uri: source, target_uri: target}
    monkeypatch.setattr(graph_backend, "open_graph_store", lambda _settings, *, uri: nullcontext(endpoints[uri]))
    monkeypatch.setattr(cli, "build_graph_backend", lambda store: store)
    monkeypatch.setattr(ingest_apply, "build_graph_backend", lambda store: store)

    events: list[str] = []

    async def shutdown() -> None:
        events.append("shutdown")
        raise RuntimeError("injected shutdown failure")

    async def close() -> None:
        events.append("close client")

    artifacts = SimpleNamespace(
        ingest_service=SimpleNamespace(shutdown=shutdown),
        graphiti_client=SimpleNamespace(close=close),
    )

    def build(_settings: Any, *, graph_repository: Any) -> Any:
        assert not target_became_nonempty, "replay initialized an unapproved nonempty target"
        assert graph_repository is target
        asyncio.get_running_loop()
        events.append("build")
        return artifacts

    async def prepare(built: Any, *, schema_only: bool = False) -> None:
        assert built is artifacts and schema_only
        events.append("prepare")
        raise OSError("injected startup failure")

    monkeypatch.setattr(bootstrap, "build_memory_services", build)
    monkeypatch.setattr(bootstrap, "prepare_memory_runtime", prepare)
    snapshot = SimpleNamespace(generation="run", dataset_sha256="a" * 64, store_id="source")
    journal_db = tmp_path / "replay-runs.db"
    assert cli._run(snapshot, source_uri, target_uri, ["test"], False, None, None, journal_db) == 0
    approval = json.loads(capsys.readouterr().out)["approval_sha"]

    target.replay_target_is_empty = lambda: not target_became_nonempty
    result = cli._run(snapshot, source_uri, target_uri, ["test"], True, approval, None, journal_db)
    row = IngestApplyRunStore(db_path=journal_db).get(approval)
    if target_became_nonempty:
        assert result == 2
        assert "the target is not empty" in capsys.readouterr().err
        assert row is None and events == []
    else:
        assert result == 1
        assert "Could not reach the snapshot (OSError)" in capsys.readouterr().err
        assert events == ["build", "prepare", "shutdown", "close client"]
        assert row is not None and row["state"] == "INCOMPLETE"
        assert row["owner_token"] is None and row["lease_expires_at"] is None


# --------------------------------------------------------------------------- audit tests


def test_tombstone_remove_list_names_every_replay_twin_field() -> None:
    import inspect
    import re

    from menhir.domain.graphiti_replay_receipt import CONTEXT_TWIN_FIELDS, REUSABLE_TWIN_FIELDS
    from menhir.infrastructure.memory_queries import MemoryQueryRepository

    src = inspect.getsource(MemoryQueryRepository._delete_memory_with_scalar_cascade_in_namespace)
    block = src[src.index("n.ingest_graphiti_pending_capture_id"):]
    block = block[: block.index("RETURN") if "RETURN" in block else 4000]
    removed = set(re.findall(r"n\.(\w+)", block))
    for name in (*CONTEXT_TWIN_FIELDS, *REUSABLE_TWIN_FIELDS):
        assert name in removed or f"ingest_graphiti_{name}" in removed, name


def test_an_async_openai_client_makes_zero_http_requests_under_verify(monkeypatch: Any) -> None:
    import httpx

    from menhir.config.settings import MemorySettings
    from menhir.infrastructure.graphiti_replay_serving import bound_replay_context
    from menhir.infrastructure.observability import build_async_openai_client

    sent: list[Any] = []

    async def counting(self: Any, request: Any) -> Any:
        sent.append(request)
        return httpx.Response(200, json=_completion("x"))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", counting)
    client = build_async_openai_client(
        base_url="http://203.0.113.9/v1", api_key="k", settings=MemorySettings()
    )
    ctx = _ctx({})

    async def go() -> None:
        with bound_replay_context(ctx):
            with pytest.raises(ReplayMiss):
                await acreate_chat_completion(client.chat.completions.create, REQ, base_url=BASE, label="t", shape=False)  # unrecorded request: a miss
            with pytest.raises(ReplayMiss):
                await client.chat.completions.create(**REQ)  # bypassing the wrapper: the transport trips

    asyncio.run(go())
    assert sent == [] and ctx.network_calls >= 1


def test_breaker_frees_the_probe_without_a_failure_on_replay_diverged() -> None:
    from menhir.infrastructure.circuit_breaker import CircuitBreaker, CircuitState

    breaker = CircuitBreaker(name="t", failure_threshold=1)

    async def diverge() -> None:
        raise ReplayDiverged("candidates", "x")

    async def go() -> None:
        for _ in range(3):
            with pytest.raises(ReplayDiverged):
                await breaker.call(diverge)

    asyncio.run(go())
    assert breaker._state is CircuitState.CLOSED and breaker._failures == 0
    assert breaker._probe_in_flight is False


@pytest.mark.parametrize(
    "exc,reason",
    [(ReplayDiverged("candidates", "x"), "replay_diverged"), (ReplayMiss("m"), "replay_miss")],
)
def test_worker_loop_releases_a_replay_claim_as_failed_and_keeps_running(exc: Any, reason: str) -> None:
    from menhir.services.ingest_worker import IngestWorkerMixin

    released: list[tuple[str, str, str]] = []

    class Graph:
        def mark_episode_failed(self, uuid: str, why: str, *, worker_id: str) -> None:
            released.append((uuid, why, worker_id))

    class W(IngestWorkerMixin):
        _worker_id = "w1"
        _lease_recovery_poll_s = 5.0
        graph_adapter = Graph()

        def __init__(self) -> None:
            self.q: asyncio.Queue[str] = asyncio.Queue()
            self._queued_episode_ids: set[str] = set()
            self.seen: list[str] = []

        def _queue(self) -> Any:
            return self.q

        async def _process_pending_episode(self, episode_uuid: str) -> None:
            self.seen.append(episode_uuid)
            if episode_uuid == "e1":
                raise exc

    async def go() -> W:
        w = W()
        for u in ("e1", "e2"):
            w.q.put_nowait(u)
        task = asyncio.create_task(w._enrichment_worker_loop())
        await asyncio.wait_for(w.q.join(), 5)
        task.cancel()
        return w

    w = asyncio.run(go())
    assert released == [("e1", reason, "w1")] and w.seen == ["e1", "e2"]


def test_replay_episode_classifies_diverged_as_differs_and_releases() -> None:
    from menhir.services import graphiti_replay as gr

    released: list[tuple[str, str]] = []

    class Worker:
        async def _process_pending_episode(self, uuid: str) -> None:
            raise ReplayDiverged("candidates", "universe changed")

        async def _release_replay_failure(self, uuid: str, reason: str) -> None:
            released.append((uuid, reason))

    prepared = SimpleNamespace(context=ReplayContext(), attempts=0, receipt=None)
    src = SimpleNamespace(queue_uuid="q1")
    real = gr.prepare
    gr.prepare = lambda *a, **k: prepared  # type: ignore[assignment]
    try:
        res = asyncio.run(gr.replay_episode(src, worker=Worker(), target_graph=None,  # type: ignore[arg-type]
                                            source_sidecar="x", seed=lambda *a: None))
    finally:
        gr.prepare = real
    assert (res.outcome, res.reason) == (DIFFERS, "candidates: universe changed")
    assert released == [("q1", "replay_diverged")]


def test_replay_episode_records_the_reason_of_a_bound_context_divergence() -> None:
    from menhir.services import graphiti_replay as gr

    ctx = ReplayContext()
    ctx.note_divergence("candidates", "add_episode candidate universe changed")

    class Worker:
        async def _process_pending_episode(self, uuid: str) -> None:
            return None

        async def _release_replay_failure(self, uuid: str, reason: str) -> None:
            return None

    prepared = SimpleNamespace(context=ctx, attempts=0, receipt=None)
    real = gr.prepare
    gr.prepare = lambda *a, **k: prepared  # type: ignore[assignment]
    try:
        res = asyncio.run(gr.replay_episode(SimpleNamespace(queue_uuid="q1"), worker=Worker(),
                                            target_graph=None, source_sidecar="x",  # type: ignore[arg-type]
                                            seed=lambda *a: None))
    finally:
        gr.prepare = real
    assert res.outcome == DIFFERS
    assert "add_episode candidate universe changed" in (res.reason or "")


def test_real_repair_edge_facts_does_not_swallow_a_replay_miss() -> None:
    from menhir.infrastructure.llm import LLMAdapter

    class Backend:
        async def create_chat_completion(self, **_: Any) -> str:
            raise ReplayMiss("chat")

    adapter = LLMAdapter(base_url=BASE, api_key="k", chat_model="m", embed_model="e", backend=Backend())  # type: ignore[arg-type]
    edges = [{"source": "a", "target": "b", "relation": "KNOWS"}]
    with pytest.raises(ReplayMiss):
        asyncio.run(adapter.repair_edge_facts("episode", edges))


def test_a_miss_inside_a_best_effort_judge_still_fails_through_the_counter() -> None:
    # A judge that logs and returns None on any Exception cannot catch the BaseException; one that
    # catches BaseException (or a cancelled gather) is still caught by the sticky counter.
    ctx = ReplayContext(mode="verify")

    async def judge() -> str | None:
        try:
            raise ctx.miss("chat")
        except BaseException:
            return None
        return "x"

    assert asyncio.run(judge()) is None
    assert ctx.misses == 1


# --------------------------------------------------------------------------- replay needs a capture


class _LinkTx:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def execute(self, query: str, params: dict[str, Any]) -> list[dict]:
        self.calls.append(query)
        return [{"linked": 1, "written": 0}]


def test_a_replay_without_a_capture_does_not_publish() -> None:
    # Point 1 runs only under a capture, so a replay without one must fail closed.
    from menhir.infrastructure.publish_fence import ClaimFence, GateFence, MenhirPublishFence

    fence = MenhirPublishFence(
        ClaimFence(q_uuid="q", worker_id="w", claim_started_at="2026-01-01T00:00:00Z",
                   namespace_key="default", reserved_twin_uuid="t"),
        GateFence(epoch=0),
    )
    ctx = ReplayContext()
    with bound_replay_context(ctx), pytest.raises(ReplayDiverged) as info:
        asyncio.run(fence.after_write(
            _LinkTx(), episode_uuid="t", entity_node_uuids=[], entity_edge_uuids=[],
            previous_episode_uuids=[],
        ))
    assert (info.value.outcome, info.value.reason) == ("candidates", "replay_without_capture")
    assert ctx.diverged is info.value


def test_a_replay_without_a_capture_does_not_write_ready() -> None:
    # Point 2 runs only under a capture, so READY must not take the capture-off path.
    from menhir.services.enrichment_steps import _mark_ready

    adapter = SimpleNamespace(mark_episode_ready=lambda *a, **k: pytest.fail("READY written"))
    ctx = SimpleNamespace(
        graph_adapter=adapter, episode_uuid="q", worker_id="w", claimed={},
        claim_fence=None, gate_fence=None, graphiti_replay_capture=False,
    )
    with bound_replay_context(ReplayContext()), pytest.raises(ReplayDiverged) as info:
        asyncio.run(_mark_ready(
            ctx, resolved_episode_uuid="t", nodes_touched=0, edges_touched=0,
            node_uuids=[], edge_uuids=[],
        ))
    assert info.value.outcome == "finalize_candidates"


def test_apply_refuses_to_write_telemetry_or_the_journal_into_the_source_sidecar(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import typer

    from menhir.cli.ingest_replay import refuse_sidecar_writes

    source = tmp_path / "source.db"
    other = tmp_path / "other.db"
    monkeypatch.setenv("MENHIR_MCP_TELEMETRY_DB", str(source))
    with pytest.raises(typer.BadParameter, match="process telemetry DB"):
        refuse_sidecar_writes(source, other)
    monkeypatch.setenv("MENHIR_MCP_TELEMETRY_DB", str(other))
    with pytest.raises(typer.BadParameter, match="--journal-db"):
        refuse_sidecar_writes(source, source)
    refuse_sidecar_writes(source, tmp_path / "journal.db")
