"""A refused similarity count is an erase, not a node with no neighbours.

The count path is shaped like the real one: its embed goes through the real 429 backoff wrapper,
which runs the bound send guard before every attempt. A throttle that lands while an erase
begins must end the count with a refusal -- one attempt only -- and the node must take the path
its caller takes for a covered node, while the rest of the batch goes on.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest

from menhir.infrastructure import graphiti_client_search
from menhir.infrastructure.graphiti_client_search import SearchMixin
from menhir.infrastructure.openai_rate_limit import acall_with_rate_limit_backoff
from menhir.infrastructure.send_guard import (
    SendRefused,
    bind_send_guard,
    ids_readable_guard,
)
from menhir.services.lifecycle_service import LifecycleService
from tests.test_decay_erasure_interleaving import _candidate, _decay_setup
from tests.test_erase_in_progress_interleaving import _session_entity
from tests.test_erase_in_progress_sent_text import _SentLLM

pytestmark = pytest.mark.unit


def _throttle() -> openai.RateLimitError:
    request = httpx.Request("POST", "https://example.test/v1/embeddings")
    response = httpx.Response(429, request=request, headers={"retry-after-ms": "0"})
    return openai.RateLimitError(
        "Error code: 429", response=response, body={"code": "rate_limit_exceeded"}
    )


async def _no_wait(_seconds: float) -> None:
    return None


def _count_after_a_throttled_erase(
    adapter: Any, count: Any, covered: str, attempts: list[str],
) -> Any:
    """A count whose embed runs through the real backoff wrapper.

    ``covered``'s first attempt answers a 429 while its erase begins; every other count succeeds.
    """

    async def throttled(query: str, **kwargs: Any) -> int:
        uuid = str(kwargs["exclude_uuid"])

        async def send() -> int:
            attempts.append(uuid)
            if uuid == covered and attempts.count(uuid) == 1:
                adapter.erase_covered = set(adapter.erase_covered) | {covered}
                raise _throttle()
            return await count(query, **kwargs)

        return await acall_with_rate_limit_backoff(send, label="test.count", sleep=_no_wait)

    return throttled


@pytest.mark.asyncio
async def test_a_refused_count_is_not_reported_as_an_unavailable_one(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any,
) -> None:
    adapter = stub_memory_graph_adapter
    attempts: list[str] = []
    stub_graphiti_client.count_similar_by_cosine = _count_after_a_throttled_erase(
        adapter, stub_graphiti_client.count_similar_by_cosine, "a-1", attempts
    )
    service = LifecycleService(graph_adapter=adapter, graphiti_client=stub_graphiti_client)
    guard = ids_readable_guard(adapter.readable_ids, ["a-1"], since={})

    with pytest.raises(SendRefused):
        with bind_send_guard(guard):
            await service._count_similar_nodes("erased text", exclude_uuid="a-1")

    assert attempts == ["a-1"]


@pytest.mark.asyncio
async def test_consolidation_count_refusal_takes_the_covered_path_and_keeps_the_batch(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any,
) -> None:
    adapter = stub_memory_graph_adapter
    attempts: list[str] = []
    adapter.session_entities = [_session_entity("a-1"), _session_entity("b-1")]
    adapter.ttl_expired_uuids = [{"uuid": "a-1"}]
    stub_graphiti_client.count_similar_by_cosine_results = 0  # a clear node is unique
    stub_graphiti_client.count_similar_by_cosine = _count_after_a_throttled_erase(
        adapter, stub_graphiti_client.count_similar_by_cosine, "a-1", attempts
    )
    service = LifecycleService(graph_adapter=adapter, graphiti_client=stub_graphiti_client)

    result = await service.consolidate_session("s-1")

    assert attempts == ["a-1", "b-1"], "no retry of the covered node; the next one is counted"
    assert "a-1" not in adapter.sharpness_updates
    assert adapter.deleted_session_nodes == [], "a covered node is never deleted by this pass"
    assert set(adapter.promoted_nodes) == {"b-1"}
    assert result.promoted == 1 and result.demoted == 0


@pytest.mark.asyncio
async def test_decay_count_refusal_takes_the_covered_path_and_keeps_the_batch(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any, tmp_path: Path,
) -> None:
    adapter = stub_memory_graph_adapter
    attempts: list[str] = []
    rows = [
        _candidate(uuid="a-1", content="c" * 240, fence_key="default", fence_epoch=0),
        _candidate(uuid="b-1", content="k" * 240, fence_key="default", fence_epoch=0),
    ]
    service = _decay_setup(adapter, stub_graphiti_client, tmp_path, rows)
    service.llm = llm = _SentLLM()
    stub_graphiti_client.count_similar_by_cosine = _count_after_a_throttled_erase(
        adapter, stub_graphiti_client.count_similar_by_cosine, "a-1", attempts
    )

    await service.apply_decay()

    assert attempts == ["a-1", "b-1"], "no retry of the covered node; the next one is counted"
    assert "a-1" not in adapter.sharpness_updates
    assert llm.compressed == ["k" * 240]
    assert "b-1" in adapter.sharpness_updates


@pytest.mark.asyncio
async def test_the_cosine_search_lane_does_not_swallow_a_send_refusal() -> None:
    class _Wrapper(SearchMixin):
        def __init__(self) -> None:
            self.client = SimpleNamespace(driver=object())

        async def embed_query(self, query: str) -> list[float]:
            async def send() -> list[float]:
                return [0.5]

            return await acall_with_rate_limit_backoff(
                send, label="test.embed", sleep=_no_wait
            )

    wrapper = _Wrapper()
    guard = ids_readable_guard(lambda ids, *, since: set(ids) - {"n-1"}, ["n-1"], since={})

    with pytest.raises(SendRefused):
        with bind_send_guard(guard):
            await wrapper.search_ranked_by_method(
                "secret query", methods=["cosine_similarity"], num_results=5,
                group_ids=["group-1"],
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "extra"),
    [
        ("search_scored", {}),
        ("count_similar_by_cosine", {"exclude_uuid": "n-1", "min_cosine": 0.8}),
    ],
)
async def test_a_refused_search_is_neither_retried_nor_reported_as_a_failed_one(
    monkeypatch: pytest.MonkeyPatch, call: str, extra: dict[str, Any],
) -> None:
    searches: list[str] = []

    async def refused(_client: Any, query: str, *_args: Any, **_kwargs: Any) -> Any:
        searches.append(query)
        raise SendRefused("erase_in_progress")

    class _Wrapper(SearchMixin):
        def __init__(self) -> None:
            self.client = SimpleNamespace(driver=object())

        def _note_embedder_bypass(self) -> None:
            return None

    monkeypatch.setattr(graphiti_client_search, "_search_nodes", refused)

    with pytest.raises(SendRefused):
        await getattr(_Wrapper(), call)("secret query", group_ids=["group-1"], **extra)

    assert searches == ["secret query"], "no keyword-only or per-lane second search"
