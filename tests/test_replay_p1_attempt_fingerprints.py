"""Offline tests: embedding and chat attempt fingerprints (#469 replay foundation, Phase 1)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest
from graphiti_core.prompts.models import Message

from menhir.config import MemorySettings
from menhir.infrastructure.graphiti_client import BreakerGuardedEmbedder, GraphitiClient
from menhir.infrastructure.graphiti_llm_adapter import MenhirOpenAIGenericClient
from menhir.infrastructure.graphiti_request_log import (
    LOG_COMPLETE,
    LOG_INCOMPLETE,
    OUTCOME_INVALID_RESPONSE,
    OUTCOME_OK,
    GraphitiRequestLog,
    active_request_log,
    capture_graphiti_requests,
    sent_request_digest,
)
from menhir.infrastructure.llm import LLMAdapter
from menhir.infrastructure.openai_calls import acreate_chat_completion
from menhir.infrastructure.providers import (
    OpenAIStyleChatBackend,
    ProviderConfig,
    ProviderKind,
    ProviderRuntimeDependencies,
)

pytestmark = [pytest.mark.unit]

BASE = "http://fake.invalid/v1"
DIM = 4


def _vec(text: str) -> list[float]:
    seed = sum(ord(c) for c in text)
    return [float((seed + i) % 7) / 7.0 for i in range(DIM + 2)]


class _Inner:
    """Stands in for OpenAIEmbedder: cuts to the configured dimension and counts calls."""

    def __init__(self) -> None:
        self.config = SimpleNamespace(embedding_model="em", embedding_dim=DIM, base_url=BASE)
        self.calls = 0
        self.fail = False

    async def create(self, input_data: Any) -> list[float]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("embed down")
        first = input_data if isinstance(input_data, str) else input_data[0]
        return _vec(first)[:DIM]

    async def create_batch(self, input_data_list: list[str]) -> list[list[float]]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("embed down")
        return [_vec(t)[:DIM] for t in input_data_list]


class _Cache:
    """Holds uncut vectors, as the real cache does; all-or-nothing like ``get_all``."""

    def __init__(self, texts: list[str]) -> None:
        self.vectors = {t: _vec(t) for t in texts}

    def get_all(self, texts: list[str], model: str = "") -> list[list[float]] | None:
        if all(t in self.vectors for t in texts):
            return [self.vectors[t] for t in texts]
        return None


class _Breaker:
    async def call(self, fn: Any, **_kw: Any) -> Any:
        return await fn()


def _guarded(inner: _Inner, cache: Any = None) -> BreakerGuardedEmbedder:
    return BreakerGuardedEmbedder(inner, cache=cache)


def _embed_digests(log: GraphitiRequestLog) -> tuple[Any, Any, Any]:
    s = log.summary()
    return s["embed_status"], s["embed_inputs_sha256"], s["embed_vectors_sha256"]


async def test_batching_does_not_change_the_embedding_digests() -> None:
    batched, single = GraphitiRequestLog(), GraphitiRequestLog()
    with capture_graphiti_requests(batched):
        await _guarded(_Inner()).create_batch(["a", "b"])
    with capture_graphiti_requests(single):
        guarded = _guarded(_Inner())
        await guarded.create("b")
        await guarded.create("a")
    assert _embed_digests(batched) == _embed_digests(single)
    assert batched.summary()["embed_status"] == LOG_COMPLETE
    assert batched.summary()["embed_count"] == 2
    different = GraphitiRequestLog()
    with capture_graphiti_requests(different):
        await _guarded(_Inner()).create_batch(["a", "c"])
    assert _embed_digests(different) != _embed_digests(batched)


async def test_a_cache_hit_and_a_miss_give_equal_digests() -> None:
    hit, miss = GraphitiRequestLog(), GraphitiRequestLog()
    cached_inner, network_inner = _Inner(), _Inner()
    with capture_graphiti_requests(hit):
        await _guarded(cached_inner, _Cache(["a", "b"])).create_batch(["a", "b"])
    with capture_graphiti_requests(miss):
        await _guarded(network_inner).create_batch(["a", "b"])
    assert cached_inner.calls == 0 and network_inner.calls == 1
    assert {row[4] for row in hit._embeds} == {"cache"}
    assert {row[4] for row in miss._embeds} == {"network"}
    # The cached vectors are cut to the embedder's dimension before they are hashed.
    assert _embed_digests(hit) == _embed_digests(miss)


async def test_no_bound_log_records_nothing_and_embeds_unchanged() -> None:
    assert await _guarded(_Inner()).create_batch(["a"]) == [_vec("a")[:DIM]]
    assert await _guarded(_Inner()).create("a") == _vec("a")[:DIM]


async def test_an_embed_failure_is_incomplete_unless_the_input_is_embedded_after() -> None:
    inner = _Inner()
    guarded = _guarded(inner)
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        inner.fail = True
        with pytest.raises(RuntimeError):
            await guarded.create_batch(["a"])
        assert log.summary()["embed_status"] == LOG_INCOMPLETE
        inner.fail = False
        await guarded.create_batch(["a"])
    assert log.summary()["embed_status"] == LOG_COMPLETE
    other = GraphitiRequestLog()
    with capture_graphiti_requests(other):
        inner.fail = True
        with pytest.raises(RuntimeError):
            await guarded.create_batch(["a"])
        inner.fail = False
        await guarded.create_batch(["b"])
    assert other.summary()["embed_status"] == LOG_INCOMPLETE


def _client(*, guarded: Any, ref: _Inner) -> GraphitiClient:
    client = GraphitiClient.__new__(GraphitiClient)
    breaker = _Breaker()
    client.client = SimpleNamespace(embedder=guarded)
    client.embedder_ref = ref
    client._embed_breaker = breaker
    if isinstance(guarded, BreakerGuardedEmbedder):
        guarded.breaker = breaker
    return client


async def test_embed_query_normal_path_records_exactly_one_entry() -> None:
    inner = _Inner()
    client = _client(guarded=_guarded(inner), ref=inner)
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        vector = await client.embed_query("q")
    assert vector == _vec("q")[:DIM] and inner.calls == 1
    assert log.summary()["embed_count"] == 1


async def test_embed_query_fallback_path_records_exactly_one_entry() -> None:
    inner = _Inner()
    client = _client(guarded=None, ref=inner)
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        await client.embed_query("q")
    assert inner.calls == 1
    assert log.summary()["embed_count"] == 1 and log.summary()["embed_status"] == LOG_COMPLETE


async def test_an_embedder_that_bypasses_the_choke_point_makes_embeds_incomplete() -> None:
    inner = _Inner()
    bypassing = _client(guarded=inner, ref=inner)  # Graphiti was handed the raw embedder
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        bypassing._note_embedder_bypass()
        await inner.create_batch(["a"])  # the stub embeds, nothing records it
    assert log.summary()["embed_status"] == LOG_INCOMPLETE
    assert log.summary()["embed_inputs_sha256"] is None

    guarded_log = GraphitiRequestLog()
    with capture_graphiti_requests(guarded_log):
        _client(guarded=_guarded(inner), ref=inner)._note_embedder_bypass()
    assert guarded_log.summary()["embed_status"] == LOG_COMPLETE


# --------------------------------------------------------------------------- chat attempts


def _provider() -> ProviderConfig:
    return ProviderConfig(
        kind=ProviderKind.LOCAL, base_url=BASE, api_key="k", chat_model="fake-model"
    )


def _backend(outcomes: list[Any]) -> tuple[OpenAIStyleChatBackend, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    async def create(**kwargs: Any) -> Any:
        sent.append(dict(kwargs))
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=outcome))])

    def factory(**_kw: Any) -> Any:
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    backend = OpenAIStyleChatBackend(
        provider=_provider(),
        settings=MemorySettings(),
        dependencies=ProviderRuntimeDependencies(openai_client_factory=factory),
    )
    return backend, sent


async def _ask(backend: OpenAIStyleChatBackend, user: str = "u") -> str:
    return await backend.create_chat_completion(
        system_prompt="s", user_prompt=user, operation="judge", max_tokens=16, temperature=0.0
    )


def _timeout() -> openai.APITimeoutError:
    return openai.APITimeoutError(request=httpx.Request("POST", BASE))


async def test_identical_chat_requests_record_ordinals_zero_and_one() -> None:
    backend, sent = _backend(["yes", "yes"])
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        await _ask(backend)
        await _ask(backend)
    digest = sent_request_digest(sent[0], BASE)
    assert log.attempts() == [(digest, 0, OUTCOME_OK), (digest, 1, OUTCOME_OK)]
    assert log.summary()["request_count"] == 2
    one = GraphitiRequestLog()
    backend, _ = _backend(["yes"])
    with capture_graphiti_requests(one):
        await _ask(backend)
    assert one.summary()["requests_sha256"] != log.summary()["requests_sha256"]


async def test_a_timeout_then_an_identical_resend_stays_complete() -> None:
    backend, _ = _backend([_timeout(), "yes"])
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        with pytest.raises(openai.APITimeoutError):
            await _ask(backend)
        assert log.summary()["status"] == LOG_INCOMPLETE  # nothing has answered it yet
        await _ask(backend)
    assert log.summary()["status"] == LOG_COMPLETE
    assert log.summary()["request_count"] == 1


async def test_a_timeout_then_a_different_request_is_incomplete() -> None:
    backend, _ = _backend([_timeout(), "yes"])
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        with pytest.raises(openai.APITimeoutError):
            await _ask(backend, "u")
        await _ask(backend, "different")
    assert log.summary()["status"] == LOG_INCOMPLETE


async def test_the_backend_without_a_bound_log_is_unchanged() -> None:
    backend, _ = _backend(["yes"])
    assert await _ask(backend) == "yes"
    assert active_request_log() is None


def _adapter(sent: list[dict[str, Any]], steps: list[str]) -> MenhirOpenAIGenericClient:
    """steps: per attempt, ``ok``, ``invalid`` (response, then a validation error) or ``timeout``."""
    client = MenhirOpenAIGenericClient.__new__(MenhirOpenAIGenericClient)
    client.structured_output_mode = "json_schema"
    client.max_tokens = 100
    client.model = "fp-model"
    client.temperature = 0.25

    async def transport(**kwargs: Any) -> Any:
        sent.append(dict(kwargs))
        return {"ok": 1}

    async def generate(messages: list[Any], *args: Any, **kwargs: Any) -> Any:
        request = {
            "model": "fp-model",
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "max_tokens": kwargs.get("max_tokens"),
        }
        result = await acreate_chat_completion(transport, request, base_url=BASE, label="g")
        step = steps.pop(0)
        if step == "invalid":
            raise ValueError("bad payload")
        if step == "timeout":
            raise _timeout()
        return result

    client._generate_response = generate  # type: ignore[method-assign]
    return client


async def test_a_parse_retry_records_both_attempts() -> None:
    sent: list[dict[str, Any]] = []
    client = _adapter(sent, ["invalid", "ok"])
    log = GraphitiRequestLog()
    msgs = [Message(role="system", content="sys"), Message(role="user", content="usr")]
    with capture_graphiti_requests(log):
        assert await client.generate_response(msgs, prompt_name="extract.edges") == {"ok": 1}
    assert len(sent) == 2
    attempts = log.attempts()
    assert [(o, out) for _, o, out in attempts] == [(0, OUTCOME_INVALID_RESPONSE), (0, OUTCOME_OK)]
    assert attempts[0][0] == sent_request_digest(sent[0], BASE)
    assert attempts[1][0] == sent_request_digest(sent[1], BASE)
    assert attempts[0][0] != attempts[1][0]  # the retry prompt carries the failure
    assert log.summary()["status"] == LOG_COMPLETE and log.summary()["request_count"] == 2


async def test_an_adapter_timeout_without_a_resend_is_incomplete() -> None:
    sent: list[dict[str, Any]] = []
    client = _adapter(sent, ["timeout"])
    log = GraphitiRequestLog()
    msgs = [Message(role="system", content="sys"), Message(role="user", content="usr")]
    with capture_graphiti_requests(log):
        with pytest.raises(openai.APITimeoutError):
            await client.generate_response(msgs, prompt_name="extract.nodes")
    assert log.summary()["status"] == LOG_INCOMPLETE


# --------------------------------------------------------------------------- job boundary


async def test_without_replay_capture_the_worker_binds_no_job_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Replay is bench-only for now: production keeps add_episode's own per-call log.
    from menhir.services import ingest_worker as iw
    from tests.test_assistant_turn_store_only import _claim, _run, _recorder

    monkeypatch.delenv("MENHIR_GRAPHITI_REPLAY_CAPTURE", raising=False)
    seen: dict[str, Any] = {}
    rec = SimpleNamespace(order=[])
    monkeypatch.setattr(iw, "EnrichmentContext", lambda **kw: SimpleNamespace(**kw))
    for attr, name, result in (
        ("embed_episode_content", "embed", None), ("finalize_from_link", "reconcile", False),
        ("run_preflight_rejection", "preflight", False), ("handle_enrichment_failure", "failure", None),
    ):
        monkeypatch.setattr(iw, attr, _recorder(rec, name, result))

    async def fake_extraction(ctx: Any, *, finalize_under_gate: bool) -> None:
        seen["log"] = active_request_log()

    monkeypatch.setattr(iw, "run_graphiti_extraction", fake_extraction)
    await _run(_claim(turn_role="user"), policy=True)
    assert "log" in seen and seen["log"] is None


async def test_the_worker_binds_one_log_for_the_job_and_it_records_a_post_publish_llm_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from menhir.services import ingest_worker as iw

    monkeypatch.setenv("MENHIR_GRAPHITI_REPLAY_CAPTURE", "true")
    from tests.test_assistant_turn_store_only import _claim, _run, _recorder

    backend, sent = _backend(["1. Alice knows Bob"])
    llm = LLMAdapter(
        base_url=BASE, api_key="k", chat_model="fake-model", embed_model="e", backend=backend
    )
    seen: dict[str, Any] = {}
    rec = SimpleNamespace(order=[])
    monkeypatch.setattr(iw, "EnrichmentContext", lambda **kw: SimpleNamespace(**kw))
    for attr, name, result in (
        ("embed_episode_content", "embed", None), ("finalize_from_link", "reconcile", False),
        ("run_preflight_rejection", "preflight", False), ("handle_enrichment_failure", "failure", None),
    ):
        monkeypatch.setattr(iw, attr, _recorder(rec, name, result))

    async def fake_extraction(ctx: Any, *, finalize_under_gate: bool) -> None:
        # What stamp_and_finalize does after the publish: fact repair through llm.py.
        seen["log"] = active_request_log()
        await llm.repair_edge_facts(
            "episode text", [{"source": "Alice", "target": "Bob", "relation": "KNOWS"}]
        )

    monkeypatch.setattr(iw, "run_graphiti_extraction", fake_extraction)
    assert active_request_log() is None
    await _run(_claim(turn_role="user"), policy=True)
    assert active_request_log() is None
    log = seen["log"]
    assert isinstance(log, GraphitiRequestLog)
    assert log._entries == [("edge_fact_repair", "fake-model", sent_request_digest(sent[0], BASE))]
    assert log.summary()["status"] == LOG_COMPLETE
