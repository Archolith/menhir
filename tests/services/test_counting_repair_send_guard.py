"""Send-guard tests for counting decide sends and edge-fact repair.

The fakes send through the real rate-limit wrappers; a 429 once, while the counting fence or the
episode's readability flips between attempts. A retry must be refused before sending again, and a
counting fence refusal must reach the caller as the same exception its up-front check raises.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest

from menhir.infrastructure.graphiti_helpers import SYNTHETIC_FACT_PREFIX
from menhir.infrastructure.openai_rate_limit import (
    acall_with_rate_limit_backoff,
    call_with_rate_limit_backoff,
)
from menhir.infrastructure.publish_fence import CopyFenced, FenceLost
from menhir.infrastructure.turn_evidence_repository import CountingFenceLost
from menhir.services import enrichment_steps
from menhir.services.counting_consolidation_decide import (
    _decide_and_rebuild,
    _key_vectors,
)

pytestmark = pytest.mark.unit

_REQ = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")


def _rate_limit() -> openai.RateLimitError:
    response = httpx.Response(429, headers={"retry-after-ms": "0"}, request=_REQ)
    return openai.RateLimitError("429", response=response, body={"code": "rate_limit_exceeded"})


def _no_sleep(_seconds: float) -> None:
    return None


async def _no_async_sleep(_seconds: float) -> None:
    return None


class _Fence:
    """The counting fence check; armed mid-attempt it raises the configured refusal."""

    def __init__(self, error: Callable[[], Exception]) -> None:
        self._error = error
        self.armed = False

    def check(self) -> None:
        if self.armed:
            raise self._error()


class _Embed:
    """Counting embedder: first attempt flips the fence and raises 429, retry must not send."""

    def __init__(self, fence: _Fence) -> None:
        self._fence = fence
        self.attempts: list[str] = []

    def __call__(self, text: str) -> list[float]:
        def send() -> list[float]:
            self.attempts.append(text)
            self._fence.armed = True
            raise _rate_limit()

        return call_with_rate_limit_backoff(send, label="test.count.embed", sleep=_no_sleep)


class _CountingLlm:
    """Counting model: first attempt flips the fence and raises 429, retry must not send."""

    def __init__(self, fence: _Fence) -> None:
        self._fence = fence
        self.calls = 0
        self.attempts: list[str] = []

    def __call__(self, _system: str, user: str) -> str:
        def send() -> str:
            self.attempts.append(user)
            self._fence.armed = True
            raise _rate_limit()

        return call_with_rate_limit_backoff(send, label="test.count.llm", sleep=_no_sleep)


def _row(aid: str, **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "assertion_id": aid,
        "subject_uuid": "s1",
        "value_kind": "count",
        "attribute": "model_kit_count",
        "count_object": "model kit",
        "count_action": "built",
        "count_item": "kit",
        "stated_span": "I built the model kit",
        "valid_at": "2026-07-03T00:00:00+00:00",
        "episode_uuid": f"ep-{aid}",
        "count_status": "",
    }
    row.update(over)
    return row


def _pool() -> list[dict[str, Any]]:
    return [_row("p1", count_status="counted", probe_ids=["c1"])]


class _DecideGraph:
    def related_counted_occurrences(self, _ns: str, _probes: list[Any], *, limit: int) -> list:
        return _pool()


def _expected_refusal(error: Callable[[], Exception]) -> type[BaseException]:
    """The exception type the up-front ``before_send`` check raises once the fence flips."""
    fence = _Fence(error)
    fence.armed = True
    with pytest.raises(Exception) as caught:
        fence.check()
    return type(caught.value)


@pytest.mark.parametrize(
    "error",
    [lambda: CopyFenced("epoch_moved"), lambda: CountingFenceLost("counting claim lost")],
    ids=["erase", "counting-fence"],
)
def test_counting_embed_retry_is_refused_and_fence_error_reaches_the_caller(
    error: Callable[[], Exception],
) -> None:
    fence = _Fence(error)
    embed = _Embed(fence)
    ctx = SimpleNamespace(embed=embed, embed_version="v1", before_send=fence.check)

    with pytest.raises(Exception) as caught:
        _key_vectors(ctx, [_row("c1")])

    assert type(caught.value) is _expected_refusal(error)
    assert len(embed.attempts) == 1


@pytest.mark.parametrize(
    "error",
    [lambda: CopyFenced("epoch_moved"), lambda: CountingFenceLost("counting claim lost")],
    ids=["erase", "counting-fence"],
)
def test_counting_llm_retry_is_refused_and_fence_error_reaches_the_caller(
    error: Callable[[], Exception],
) -> None:
    fence = _Fence(error)
    llm = _CountingLlm(fence)
    ctx = SimpleNamespace(
        namespace="ns",
        graph=_DecideGraph(),
        embed=None,
        embed_version=None,
        call_budget=None,
        llm=llm,
        before_send=fence.check,
    )

    with pytest.raises(Exception) as caught:
        _decide_and_rebuild(ctx, [_row("c1")])

    assert type(caught.value) is _expected_refusal(error)
    assert len(llm.attempts) == 1


class _RepairGraph:
    def __init__(self) -> None:
        self.covered: set[str] = set()
        self.updates: list[dict[str, Any]] = []

    def readable_ids(self, ids: list[str], *, since: Any) -> set[str]:
        return set(ids) - self.covered

    @property
    def backend(self) -> _RepairGraph:
        return self

    def check_publish_fence(self, _claim: Any, _gate: Any) -> None:
        if self.covered:
            raise FenceLost("erased")

    def update_edge_facts(self, updates: list[dict[str, Any]], **_fence: Any) -> None:
        self.updates.append(*updates) if len(updates) == 1 else self.updates.extend(updates)


class _RepairLlm:
    """Repair model: first attempt covers the episode and raises 429, retry must not send."""

    def __init__(self, graph: _RepairGraph) -> None:
        self._graph = graph
        self.attempts: list[str] = []

    async def repair_edge_facts(self, content: str, stubs: list[Any]) -> list[str]:
        async def send() -> list[str]:
            self.attempts.append(content)
            self._graph.covered.add("ep-1")
            raise _rate_limit()

        return await acall_with_rate_limit_backoff(
            send, label="test.repair", sleep=_no_async_sleep
        )


def test_repair_retry_is_refused_and_leaves_the_edges_for_the_next_attempt() -> None:
    """The lost claim must reach the worker; a fallback write would end the repair for good."""
    import asyncio

    graph = _RepairGraph()
    llm = _RepairLlm(graph)
    ctx = SimpleNamespace(
        episode_uuid="ep-1", llm=llm, graph_adapter=graph, claim_fence=object(), gate_fence=None
    )
    edge = SimpleNamespace(uuid="e1", name="a -> b", fact=f"{SYNTHETIC_FACT_PREFIX}a b")

    with pytest.raises(FenceLost):
        asyncio.run(enrichment_steps._repair_synthetic_edge_facts(ctx, [edge], "episode text"))

    assert len(llm.attempts) == 1 and graph.updates == []
