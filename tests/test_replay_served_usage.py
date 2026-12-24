"""#469: a usage row (and a report-only budget charge) exists only for a call the provider received.

An answer served from replay costs nothing. `OpenAIStyleChatBackend` used to announce the call
before `begin_chat` decided whether to serve it, so a rebuild's served `identity_judgment` calls
were recorded with their recorded token counts and read as paid spend.
"""

from __future__ import annotations

from typing import Any

import pytest
from openai.types.chat import ChatCompletion

from menhir.infrastructure import providers as prov
from menhir.infrastructure.graphiti_replay_serving import (
    MODE_MIGRATE,
    MODE_VERIFY,
    MigrationBudget,
    ReplayContext,
    ReplayMiss,
    bound_replay_context,
)
from menhir.infrastructure.graphiti_request_log import sent_request_digest
from menhir.infrastructure.observability import (
    LLMUsageEvent,
    reset_llm_usage_callback,
    set_llm_usage_callback,
)
from menhir.infrastructure.openai_request_policy import apply_openai_request_policy

pytestmark = [pytest.mark.unit]

BASE = "https://api.openai.com/v1"
MODEL = "gpt-6-luna"
USAGE = {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100}


def _completion(text: str, usage: dict[str, Any] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "c1", "object": "chat.completion", "created": 1, "model": MODEL,
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": text}}],
    }
    if usage is not None:
        body["usage"] = usage
    return body


class _Completions:
    def __init__(self, response: dict[str, Any] | None = None, error: BaseException | None = None):
        self.calls = 0
        self.response = response
        self.error = error

    async def create(self, **kwargs: Any) -> Any:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return ChatCompletion.model_validate(self.response)


def _backend(completions: _Completions) -> prov.OpenAIStyleChatBackend:
    def factory(**kwargs: Any) -> Any:
        chat = type("_Chat", (), {"completions": completions})()
        return type("_Client", (), {"chat": chat})()

    return prov.OpenAIStyleChatBackend(
        provider=prov.ProviderConfig(
            kind=prov.ProviderKind.OPENAI,
            base_url=BASE,
            api_key="k",
            chat_model=MODEL,
            embed_model="fake-embed",
        ),
        settings=None,  # type: ignore[arg-type]
        dependencies=prov.ProviderRuntimeDependencies(openai_client_factory=factory),
    )


async def _judge(backend: prov.OpenAIStyleChatBackend) -> str:
    return await backend.create_chat_completion(
        system_prompt="s", user_prompt="u", operation="identity_judgment",
        max_tokens=16, temperature=0.0,
    )


def _digest() -> str:
    request = {
        "model": MODEL,
        "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
        "max_tokens": 16,
        "temperature": 0.0,
    }
    return sent_request_digest(apply_openai_request_policy(dict(request), base_url=BASE), BASE)


@pytest.fixture
def events():
    seen: list[LLMUsageEvent] = []
    token = set_llm_usage_callback(seen.append)
    yield seen
    reset_llm_usage_callback(token)


def _migrate(**kw: Any) -> ReplayContext:
    kw.setdefault("paid_sink", lambda *row: None)
    return ReplayContext(mode=MODE_MIGRATE, budget=MigrationBudget(cap_usd=1.0), **kw)


@pytest.mark.asyncio
async def test_a_served_answer_writes_no_usage_row_and_charges_no_budget(events) -> None:
    ctx = _migrate()
    ctx.attempts[(_digest(), 0)] = ("ok", _completion("served", USAGE))
    completions = _Completions()
    with bound_replay_context(ctx):
        assert await _judge(_backend(completions)) == "served"
    assert completions.calls == 0
    assert events == []  # no started/completed row, so the report-only callback saw nothing
    assert ctx.budget.spent_usd == 0 and ctx.paid_chat_calls == 0


@pytest.mark.asyncio
async def test_a_migrate_miss_is_paid_with_one_usage_row_and_settles_migrate_spend(events) -> None:
    kept: list[tuple[Any, ...]] = []
    ctx = _migrate(paid_sink=lambda *row: kept.append(row))
    completions = _Completions(_completion("paid", USAGE))
    with bound_replay_context(ctx):
        assert await _judge(_backend(completions)) == "paid"
    assert completions.calls == 1
    assert [e.phase for e in events] == ["started", "completed"]
    assert events[-1].input_tokens == 1000 and events[-1].output_tokens == 100
    assert ctx.budget.spent_usd > 0 and ctx.paid_chat_calls == 1
    assert len(kept) == 1  # the graphiti_migrate_spend row's source: one persisted paid answer


@pytest.mark.asyncio
async def test_no_replay_context_writes_one_usage_row(events) -> None:
    completions = _Completions(_completion("live", USAGE))
    assert await _judge(_backend(completions)) == "live"
    assert completions.calls == 1
    assert [e.phase for e in events] == ["started", "completed"]
    assert events[-1].total_tokens == 1100


@pytest.mark.asyncio
async def test_a_failed_paid_call_still_leaves_a_started_and_failed_row(events) -> None:
    ctx = _migrate()
    with bound_replay_context(ctx), pytest.raises(RuntimeError):
        await _judge(_backend(_Completions(error=RuntimeError("down"))))
    assert [e.phase for e in events] == ["started", "failed"]
    assert ctx.budget.reserved_usd == 0


@pytest.mark.asyncio
async def test_a_verify_miss_makes_no_call_and_leaves_no_dangling_started_row(events) -> None:
    ctx = ReplayContext(mode=MODE_VERIFY)
    completions = _Completions()
    with bound_replay_context(ctx), pytest.raises(ReplayMiss):
        await _judge(_backend(completions))
    assert completions.calls == 0
    assert events == []


@pytest.mark.asyncio
async def test_on_send_runs_only_when_a_call_is_sent() -> None:
    from menhir.infrastructure.openai_calls import acreate_chat_completion

    sent: list[int] = []

    async def on_send() -> None:
        sent.append(1)

    request = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}
    digest = sent_request_digest(request, BASE)
    ctx = _migrate()
    ctx.attempts[(digest, 0)] = ("ok", _completion("held"))
    completions = _Completions(_completion("paid", USAGE))
    with bound_replay_context(ctx):
        for _ in range(2):  # ordinal 0 is served; ordinal 1 is a miss and is paid
            await acreate_chat_completion(
                completions.create, request, base_url=BASE, label="t", shape=False,
                on_send=on_send,
            )
    assert completions.calls == 1 and sent == [1]


# --------------------------------------------------------------------------- sync_chat seam

SYNC_BASE = "http://localhost:1234/v1"


class _SyncCompletions:
    def __init__(self) -> None:
        self.calls = 0

    def create(self, **kwargs: Any) -> Any:
        self.calls += 1
        return ChatCompletion.model_validate(_completion("live", USAGE))


def _sync_chat(monkeypatch: pytest.MonkeyPatch, completions: _SyncCompletions) -> Any:
    import openai

    from menhir.config import MemorySettings
    from menhir.infrastructure import sync_llm

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            self.chat = type("_Chat", (), {"completions": completions})()

    monkeypatch.setenv("MENHIR_CHAT_PROVIDER", "local")
    monkeypatch.setenv("MENHIR_LOCAL_LLM_BASE_URL", SYNC_BASE)
    monkeypatch.setenv("MENHIR_LOCAL_LLM_API_KEY", "test-key")
    monkeypatch.setenv("MENHIR_LOCAL_LLM_CHAT_MODEL", "test-model")
    monkeypatch.setattr(openai, "OpenAI", _Client)
    chat = sync_llm.make_sync_chat(MemorySettings.from_env())
    assert chat is not None
    return chat


def test_a_served_sync_chat_writes_no_usage_row_and_charges_no_budget(
    monkeypatch: pytest.MonkeyPatch, events
) -> None:
    completions = _SyncCompletions()
    chat = _sync_chat(monkeypatch, completions)
    from menhir.config import MemorySettings

    cfg = prov.ProviderConfig.for_chat(MemorySettings.from_env())
    request = {
        "model": cfg.chat_model,
        "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
        "temperature": 0.7,
        "max_tokens": 512,
    }
    digest = sent_request_digest(
        apply_openai_request_policy(dict(request), base_url=cfg.base_url), cfg.base_url
    )
    ctx = _migrate()
    ctx.attempts[(digest, 0)] = ("ok", _completion("served", USAGE))
    with bound_replay_context(ctx):
        assert chat("s", "u") == "served"
    assert completions.calls == 0
    assert events == []
    assert ctx.budget.spent_usd == 0 and ctx.paid_chat_calls == 0


def test_a_sync_chat_with_no_replay_context_writes_one_usage_row(
    monkeypatch: pytest.MonkeyPatch, events
) -> None:
    completions = _SyncCompletions()
    chat = _sync_chat(monkeypatch, completions)
    assert chat("s", "u") == "live"
    assert completions.calls == 1
    assert [e.phase for e in events] == ["started", "completed"]
    assert events[-1].total_tokens == 1100
