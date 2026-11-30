"""Offline tests for the Graphiti request log and digests (#469)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.graphiti_request_log import (
    GraphitiRequestLog,
    active_request_log,
    capture_graphiti_requests,
    causal_prefix_sha256,
    request_digest,
)

pytestmark = [pytest.mark.unit]


def _base() -> dict[str, Any]:
    return {
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
        ],
        "model": "m1",
        "prompt_name": "extract.nodes",
        "max_tokens": 100,
        "model_size": None,
        "temperature": 0.0,
        "structured_output_mode": "json_schema",
        "response_schema": {"type": "json_object"},
    }


def _digest(**overrides: Any) -> str:
    args = _base()
    args.update(overrides)
    return request_digest(**args)


def test_request_digest_is_stable_for_equal_inputs() -> None:
    assert _digest() == _digest()
    # Equal but separately built containers.
    assert _digest(messages=[dict(m) for m in _base()["messages"]]) == _digest()


@pytest.mark.parametrize(
    "overrides",
    [
        {"messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr2"}]},
        {"messages": [{"role": "system", "content": "sys"}, {"role": "assistant", "content": "usr"}]},
        {"messages": [{"role": "user", "content": "usr"}, {"role": "system", "content": "sys"}]},
        {"messages": [{"role": "system", "content": "sys"}]},
        {"model": "m2"},
        {"prompt_name": "other"},
        {"max_tokens": 101},
        {"model_size": "small"},
        {"temperature": 0.5},
        {"structured_output_mode": "json_object"},
        {"response_schema": {"type": "json_schema"}},
        {"response_schema": None},
    ],
)
def test_request_digest_changes_with_each_input(overrides: dict[str, Any]) -> None:
    assert _digest(**overrides) != _digest()


def test_dict_and_object_messages_digest_equally() -> None:
    objs = [
        SimpleNamespace(role="system", content="sys"),
        SimpleNamespace(role="user", content="usr"),
    ]
    assert _digest(messages=objs) == _digest()


def test_causal_prefix_is_order_sensitive_and_keeps_duplicates() -> None:
    assert causal_prefix_sha256(["a", "b"]) == causal_prefix_sha256(["a", "b"])
    assert causal_prefix_sha256(["a", "b"]) != causal_prefix_sha256(["b", "a"])
    assert causal_prefix_sha256(["a", "a"]) != causal_prefix_sha256(["a"])
    assert causal_prefix_sha256([]) == causal_prefix_sha256([])
    assert causal_prefix_sha256([]) != causal_prefix_sha256(["a"])


def test_summary_none_when_empty() -> None:
    assert GraphitiRequestLog().summary() is None


def test_summary_none_after_mark_incomplete_even_with_entries() -> None:
    log = GraphitiRequestLog()
    log.record(prompt_name="p", model="m", digest="d1")
    assert log.summary() is not None
    log.mark_incomplete()
    assert log.summary() is None


def test_summary_is_order_independent_with_count_and_sorted_models() -> None:
    entries = [("p1", "zeta", "d1"), ("p2", "alpha", "d2"), ("p3", "zeta", "d3")]
    first, second = GraphitiRequestLog(), GraphitiRequestLog()
    for p, m, d in entries:
        first.record(prompt_name=p, model=m, digest=d)
    for p, m, d in reversed(entries):
        second.record(prompt_name=p, model=m, digest=d)
    s1, s2 = first.summary(), second.summary()
    assert s1 is not None and s2 is not None
    assert s1["requests_sha256"] == s2["requests_sha256"]
    assert s1["request_count"] == 3
    assert s1["models"] == ["alpha", "zeta"]

    # A different set of requests gives a different combined digest.
    third = GraphitiRequestLog()
    for p, m, d in entries[:2]:
        third.record(prompt_name=p, model=m, digest=d)
    assert third.summary()["requests_sha256"] != s1["requests_sha256"]


def test_active_log_is_none_outside_binding_and_restored_after() -> None:
    assert active_request_log() is None
    outer, inner = GraphitiRequestLog(), GraphitiRequestLog()
    with capture_graphiti_requests(outer):
        assert active_request_log() is outer
        with capture_graphiti_requests(inner):
            assert active_request_log() is inner
        assert active_request_log() is outer
    assert active_request_log() is None


def test_active_log_reset_when_block_raises() -> None:
    with pytest.raises(RuntimeError):
        with capture_graphiti_requests(GraphitiRequestLog()):
            raise RuntimeError("boom")
    assert active_request_log() is None


async def _episode(tag: str, n: int) -> GraphitiRequestLog:
    """One simulated add_episode: bind a log, record from several kinds of spawned tasks."""
    log = GraphitiRequestLog()

    async def call(i: int) -> None:
        await asyncio.sleep(0)  # interleave with the other episode
        bound = active_request_log()
        assert bound is log
        bound.record(prompt_name=f"{tag}-{i}", model=tag, digest=f"{tag}-d{i}")

    with capture_graphiti_requests(log):
        await asyncio.gather(*(call(i) for i in range(n)))
        task = asyncio.create_task(call(100))
        await task
        await asyncio.wait_for(call(200), timeout=5)
        await asyncio.sleep(0)
        assert active_request_log() is log
    return log


async def test_concurrent_episodes_do_not_mix_logs() -> None:
    log_a, log_b = await asyncio.gather(_episode("A", 3), _episode("B", 2))
    assert active_request_log() is None
    assert sorted(e[2] for e in log_a._entries) == sorted(
        ["A-d0", "A-d1", "A-d2", "A-d100", "A-d200"]
    )
    assert sorted(e[2] for e in log_b._entries) == sorted(["B-d0", "B-d1", "B-d100", "B-d200"])
    assert log_a.summary()["models"] == ["A"]
    assert log_b.summary()["models"] == ["B"]
