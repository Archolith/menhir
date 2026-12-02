"""Offline tests for the Graphiti request log and digests (#469)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from graphiti_core.prompts.models import Message

from menhir.infrastructure.graphiti_request_log import (
    LOG_COMPLETE,
    LOG_INCOMPLETE,
    GraphitiRequestLog,
    active_request_log,
    capture_graphiti_requests,
    capture_sent_request,
    causal_prefix_sha256,
    note_sent_request,
    sent_request_digest,
)

pytestmark = [pytest.mark.unit]

BASE = "https://api.openai.com/v1"


def _request(**overrides: Any) -> dict[str, Any]:
    request = {
        "model": "m1",
        "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
        "max_completion_tokens": 100,
        "response_format": {"type": "json_object"},
        "extra_body": {"thinking": {"type": "disabled"}},
        "service_tier": "flex",
    }
    request.update(overrides)
    return request


def test_sent_request_digest_is_stable_for_equal_requests() -> None:
    assert sent_request_digest(_request(), BASE) == sent_request_digest(_request(), BASE)


@pytest.mark.parametrize(
    "overrides",
    [
        {"messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "x"}]},
        {"model": "m2"},
        {"max_completion_tokens": 101},
        {"response_format": None},
        {"extra_body": None},
        {"temperature": 0.0},
    ],
)
def test_sent_request_digest_changes_with_any_sent_field(overrides: dict[str, Any]) -> None:
    assert sent_request_digest(_request(**overrides), BASE) != sent_request_digest(_request(), BASE)


def test_sent_request_digest_ignores_the_answer_neutral_service_tier() -> None:
    # #469 migration M1 (digest version 5); test_migration_p2_match_key_fingerprints covers more.
    assert sent_request_digest(_request(service_tier=None), BASE) == sent_request_digest(_request(), BASE)


def test_sent_request_digest_binds_the_endpoint() -> None:
    assert sent_request_digest(_request(), BASE) != sent_request_digest(_request(), "http://x/v1")


def test_pydantic_and_odd_values_digest_deterministically() -> None:
    message = Message(role="user", content="usr")
    one = _request(messages=[message], timeout=SimpleNamespace)
    assert sent_request_digest(one, BASE) == sent_request_digest(dict(one), BASE)


def test_capture_sent_request_sees_what_is_noted_and_resets() -> None:
    with capture_sent_request() as slot:
        assert slot.digest() is None
        note_sent_request(_request(), BASE)
    assert slot.digest() == sent_request_digest(_request(), BASE)
    note_sent_request(_request(), BASE)  # nothing bound: ignored


def test_causal_prefix_is_order_sensitive_and_keeps_duplicates() -> None:
    assert causal_prefix_sha256(["a", "b"]) == causal_prefix_sha256(["a", "b"])
    assert causal_prefix_sha256(["a", "b"]) != causal_prefix_sha256(["b", "a"])
    assert causal_prefix_sha256(["a", "a"]) != causal_prefix_sha256(["a"])
    assert causal_prefix_sha256([]) == causal_prefix_sha256([])
    assert causal_prefix_sha256([]) != causal_prefix_sha256(["a"])


def test_an_empty_complete_log_reports_zero_requests() -> None:
    # Review F10: zero requests is a fact, distinct from an incomplete or absent log.
    summary = GraphitiRequestLog().summary()
    assert summary["status"] == LOG_COMPLETE and summary["request_count"] == 0
    assert summary["requests_sha256"] is not None and summary["models"] == []


def test_mark_incomplete_voids_the_counts_even_with_entries() -> None:
    log = GraphitiRequestLog()
    log.record(prompt_name="p", model="m", digest="d1")
    assert log.summary()["status"] == LOG_COMPLETE
    log.mark_incomplete()
    summary = log.summary()
    assert summary["status"] == LOG_INCOMPLETE
    assert summary["request_count"] is None and summary["requests_sha256"] is None


def test_summary_is_order_independent_with_count_and_sorted_models() -> None:
    entries = [("p1", "zeta", "d1"), ("p2", "alpha", "d2"), ("p3", "zeta", "d3")]
    first, second = GraphitiRequestLog(), GraphitiRequestLog()
    for p, m, d in entries:
        first.record(prompt_name=p, model=m, digest=d)
    for p, m, d in reversed(entries):
        second.record(prompt_name=p, model=m, digest=d)
    s1, s2 = first.summary(), second.summary()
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
