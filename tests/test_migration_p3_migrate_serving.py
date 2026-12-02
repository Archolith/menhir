"""#469 version migration Phase 3: migrate serving, the spend cap, the scratch store and the gate.

One test per serving rule and per migrate gate row (ADR 0011 amendment, gate table).
"""

from __future__ import annotations

import asyncio
import struct
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import TypeAdapter

from menhir.config.result_settings import RESULT_SETTINGS_FIELDS, result_settings_sha256
from menhir.domain.graphiti_observation import (
    OBSERVATION_SCHEMA_ID,
    GraphitiObservation,
    ObservationVectorRef,
)
from menhir.domain.graphiti_replay_receipt import (
    GraphitiReplayContract,
    GraphitiReplayReceipt,
    PreExecutionState,
    ReplayBlocked,
    ReplayDependencies,
    ReplaySource,
    ReusableOutcome,
    ObservationReference,
    authorize_migration,
)
from menhir.infrastructure import model_prices
from menhir.infrastructure.graphiti_client import BreakerGuardedEmbedder
from menhir.infrastructure.graphiti_migrate_paid_store import PaidAnswerStore
from menhir.infrastructure.graphiti_replay_serving import (
    MODE_MIGRATE,
    MigrationBudget,
    ReplayBudgetExhausted,
    ReplayContext,
    ReplayDiverged,
    ReplayMiss,
    begin_chat,
    bound_replay_context,
    charge_embedding_texts,
    serve_chat,
    serve_fulltext_ranking,
)
from menhir.infrastructure.graphiti_request_log import (
    GRAPHITI_REQUEST_DIGEST_VERSION,
    sent_request_digest,
    text_sha256,
)
from menhir.infrastructure.openai_calls import acreate_chat_completion
from menhir.services import graphiti_replay as svc

BASE = "https://api.openai.com/v1"
REQ = {"model": "gpt-6-luna", "messages": [{"role": "user", "content": "hi"}],
       "max_completion_tokens": 100}
D = "a" * 64


def _completion(text: str, usage: dict[str, Any] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "c1", "object": "chat.completion", "created": 1, "model": "gpt-6-luna",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": text}}],
    }
    if usage is not None:
        body["usage"] = usage
    return body


def _migrate(cap: float = 1.0, **kw: Any) -> ReplayContext:
    kw.setdefault("paid_sink", lambda *row: None)
    return ReplayContext(mode=MODE_MIGRATE, budget=MigrationBudget(cap_usd=cap), **kw)


class _Create:
    def __init__(self, response: Any = None, error: BaseException | None = None) -> None:
        self.calls = 0
        self.response = response
        self.error = error

    async def __call__(self, **kwargs: Any) -> Any:
        self.calls += 1
        if self.error is not None:
            raise self.error
        from openai.types.chat import ChatCompletion

        return ChatCompletion.model_validate(self.response)


def _call(ctx: ReplayContext, create: _Create) -> Any:
    async def go() -> Any:
        with bound_replay_context(ctx):
            return await acreate_chat_completion(create, REQ, base_url=BASE, label="t", shape=False)

    return asyncio.run(go())


# --------------------------------------------------------------------------- spend cap


def test_the_budget_refuses_a_reservation_past_the_cap_and_settles_to_the_real_cost() -> None:
    budget = MigrationBudget(cap_usd=0.10, spent_usd=0.02)
    held = budget.reserve(0.05)
    with pytest.raises(ReplayBudgetExhausted):
        budget.reserve(0.04)  # 0.02 spent + 0.05 reserved + 0.04 > 0.10
    budget.settle(held, 0.01)
    assert budget.reserved_usd == 0 and budget.spent_usd == pytest.approx(0.03)
    budget.release(budget.reserve(0.07))
    assert budget.reserved_usd == 0


def test_the_cap_is_a_base_exception_so_no_best_effort_handler_pays_anyway() -> None:
    assert not issubclass(ReplayBudgetExhausted, Exception)


# --------------------------------------------------------------------------- chat


def test_a_held_answer_is_served_without_paying_or_leaving_source_identical() -> None:
    digest = sent_request_digest(REQ, BASE)
    ctx = _migrate()
    ctx.attempts[(digest, 0)] = ("ok", _completion("held"))
    create = _Create()
    assert _call(ctx, create).choices[0].message.content == "held"
    assert create.calls == 0 and ctx.source_identical and ctx.budget.spent_usd == 0


def test_a_tier_change_still_matches_the_held_answer() -> None:
    digest = sent_request_digest(REQ, BASE)
    ctx = _migrate()
    ctx.attempts[(digest, 0)] = ("ok", _completion("held"))
    with bound_replay_context(ctx):
        served, paid = begin_chat({**REQ, "service_tier": "flex", "timeout": 900}, BASE)
    assert paid is None and served.choices[0].message.content == "held"


def test_a_miss_is_paid_settled_from_usage_and_kept_before_the_caller_sees_it() -> None:
    kept: list[tuple[str, int, Any, float]] = []
    ctx = _migrate(paid_sink=lambda *row: kept.append(row))
    usage = {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100}
    create = _Create(_completion("paid", usage))
    assert _call(ctx, create).choices[0].message.content == "paid"
    cost = (1000 * 0.10 + 100 * 0.50) / 1_000_000
    assert create.calls == 1 and ctx.paid_chat_calls == 1
    assert ctx.budget.spent_usd == pytest.approx(cost) and ctx.budget.reserved_usd == 0
    assert not ctx.source_identical and ctx.left_source_identical.startswith("chat:")
    (digest, ordinal, body, kept_cost), = kept
    assert (digest, ordinal) == (sent_request_digest(REQ, BASE), 0)
    assert body["choices"][0]["message"]["content"] == "paid" and kept_cost == pytest.approx(cost)


def test_a_paid_call_that_fails_frees_its_reservation_and_is_noted() -> None:
    ctx = _migrate()
    with pytest.raises(RuntimeError):
        _call(ctx, _Create(error=RuntimeError("provider down")))
    assert ctx.budget.reserved_usd == 0 and ctx.budget.spent_usd == 0
    assert ctx.paid_failure.startswith("RuntimeError:")


def test_a_miss_past_the_cap_is_refused_before_anything_is_sent() -> None:
    ctx = _migrate(cap=1e-9)
    create = _Create(_completion("x"))
    with pytest.raises(ReplayBudgetExhausted):
        _call(ctx, create)
    assert create.calls == 0


def test_an_unpriced_model_is_refused_rather_than_priced_at_zero() -> None:
    ctx = _migrate()
    with bound_replay_context(ctx), pytest.raises(ReplayMiss):
        begin_chat({**REQ, "model": "no-such-model"}, BASE)
    assert ctx.miss_reasons == ["unpriced:no-such-model"]


def test_a_migrate_context_without_a_budget_refuses_to_pay() -> None:
    ctx = ReplayContext(mode=MODE_MIGRATE)
    with bound_replay_context(ctx), pytest.raises(ReplayMiss):
        begin_chat(REQ, BASE)


def test_serve_chat_refuses_a_migrate_miss_it_could_not_settle() -> None:
    ctx = _migrate()
    with bound_replay_context(ctx), pytest.raises(ReplayMiss):
        serve_chat(REQ, BASE)
    assert ctx.budget.reserved_usd == 0


def test_a_resumed_run_serves_what_it_already_paid_for() -> None:
    digest = sent_request_digest(REQ, BASE)
    ctx = _migrate()
    assert ctx.add_paid_answers([(digest, 0, _completion("paid before"))]) == 1
    create = _Create()
    assert _call(ctx, create).choices[0].message.content == "paid before"
    assert create.calls == 0


def test_a_source_answer_wins_over_a_paid_answer_for_the_same_key() -> None:
    ctx = _migrate()
    ctx.attempts[("d", 0)] = ("ok", _completion("source"))
    assert ctx.add_paid_answers([("d", 0, _completion("paid")), ("d", 1, None)]) == 0
    assert ctx.attempts[("d", 0)][1]["choices"][0]["message"]["content"] == "source"


def test_a_paid_answer_replaces_a_source_attempt_with_no_body() -> None:
    ctx = _migrate()
    ctx.attempts[("d", 0)] = ("invalid_response", None)
    assert ctx.add_paid_answers([("d", 0, _completion("paid"))]) == 1


def test_serving_a_resumed_paid_answer_leaves_source_identical() -> None:
    digest = sent_request_digest(REQ, BASE)
    ctx = _migrate()
    ctx.add_paid_answers([(digest, 0, _completion("paid before"))])
    _call(ctx, _Create())
    assert not ctx.source_identical and ctx.left_source_identical.startswith("paid_chat:")


def test_a_failed_paid_call_gives_its_ordinal_back_so_the_retry_keeps_the_resume_key() -> None:
    kept: list[tuple[str, int, Any, float]] = []
    ctx = _migrate(paid_sink=lambda *row: kept.append(row))
    with pytest.raises(RuntimeError):
        _call(ctx, _Create(error=RuntimeError("provider down")))
    _call(ctx, _Create(_completion("retry")))
    assert [row[1] for row in kept] == [0]


@pytest.mark.parametrize("error", [asyncio.CancelledError(), TimeoutError()])
def test_a_cancelled_or_timed_out_paid_call_is_charged_at_its_reservation(error: BaseException) -> None:
    ctx = _migrate()
    with pytest.raises(type(error)):
        _call(ctx, _Create(error=error))
    assert ctx.budget.reserved_usd == 0
    assert ctx.budget.spent_usd == pytest.approx(model_prices.chat_reservation_usd(REQ))


def test_a_sink_failure_cannot_be_swallowed_and_is_noted() -> None:
    def broken(*_row: Any) -> None:
        raise OSError("disk full")

    ctx = _migrate(paid_sink=broken)
    with pytest.raises(ReplayMiss):
        _call(ctx, _Create(_completion("paid")))
    assert ctx.paid_failure == "paid_sink:OSError"


def test_a_migrate_context_without_a_sink_refuses_to_pay() -> None:
    ctx = ReplayContext(mode=MODE_MIGRATE, budget=MigrationBudget(cap_usd=1.0))
    create = _Create(_completion("x"))
    with pytest.raises(ReplayMiss):
        _call(ctx, create)
    assert create.calls == 0 and ctx.miss_reasons[0].startswith("unkept:")


def test_a_setup_outside_migrate_mode_is_refused(tmp_path: Any) -> None:
    with pytest.raises(ValueError, match="only migrate mode"):
        svc.prepare(_source(), tmp_path / "x.db", mode="verify", migration=_setup())


# --------------------------------------------------------------------------- embeddings


class _Inner:
    config = SimpleNamespace(embedding_model="text-embedding-3-small", embedding_dim=2, base_url=BASE)

    def __init__(self) -> None:
        self.batches: list[list[str]] = []

    async def create_batch(self, texts: list[str]) -> list[list[float]]:
        self.batches.append(list(texts))
        return [[9.0, 9.0] for _ in texts]

    async def create(self, x: Any) -> list[float]:
        self.batches.append([x] if isinstance(x, str) else list(x))
        return [7.0, 7.0]


def _held(ctx: ReplayContext, text: str, model: str = "text-embedding-3-small") -> None:
    ctx.vectors[text_sha256(text)] = (model, 2, struct.pack("<2f", 1.0, 2.0))


def _embed(ctx: ReplayContext, inner: _Inner, texts: list[str]) -> list[list[float]]:
    async def go() -> list[list[float]]:
        with bound_replay_context(ctx):
            return await BreakerGuardedEmbedder(inner).create_batch(texts)

    return asyncio.run(go())


def test_embeddings_are_served_per_text_and_only_the_missing_texts_are_paid() -> None:
    ctx = _migrate()
    _held(ctx, "held")
    inner = _Inner()
    assert _embed(ctx, inner, ["held", "new"]) == [[1.0, 2.0], [9.0, 9.0]]
    assert inner.batches == [["new"]]
    assert ctx.paid_embedding_texts == 1 and ctx.budget.spent_usd > 0
    assert not ctx.source_identical


def test_a_fully_held_batch_pays_nothing_and_stays_source_identical() -> None:
    ctx = _migrate()
    _held(ctx, "a")
    _held(ctx, "b")
    inner = _Inner()
    assert _embed(ctx, inner, ["a", "b"]) == [[1.0, 2.0], [1.0, 2.0]]
    assert inner.batches == [] and ctx.source_identical


def test_a_vector_of_another_model_does_not_answer() -> None:
    ctx = _migrate()
    _held(ctx, "a", model="text-embedding-3-large")
    inner = _Inner()
    _embed(ctx, inner, ["a"])
    assert inner.batches == [["a"]]


def test_a_single_embed_miss_pays_for_every_input_it_sends() -> None:
    ctx = _migrate()
    inner = _Inner()

    async def go() -> list[float]:
        with bound_replay_context(ctx):
            return await BreakerGuardedEmbedder(inner).create("q")

    assert asyncio.run(go()) == [7.0, 7.0] and ctx.paid_embedding_texts == 1


def test_an_unkeyable_embedding_input_is_refused_under_migrate() -> None:
    ctx = _migrate()

    async def go() -> Any:
        with bound_replay_context(ctx):
            return await BreakerGuardedEmbedder(_Inner()).create_batch([[1, 2, 3]])  # token ids

    with pytest.raises(ReplayMiss):
        asyncio.run(go())


def test_charging_embeddings_respects_the_cap() -> None:
    ctx = _migrate(cap=1e-12)
    with bound_replay_context(ctx), pytest.raises(ReplayBudgetExhausted):
        charge_embedding_texts("text-embedding-3-small", ["x" * 300])


# --------------------------------------------------------------------------- rankings


def test_rankings_are_served_only_while_source_identical() -> None:
    ctx = _migrate()
    ctx.rankings[("k", 0)] = ("u1",)
    ctx.rankings[("k", 1)] = ("u2",)
    with bound_replay_context(ctx):
        assert serve_fulltext_ranking("nodes", "k") == ("u1",)
        ctx.leave_source_identical("test")
        assert serve_fulltext_ranking("nodes", "k") is None


def test_a_ranking_the_source_did_not_run_leaves_source_identical() -> None:
    ctx = _migrate()
    with bound_replay_context(ctx):
        assert serve_fulltext_ranking("edges", "unknown") is None
    assert not ctx.source_identical and ctx.left_source_identical.startswith("fulltext:edges")


def test_a_served_ranking_is_recorded_into_the_target_capture() -> None:
    from menhir.infrastructure.graphiti_candidate_capture import (
        _FulltextRankingHook,
        fulltext_ranking_key_sha256,
    )

    key = {"q": "x"}
    recorded: list[tuple[str, tuple[str, ...]]] = []
    capture = SimpleNamespace(record_ranking=lambda k, u: recorded.append((k, tuple(u))))
    ctx = _migrate()
    ctx.rankings[(fulltext_ranking_key_sha256(key), 0)] = ("u1", "u2")
    with bound_replay_context(ctx):
        assert _FulltextRankingHook(capture).ranking("nodes", key) == ("u1", "u2")
    assert recorded == [(fulltext_ranking_key_sha256(key), ("u1", "u2"))]


def test_verify_mode_still_does_not_record_a_served_ranking() -> None:
    from menhir.infrastructure.graphiti_candidate_capture import (
        _FulltextRankingHook,
        fulltext_ranking_key_sha256,
    )

    key = {"q": "x"}
    recorded: list[Any] = []
    ctx = ReplayContext()
    ctx.rankings[(fulltext_ranking_key_sha256(key), 0)] = ("u1",)
    with bound_replay_context(ctx):
        _FulltextRankingHook(SimpleNamespace(record_ranking=lambda *a: recorded.append(a))).ranking(
            "nodes", key
        )
    assert recorded == []


# --------------------------------------------------------------------------- verification points


def _receipt(**contract: Any) -> GraphitiReplayReceipt:
    fields = {"stage_contract_version": "2", "graphiti_build": "g", "model_identities": ("m",),
              "model_contract_sha256": D, "prompt_bundle_sha256": D, **contract}
    return GraphitiReplayReceipt(
        receipt_schema_version=1,
        source=ReplaySource(namespace="n", episode_id="e", source_revision_sha256=D,
                            causal_scope="n", causal_position=1),
        menhir_build="1",
        contract=GraphitiReplayContract(**fields),
        result=ReusableOutcome(
            outcome="complete",
            dependencies=ReplayDependencies(
                effective_inputs_sha256=D, causal_prefix_sha256=D, candidate_scope="graphiti-job",
                candidate_universe_sha256=D, finalize_universe_sha256=D,
            ),
            observation=ObservationReference(schema_id=OBSERVATION_SCHEMA_ID, sha256=D),
        ),
    )


def test_a_universe_mismatch_under_changed_code_leaves_source_identical() -> None:
    ctx = _migrate(receipt=_receipt(), code_changed=True)
    ctx.check_universe("add_episode", "b" * 64, "graphiti-job", D)
    assert not ctx.source_identical and ctx.diverged is None
    assert ctx.left_source_identical.startswith("add_episode_universe:")


def test_a_universe_mismatch_under_unchanged_code_fails_closed() -> None:
    ctx = _migrate(receipt=_receipt())
    with pytest.raises(ReplayDiverged):
        ctx.check_universe("finalize", "b" * 64, "graphiti-job", None)


def test_the_verification_points_are_skipped_once_source_identical_is_left() -> None:
    ctx = _migrate(receipt=_receipt(), source_identical=False)
    ctx.check_universe("add_episode", "b" * 64, "other-scope", None)  # would raise in verify
    assert ctx.diverged is None


def test_a_matching_universe_keeps_source_identical() -> None:
    ctx = _migrate(receipt=_receipt(), code_changed=True)
    ctx.check_universe("add_episode", D, "graphiti-job", D)
    assert ctx.source_identical


# --------------------------------------------------------------------------- gate table


def _observation(**kw: Any) -> GraphitiObservation:
    return GraphitiObservation(namespace="n", source_episode_uuid="e", capture_id="c", **kw)


def _gate(receipt: GraphitiReplayReceipt, observation: GraphitiObservation, **current: Any) -> Any:
    artifact = observation.canonical_bytes()
    receipt = receipt.model_copy(update={"result": receipt.result.model_copy(update={
        "observation": ObservationReference(schema_id=OBSERVATION_SCHEMA_ID,
                                            sha256=observation.digest())})})
    state = {
        "source": receipt.source, "contract": receipt.contract, "effective_inputs_sha256": D,
        "causal_prefix_sha256": D, "observation_schema_id": OBSERVATION_SCHEMA_ID,
        "evidence_access": "allowed", **current,
    }
    pre = PreExecutionState(**state)
    return authorize_migration(
        receipt, lambda: pre, lambda _s, _r: artifact,
        {OBSERVATION_SCHEMA_ID: TypeAdapter(GraphitiObservation)},
    )


def test_gate_same_code_has_no_changes() -> None:
    _obs, changed = _gate(_receipt(), _observation())
    assert changed == ()


@pytest.mark.parametrize(
    ("current_contract", "field"),
    [
        ({"graphiti_build": "g2"}, "graphiti_build"),
        ({"prompt_bundle_sha256": "b" * 64}, "prompt_bundle_sha256"),
        ({"model_identities": ("m2",)}, "model_identities"),
    ],
)
def test_gate_build_prompt_and_model_changes_are_paid_not_refused(current_contract: Any, field: str) -> None:
    contract = _receipt().contract.model_copy(update=current_contract)
    _obs, changed = _gate(_receipt(), _observation(), contract=contract)
    assert field in changed


def test_gate_effective_inputs_change_is_paid_not_refused() -> None:
    _obs, changed = _gate(_receipt(), _observation(), effective_inputs_sha256="b" * 64)
    assert changed == ("effective_inputs_sha256",)


def test_gate_causal_prefix_is_not_compared() -> None:
    _obs, changed = _gate(_receipt(), _observation(), causal_prefix_sha256="b" * 64)
    assert changed == ()


def test_gate_refuses_a_stage_contract_change() -> None:
    contract = _receipt().contract.model_copy(update={"stage_contract_version": "3"})
    with pytest.raises(ReplayBlocked, match="stage contract"):
        _gate(_receipt(), _observation(), contract=contract)


def test_gate_refuses_a_source_change() -> None:
    source = _receipt().source.model_copy(update={"source_revision_sha256": "b" * 64})
    with pytest.raises(ReplayBlocked, match="source identity"):
        _gate(_receipt(), _observation(), source=source)


@pytest.mark.parametrize("access", ["erased", "denied", "unknown"])
def test_gate_refuses_evidence_that_is_not_allowed(access: str) -> None:
    with pytest.raises(ReplayBlocked, match="evidence access"):
        _gate(_receipt(), _observation(), evidence_access=access)


def test_gate_refuses_another_observation_schema() -> None:
    with pytest.raises(ReplayBlocked, match="observation schema"):
        _gate(_receipt(), _observation(), observation_schema_id="graphiti-observation.2")


def test_gate_refuses_an_artifact_whose_digest_does_not_match() -> None:
    receipt = _receipt()
    pre = PreExecutionState(
        source=receipt.source, contract=receipt.contract, effective_inputs_sha256=D,
        causal_prefix_sha256=D, observation_schema_id=OBSERVATION_SCHEMA_ID, evidence_access="allowed",
    )
    with pytest.raises(ReplayBlocked, match="digest"):
        authorize_migration(receipt, lambda: pre, lambda _s, _r: b"{}",
                            {OBSERVATION_SCHEMA_ID: TypeAdapter(GraphitiObservation)})


def _setup(**kw: Any) -> svc.MigrationSetup:
    fields = {"budget": MigrationBudget(cap_usd=1.0), "settings_sha256": "s1",
              "embedding_model": "text-embedding-3-small", "embedding_dimensions": 1024, **kw}
    return svc.MigrationSetup(**fields)


def _source(**twin: Any) -> svc.SourceEpisode:
    row = {"ingest_graphiti_request_digest_version": GRAPHITI_REQUEST_DIGEST_VERSION, **twin}
    return svc.SourceEpisode(namespace="n", queue_uuid="e", twin_uuid="t", queue={}, twin_row=row)


def _vector(model: str = "text-embedding-3-small", dims: int = 1024) -> ObservationVectorRef:
    return ObservationVectorRef(input_sha256=D, model=model, dimensions=dims, vector_sha256=D)


def test_gate_refuses_another_request_digest_version() -> None:
    with pytest.raises(ReplayBlocked, match="request digest version"):
        svc._migration_changes(_source(ingest_graphiti_request_digest_version="4"),
                               _receipt(), _observation(), _setup())


@pytest.mark.parametrize("ref", [_vector(model="text-embedding-3-large"), _vector(dims=1536)])
def test_gate_refuses_an_embedding_model_or_dimension_change(ref: ObservationVectorRef) -> None:
    with pytest.raises(ReplayBlocked, match="embedding model"):
        svc._migration_changes(_source(), _receipt(), _observation(vectors=[ref]), _setup())


def test_gate_a_settings_change_is_paid_not_refused() -> None:
    changed = svc._migration_changes(
        _source(), _receipt(), _observation(settings_sha256="s0", vectors=[_vector()]), _setup()
    )
    assert "settings_sha256" in changed


def test_gate_an_unknown_settings_fingerprint_is_not_a_change() -> None:
    changed = svc._migration_changes(_source(), _receipt(), _observation(), _setup())
    assert "settings_sha256" not in changed


def test_gate_a_chat_model_the_configuration_does_not_call_is_paid_not_refused() -> None:
    changed = svc._migration_changes(
        _source(), _receipt(), _observation(), _setup(model_identities=frozenset({"m2"}))
    )
    assert "chat_model" in changed
    same = svc._migration_changes(
        _source(), _receipt(), _observation(), _setup(model_identities=frozenset({"m", "m2"}))
    )
    assert "chat_model" not in same


def test_gate_a_menhir_build_change_is_paid_not_refused() -> None:
    from menhir import __version__

    changed = svc._migration_changes(_source(), _receipt(), _observation(), _setup())
    assert ("menhir_build" in changed) == (__version__ != "1")


def test_migrate_mode_needs_a_setup(tmp_path: Any) -> None:
    with pytest.raises(ValueError, match="MigrationSetup"):
        svc.prepare(_source(), tmp_path / "x.db", mode=MODE_MIGRATE)


# --------------------------------------------------------------------------- scratch store


def test_the_paid_store_keeps_answers_per_run_and_episode_across_reopen(tmp_path: Any) -> None:
    path = tmp_path / "paid.db"
    store = PaidAnswerStore(path)
    keep = store.sink("run1", "n", "e")
    keep("d", 0, _completion("one"), 0.001)
    keep("d", 0, _completion("ignored"), 0.5)  # the first paid answer wins
    store.put("run1", "n", "other", "d", 0, _completion("x"), 0.002)
    store.close()
    store = PaidAnswerStore(path)
    (row,) = store.answers("run1", "n", "e")
    assert row[:2] == ("d", 0) and row[2]["choices"][0]["message"]["content"] == "one"
    assert store.answers("run2", "n", "e") == []
    assert store.drop_namespace("n") == 2 and store.answers("run1", "n", "e") == []
    store.close()


def test_the_paid_store_refuses_an_answer_with_no_body(tmp_path: Any) -> None:
    store = PaidAnswerStore(tmp_path / "paid.db")
    with pytest.raises(ValueError):
        store.put("r", "n", "e", "d", 0, None, 0.0)
    store.close()


# --------------------------------------------------------------------------- settings and prices


def test_the_settings_allow_list_names_no_secret_or_transport_field() -> None:
    lowered = [f.lower() for f in RESULT_SETTINGS_FIELDS]
    for word in ("key", "password", "secret", "token_store", "uri", "url"):
        assert not any(word in f for f in lowered), word


def test_the_settings_fingerprint_follows_listed_fields_only() -> None:
    from menhir.config import MemorySettings

    base = MemorySettings()
    assert result_settings_sha256(base) == result_settings_sha256(
        MemorySettings(neo4j_password="changed", operator_key="changed")
    )
    assert result_settings_sha256(base) != result_settings_sha256(
        MemorySettings(auto_merge_mode="on")
    )


def test_prices_strip_a_snapshot_suffix_and_refuse_an_unknown_model() -> None:
    assert model_prices.rates_for("gpt-6-luna-2026-10-15") == model_prices.rates_for("gpt-6-luna")
    with pytest.raises(model_prices.UnknownModelPrice):
        model_prices.rates_for("no-such-model")


def test_cached_input_is_priced_at_the_cached_rate() -> None:
    usage = {"prompt_tokens": 1000, "completion_tokens": 0,
             "prompt_tokens_details": {"cached_tokens": 400}}
    assert model_prices.chat_cost_usd("gpt-6-luna", usage) == pytest.approx(
        (600 * 0.10 + 400 * 0.01) / 1_000_000
    )
    assert model_prices.chat_cost_usd("gpt-6-luna", None) is None


def test_a_reservation_bounds_the_cost_of_its_request_in_any_script() -> None:
    request = {**REQ, "messages": [{"role": "user", "content": "漢" * 4000}],
               "tools": [{"type": "function", "function": {"name": "f" * 500}}]}
    worst = model_prices.chat_cost_usd(
        "gpt-6-luna", {"prompt_tokens": 4000 + 500, "completion_tokens": 100}
    )
    assert model_prices.chat_reservation_usd(request) >= worst


def test_the_observation_records_the_settings_fingerprint() -> None:
    from menhir.infrastructure.graphiti_observation_store import build_observation
    from menhir.infrastructure.graphiti_request_log import GraphitiRequestLog

    log = GraphitiRequestLog(retain_bodies=True)
    log.record(prompt_name="p", model="m", digest="d", response={"x": 1})
    observation, _v, _s = build_observation(
        log, None, namespace="n", source_episode_uuid="e", capture_id="c", settings_sha256="s1"
    )
    assert observation.settings_sha256 == "s1"


def test_configure_carries_the_settings_fingerprint_to_the_worker() -> None:
    from menhir.services.ingest_service import IngestService

    ingest = IngestService(graphiti_client=None, graph_adapter=None, llm=None)  # type: ignore[arg-type]
    assert ingest._result_settings_sha256 == ""
    ingest.configure(result_settings_sha256="s1")
    assert ingest._result_settings_sha256 == "s1"
