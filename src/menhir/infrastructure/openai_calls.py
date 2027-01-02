"""The one way to call OpenAI-compatible chat and embeddings: request shaping plus 429 backoff.

- Shaping is the model profile's (``apply_openai_request_policy``): reasoning models get
  ``max_completion_tokens`` and no ``temperature``, and the opt-in ``MENHIR_OPENAI_SERVICE_TIER``
  (e.g. ``flex``) is added on the OpenAI endpoint with Flex's longer per-request timeout.
- Backoff retries throttling 429s only (``openai_rate_limit``).

``acreate_chat_completion`` / ``create_chat_completion`` do both for code that builds a request;
``create_embedding`` / ``acreate_embedding`` add backoff to an embeddings call (no shaping
applies to embeddings).
``ResilientChatClient`` wraps a client so its ``chat.completions.create`` does the same, for
code that only accepts a client (Graphiti's reranker). Run the enclosing operation under
``await_with_backoff_aware_timeout`` so backoff sleeps don't count against its deadline.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from menhir.infrastructure.graphiti_request_log import note_sent_request, note_sent_response
from menhir.infrastructure.graphiti_replay_serving import (
    begin_chat,
    charge_embedding_request,
    received_answer,
    release_paid_chat,
    settle_paid_chat,
    trip_network,
)
from menhir.infrastructure.openai_rate_limit import (
    acall_with_rate_limit_backoff,
    await_with_backoff_aware_timeout,
    call_with_rate_limit_backoff,
)
from menhir.infrastructure.openai_request_policy import apply_openai_request_policy
from menhir.infrastructure.send_guard import acheck_send, check_send

__all__ = [
    "ResilientChatClient",
    "acreate_chat_completion",
    "acreate_embedding",
    "await_with_backoff_aware_timeout",
    "create_chat_completion",
    "create_embedding",
]


def _shaped(request: Mapping[str, Any], base_url: Any, shape: bool) -> dict[str, Any]:
    if shape:
        return apply_openai_request_policy(dict(request), base_url=base_url)
    return dict(request)


async def acreate_chat_completion(
    create: Callable[..., Awaitable[Any]],
    request: Mapping[str, Any],
    *,
    base_url: Any,
    label: str,
    shape: bool = True,
    sleep: Callable[[float], Awaitable[Any]] | None = None,
    on_send: Callable[[], Awaitable[None]] | None = None,
) -> Any:
    """Shape ``request`` for its model and endpoint, then ``create(**request)`` with 429 backoff.

    ``on_send`` runs once, only when a provider call is about to be made (never for an answer
    served from replay), so a caller can announce usage for paid calls alone. It runs inside the
    guarded section: if it raises, a migrate reservation is released.
    """
    kwargs = _shaped(request, base_url, shape)
    note_sent_request(kwargs, base_url)  # fingerprint evidence (#469); a no-op unless captured
    served, paid = begin_chat(kwargs, base_url)  # (None, None) unless a replay context is bound
    if served is not None:
        note_sent_response(served)
        return served
    try:
        if on_send is not None:
            await acheck_send()  # a refused call is not announced
            await on_send()
        response = await acall_with_rate_limit_backoff(
            lambda: create(**kwargs), label=label, sleep=sleep
        )
    except BaseException as exc:
        answer = received_answer(exc)
        if answer is not None:  # cancelled after the answer arrived: keep what was paid for
            settle_paid_chat(paid, answer)
        else:
            release_paid_chat(paid, exc)  # migrate only: free the reservation, note the failure
        raise
    settle_paid_chat(paid, response)  # migrate only: settle the cost, persist the answer
    note_sent_response(response)  # the raw completion, kept only by a retaining log
    return response


def create_chat_completion(
    create: Callable[..., Any],
    request: Mapping[str, Any],
    *,
    base_url: Any,
    label: str,
    shape: bool = True,
    on_send: Callable[[], None] | None = None,
) -> Any:
    """Sync ``acreate_chat_completion``."""
    kwargs = _shaped(request, base_url, shape)
    note_sent_request(kwargs, base_url)
    served, paid = begin_chat(kwargs, base_url)
    if served is not None:
        note_sent_response(served)
        return served
    try:
        if on_send is not None:
            check_send()  # a refused call is not announced
            on_send()
        response = call_with_rate_limit_backoff(lambda: create(**kwargs), label=label)
    except BaseException as exc:
        release_paid_chat(paid, exc)
        raise
    settle_paid_chat(paid, response)
    note_sent_response(response)
    return response


def create_embedding(
    create: Callable[..., Any], request: Mapping[str, Any], *, label: str
) -> Any:
    """``create(**request)`` for an embeddings endpoint, with 429 backoff."""
    kwargs = dict(request)
    trip_network("embeddings")
    charge_embedding_request(kwargs)  # migrate only: charged against the cap before it is sent
    return call_with_rate_limit_backoff(lambda: create(**kwargs), label=label)


async def acreate_embedding(
    create: Callable[..., Awaitable[Any]], request: Mapping[str, Any], *, label: str
) -> Any:
    """Async ``create_embedding``."""
    kwargs = dict(request)
    trip_network("embeddings")
    charge_embedding_request(kwargs)
    return await acall_with_rate_limit_backoff(lambda: create(**kwargs), label=label)


class ResilientChatClient:
    """Wraps a client so ``chat.completions.create`` gets 429 backoff, and shaping if asked.

    ``shape=False`` passes requests through unchanged (the reranker relies on ``logprobs`` and
    ``max_tokens=1``). Every other attribute is the inner client's.
    """

    def __init__(
        self, inner: Any, *, label: str, base_url: Any = None, shape: bool = False
    ) -> None:
        self._inner = inner
        self._label = label
        self._base_url = base_url
        self._shape = shape

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @property
    def chat(self) -> Any:
        return _ResilientChat(self._inner.chat, self)


class _ResilientChat:
    def __init__(self, inner: Any, owner: ResilientChatClient) -> None:
        self._inner = inner
        self._owner = owner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @property
    def completions(self) -> Any:
        return _ResilientCompletions(self._inner.completions, self._owner)


class _ResilientCompletions:
    def __init__(self, inner: Any, owner: ResilientChatClient) -> None:
        self._inner = inner
        self._owner = owner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def create(self, **kwargs: Any) -> Any:
        owner = self._owner
        return await acreate_chat_completion(
            self._inner.create,
            kwargs,
            base_url=owner._base_url,
            label=owner._label,
            shape=owner._shape,
        )
