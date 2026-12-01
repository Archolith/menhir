"""The anchored-time calls inside add_episode land in the Graphiti request log (#469, review F3).

They use the raw client, not the Graphiti LLM client, so without this the twin's request count
and digest would claim a complete log that is missing them. The digest is of the shaped request
as sent (review F4); a cache hit records the digest stored with the cached answer.
"""
from __future__ import annotations

import asyncio
import json
from datetime import date
from types import SimpleNamespace

import pytest

from menhir.infrastructure.anchored_time_attach_client import AnchoredTimeAttacher
from menhir.infrastructure.anchored_time_resolver import AnchoredTimeResolver
from menhir.infrastructure.graphiti_candidate_capture import CandidateCapture, capture_candidates
from menhir.infrastructure.graphiti_request_log import (
    LOG_COMPLETE,
    LOG_INCOMPLETE,
    GraphitiRequestLog,
    capture_graphiti_requests,
    mark_active_incomplete,
    sent_request_digest,
)

pytestmark = pytest.mark.unit

TURN = "I saw it yesterday."
DAY = date(2024, 6, 15)
BASE = "https://api.openai.com/v1"
RESOLVED = json.dumps({"facts": [], "missing_events": []})


class _Completions:
    def __init__(self, content: str = RESOLVED, *, raises: BaseException | None = None) -> None:
        self.content, self.raises = content, raises
        self.sent: list[dict] = []

    async def create(self, **kwargs):
        self.sent.append(dict(kwargs))
        if self.raises is not None:
            raise self.raises
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))]
        )


def _client(completions: _Completions) -> SimpleNamespace:
    return SimpleNamespace(chat=SimpleNamespace(completions=completions))


def _resolver(completions: _Completions) -> AnchoredTimeResolver:
    return AnchoredTimeResolver(_client(completions), base_url=BASE, model="m", timeout_s=5.0)


def _attacher(completions: _Completions) -> AnchoredTimeAttacher:
    return AnchoredTimeAttacher(_client(completions), base_url=BASE, model="m", timeout_s=5.0)


def _resolve(resolver: AnchoredTimeResolver, log: GraphitiRequestLog, facts=("f",)):
    async def run():
        with capture_graphiti_requests(log):
            return await resolver.resolve(TURN, DAY, list(facts))
    return asyncio.run(run())


def test_mark_active_incomplete_is_a_no_op_without_a_bound_log() -> None:
    mark_active_incomplete()


def test_a_successful_resolver_call_records_the_request_as_sent() -> None:
    completions = _Completions()
    log = GraphitiRequestLog()
    assert _resolve(_resolver(completions), log).status == "ok"
    assert log._entries == [
        ("anchored_time", "m", sent_request_digest(completions.sent[0], BASE))
    ]
    summary = log.summary()
    assert summary["status"] == LOG_COMPLETE and summary["models"] == ["m"]


def test_a_cache_hit_records_the_digest_of_the_request_behind_the_answer() -> None:
    completions = _Completions()
    resolver = _resolver(completions)
    first, second = GraphitiRequestLog(), GraphitiRequestLog()
    _resolve(resolver, first)
    assert _resolve(resolver, second).cached is True
    assert len(completions.sent) == 1
    assert first.summary() == second.summary()
    assert second.summary()["request_count"] == 1


def test_replay_capture_skips_the_cache_and_records_the_same_digest() -> None:
    # #469: under capture every call is a real request (bench only; production keeps the cache).
    completions = _Completions()
    resolver = _resolver(completions)
    first, second = GraphitiRequestLog(), GraphitiRequestLog()
    with capture_candidates(CandidateCapture()):
        _resolve(resolver, first)
        assert _resolve(resolver, second).cached is False
    assert len(completions.sent) == 2
    assert first.summary() == second.summary()
    assert second.summary()["request_count"] == 1


def test_different_requests_digest_differently() -> None:
    a, b = GraphitiRequestLog(), GraphitiRequestLog()
    _resolve(_resolver(_Completions()), a, facts=("f",))
    _resolve(_resolver(_Completions()), b, facts=("g",))
    assert a.summary()["requests_sha256"] != b.summary()["requests_sha256"]


def test_a_failed_resolver_call_marks_the_log_incomplete() -> None:
    log = GraphitiRequestLog()
    log.record(prompt_name="extract", model="m", digest="d")
    outcome = _resolve(_resolver(_Completions(raises=RuntimeError("down"))), log)
    assert outcome.status == "error"
    assert log.summary()["status"] == LOG_INCOMPLETE


def test_the_attach_check_records_caches_and_fails_closed() -> None:
    async def run(attacher: AnchoredTimeAttacher, log: GraphitiRequestLog):
        with capture_graphiti_requests(log):
            return await attacher.attach(TURN, DAY, ["f"])

    completions = _Completions(json.dumps({"answers": []}))
    attacher = _attacher(completions)
    ok, cached = GraphitiRequestLog(), GraphitiRequestLog()
    asyncio.run(run(attacher, ok))
    asyncio.run(run(attacher, cached))
    assert ok._entries == [
        ("anchored_time_attach", "m", sent_request_digest(completions.sent[0], BASE))
    ]
    assert len(completions.sent) == 1 and cached.summary() == ok.summary()

    failed = GraphitiRequestLog()
    failed.record(prompt_name="extract", model="m", digest="d")
    asyncio.run(run(_attacher(_Completions(raises=RuntimeError("down"))), failed))
    assert failed.summary()["status"] == LOG_INCOMPLETE
