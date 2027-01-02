"""One send guard: no attempt sends a memory's text once an erase covering it has started.

Every test asserts the request function was NOT called for the refused attempt.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Mapping
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import openai
import pytest
from graphiti_core.prompts.models import Message

from menhir.infrastructure import observability, send_guard
from menhir.infrastructure.circuit_breaker import CircuitBreaker, CircuitState
from menhir.infrastructure.graphiti_llm_adapter import MenhirOpenAIGenericClient
from menhir.infrastructure.llm import LLMAdapter
from menhir.infrastructure.openai_rate_limit import (
    acall_with_rate_limit_backoff,
    call_with_rate_limit_backoff,
)
from menhir.infrastructure.providers import ProviderRuntimeDependencies
from menhir.infrastructure.send_guard import (
    LlmUsageControlSignal,
    SendRefused,
    acheck_send,
    bind_send_guard,
    check_send,
    epochs_unchanged_guard,
    ids_readable_guard,
)

pytestmark = pytest.mark.unit

_REQ = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
_NO_LANGFUSE = SimpleNamespace(
    langfuse_host=None, langfuse_public_key=None, langfuse_secret_key=None
)


def _rate_limit() -> openai.RateLimitError:
    response = httpx.Response(429, headers={"retry-after-ms": "1"}, request=_REQ)
    return openai.RateLimitError("429", response=response, body={"code": "rate_limit_exceeded"})


def _refusing(reason: str = "erase_in_progress") -> Callable[[], None]:
    def guard() -> None:
        raise SendRefused(reason)

    return guard


def _refuse_once_sent(sent: list[int]) -> Callable[[], None]:
    """Refuse anything after the first attempt: the guard on the retry only."""

    def guard() -> None:
        if sent:
            raise SendRefused("erase_in_progress")

    return guard


# ---------------------------------------------------------------------------
# The refusal itself, and the two guards built on it
# ---------------------------------------------------------------------------


def test_a_refusal_names_only_its_reason() -> None:
    refused = SendRefused("erase_in_progress")

    assert isinstance(refused, LlmUsageControlSignal)
    assert refused.reason == "erase_in_progress"
    assert str(refused) == "send refused: erase_in_progress"


def test_observability_reexports_the_same_signal() -> None:
    assert observability.LlmUsageControlSignal is send_guard.LlmUsageControlSignal


def test_ids_readable_guard_refuses_a_covered_id() -> None:
    seen: list[tuple[list[str], Mapping[str, int] | None]] = []

    def readable_ids(ids: list[str], *, since: Mapping[str, int] | None) -> set[str]:
        seen.append((list(ids), since))
        return {"a"}

    guard = ids_readable_guard(readable_ids, ["a", "b"], since={"ns": 1})

    with pytest.raises(SendRefused) as exc_info:
        guard()

    assert exc_info.value.reason == "erase_in_progress"
    assert seen == [(["a", "b"], {"ns": 1})]


def test_ids_readable_guard_checks_only_the_non_empty_ids() -> None:
    asked: list[list[str]] = []

    def readable_ids(ids: list[str], *, since: Mapping[str, int] | None) -> set[str]:
        asked.append(ids)
        return set(ids)

    ids_readable_guard(readable_ids, ["", "a"], since=None)()
    ids_readable_guard(readable_ids, [], since=None)()

    assert asked == [["a"]]


def test_epochs_unchanged_guard_refuses_once_a_namespace_moves() -> None:
    epochs = {"ns": 4}
    guard = epochs_unchanged_guard(lambda: dict(epochs), {"ns": 4, "other": 0})

    guard()  # unchanged, and a namespace with no fence counts as epoch 0

    epochs["ns"] = 5
    with pytest.raises(SendRefused) as exc_info:
        guard()

    assert exc_info.value.reason == "erase_in_progress"


# ---------------------------------------------------------------------------
# First attempt, sync and async
# ---------------------------------------------------------------------------


def test_sync_first_attempt_is_refused() -> None:
    sent: list[int] = []
    sleeps: list[float] = []

    def send() -> str:
        sent.append(1)
        return "ok"

    with bind_send_guard(_refusing()), pytest.raises(SendRefused):
        call_with_rate_limit_backoff(send, label="t", sleep=sleeps.append)

    assert sent == []
    assert sleeps == []


@pytest.mark.asyncio
async def test_async_first_attempt_is_refused() -> None:
    sent: list[int] = []

    async def send() -> str:
        sent.append(1)
        return "ok"

    with bind_send_guard(_refusing()), pytest.raises(SendRefused):
        await acall_with_rate_limit_backoff(send, label="t")

    assert sent == []


# ---------------------------------------------------------------------------
# A 429 backoff retry is checked again
# ---------------------------------------------------------------------------


def test_sync_429_retry_is_refused() -> None:
    sent: list[int] = []

    def send() -> str:
        sent.append(1)
        raise _rate_limit()

    with bind_send_guard(_refuse_once_sent(sent)), pytest.raises(SendRefused):
        call_with_rate_limit_backoff(send, label="t", sleep=lambda _seconds: None)

    assert len(sent) == 1


@pytest.mark.asyncio
async def test_async_429_retry_is_refused() -> None:
    sent: list[int] = []
    sleeps: list[float] = []

    async def send() -> str:
        sent.append(1)
        raise _rate_limit()

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    with bind_send_guard(_refuse_once_sent(sent)), pytest.raises(SendRefused):
        await acall_with_rate_limit_backoff(send, label="t", sleep=sleep)

    assert len(sent) == 1
    assert len(sleeps) == 1


# ---------------------------------------------------------------------------
# A resend the SDK makes itself (5xx) is checked too
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sdk_internal_resend_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        return httpx.Response(
            500, json={"error": {}}, headers={"x-should-retry": "true", "retry-after-ms": "1"}
        )

    monkeypatch.setattr(
        observability,
        "_build_http_client",
        lambda base_url: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    client = observability.build_async_openai_client(
        base_url="https://api.example.test/v1", api_key="k", settings=_NO_LANGFUSE
    )

    with bind_send_guard(_refuse_once_sent(sent)), pytest.raises(SendRefused):
        await client.chat.completions.create(model="m", messages=[])

    assert len(sent) == 1


# ---------------------------------------------------------------------------
# A failing check fails closed
# ---------------------------------------------------------------------------


def test_a_failing_check_refuses_as_send_check_failed() -> None:
    sent: list[int] = []

    def broken() -> None:
        raise RuntimeError("database unavailable")

    def send() -> str:
        sent.append(1)
        return "ok"

    with bind_send_guard(broken), pytest.raises(SendRefused) as exc_info:
        call_with_rate_limit_backoff(send, label="t")

    assert exc_info.value.reason == "send_check_failed"
    assert isinstance(exc_info.value.__cause__, RuntimeError)
    assert sent == []


# ---------------------------------------------------------------------------
# Binds, nesting, and the unguarded case
# ---------------------------------------------------------------------------


def test_nested_binds_run_both_guards_outer_first() -> None:
    ran: list[str] = []

    def outer() -> None:
        ran.append("outer")

    def inner() -> None:
        ran.append("inner")
        raise SendRefused("erase_in_progress")

    with bind_send_guard(outer), bind_send_guard(inner), pytest.raises(SendRefused):
        check_send()

    assert ran == ["outer", "inner"]
    check_send()  # the binds are gone again


def test_no_guard_bound_leaves_the_check_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_hop(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no thread hop without a bound guard")

    monkeypatch.setattr(send_guard.asyncio, "to_thread", no_hop)

    check_send()
    asyncio.run(acheck_send())


@pytest.mark.asyncio
async def test_acheck_send_runs_the_guard_off_the_loop() -> None:
    threads: list[int] = []

    def guard() -> None:
        threads.append(threading.get_ident())

    with bind_send_guard(guard):
        await acheck_send()

    assert threads and threads[0] != threading.get_ident()


@pytest.mark.asyncio
async def test_an_unguarded_send_is_unchanged() -> None:
    async def send() -> str:
        return "ok"

    assert await acall_with_rate_limit_backoff(send, label="t") == "ok"


# ---------------------------------------------------------------------------
# The circuit breaker counts no failure for a refusal
# ---------------------------------------------------------------------------


async def _failing() -> str:
    raise asyncio.TimeoutError("upstream timed out")


async def _succeed() -> str:
    return "ok"


@pytest.mark.asyncio
async def test_a_refusal_counts_no_failure_and_keeps_the_breaker_closed() -> None:
    breaker = CircuitBreaker(name="guard", failure_threshold=3, cooldown_seconds=30.0)
    for _ in range(2):
        with pytest.raises(asyncio.TimeoutError):
            await breaker.call(_failing)

    async def probe_send() -> str:
        await acheck_send()
        return "ok"

    with bind_send_guard(_refusing()), pytest.raises(SendRefused):
        await breaker.call(probe_send)

    assert breaker._failures == 2
    assert breaker._state == CircuitState.CLOSED


@pytest.mark.asyncio
async def test_a_refused_half_open_probe_admits_the_next_probe() -> None:
    breaker = CircuitBreaker(name="guard", failure_threshold=2, cooldown_seconds=0.0)
    for _ in range(2):
        with pytest.raises(asyncio.TimeoutError):
            await breaker.call(_failing)
    assert breaker._state == CircuitState.OPEN

    async def probe_send() -> str:
        await acheck_send()
        return "ok"

    with bind_send_guard(_refusing()), pytest.raises(SendRefused):
        await breaker.call(probe_send)

    assert breaker._state == CircuitState.HALF_OPEN
    assert breaker._probe_in_flight is False

    assert await breaker.call(_succeed) == "ok"
    assert breaker._state == CircuitState.CLOSED


# ---------------------------------------------------------------------------
# The outer retry loops leave at once
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_text_sends_once_when_the_retry_is_refused() -> None:
    sent: list[int] = []

    class _Backend:
        async def create_chat_completion(self, **_: Any) -> str:
            async def send() -> str:
                sent.append(1)
                raise openai.InternalServerError(
                    "503", response=httpx.Response(503, request=_REQ), body=None
                )

            return await acall_with_rate_limit_backoff(send, label="t")

    async def no_sleep(_seconds: float) -> None:
        return None

    adapter = LLMAdapter(
        base_url="http://fake.invalid/v1",
        api_key="k",
        chat_model="m",
        embed_model="e",
        backend=_Backend(),
        dependencies=ProviderRuntimeDependencies(retry_sleep=no_sleep),
    )

    with bind_send_guard(_refuse_once_sent(sent)), pytest.raises(SendRefused):
        await adapter.compress_content("some memory content")

    assert len(sent) == 1


@pytest.mark.asyncio
async def test_generate_response_sends_once_when_the_retry_is_refused() -> None:
    sent: list[int] = []
    client = MagicMock(spec=MenhirOpenAIGenericClient)
    client.max_tokens = 4096
    client.model = "gpt-4o-mini"
    client.generate_response = MenhirOpenAIGenericClient.generate_response.__get__(client)

    async def fake_generate(*args: Any, **kwargs: Any) -> dict[str, Any]:
        await acheck_send()
        sent.append(1)
        raise ValueError(
            "Your response was not valid JSON (Expecting value: line 1 column 1 (char 0))."
        )

    client._generate_response = AsyncMock(side_effect=fake_generate)
    messages = [Message(role="system", content="s"), Message(role="user", content="u")]

    with bind_send_guard(_refuse_once_sent(sent)), pytest.raises(SendRefused):
        await client.generate_response(messages)

    assert len(sent) == 1
    assert client._generate_response.await_count == 2
