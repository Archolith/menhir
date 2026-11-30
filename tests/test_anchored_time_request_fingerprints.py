"""The anchored-time calls inside add_episode land in the Graphiti request log (#469, review F3).

They use the raw client, not the Graphiti LLM client, so without this the twin's request count
and digest would claim a complete log that is missing them.
"""
from __future__ import annotations

import asyncio
import json
from datetime import date
from types import SimpleNamespace

import pytest

from menhir.infrastructure.anchored_time_attach_client import AnchoredTimeAttacher
from menhir.infrastructure.anchored_time_resolver import AnchoredTimeResolver
from menhir.infrastructure.graphiti_request_log import (
    GraphitiRequestLog,
    capture_graphiti_requests,
    mark_active_incomplete,
    record_chat_request,
)

pytestmark = pytest.mark.unit

TURN = "I saw it yesterday."
DAY = date(2024, 6, 15)
BASE = "https://api.openai.com/v1"
RESOLVED = json.dumps({"facts": [], "missing_events": []})


class _Completions:
    def __init__(self, content: str = RESOLVED, *, raises: BaseException | None = None) -> None:
        self.content, self.raises, self.calls = content, raises, 0

    async def create(self, **kwargs):
        self.calls += 1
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


def test_record_chat_request_is_a_no_op_without_a_bound_log() -> None:
    record_chat_request(prompt_name="p", model="m", request={"a": 1}, base_url=BASE)
    mark_active_incomplete()  # nothing bound: must not raise


def test_a_successful_resolver_call_is_recorded() -> None:
    log = GraphitiRequestLog()
    assert _resolve(_resolver(_Completions()), log).status == "ok"
    summary = log.summary()
    assert summary is not None and summary["request_count"] == 1 and summary["models"] == ["m"]


def test_a_cache_hit_records_the_request_that_produced_the_answer() -> None:
    completions = _Completions()
    resolver = _resolver(completions)
    first, second = GraphitiRequestLog(), GraphitiRequestLog()
    _resolve(resolver, first)
    assert _resolve(resolver, second).cached is True
    assert completions.calls == 1
    assert first.summary() == second.summary() and second.summary() is not None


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
    assert log.summary() is None


def test_the_attach_check_records_and_fails_closed() -> None:
    async def run(attacher: AnchoredTimeAttacher, log: GraphitiRequestLog):
        with capture_graphiti_requests(log):
            return await attacher.attach(TURN, DAY, ["f"])

    ok = GraphitiRequestLog()
    asyncio.run(run(_attacher(_Completions(json.dumps({"answers": []}))), ok))
    summary = ok.summary()
    assert summary is not None and summary["request_count"] == 1

    failed = GraphitiRequestLog()
    failed.record(prompt_name="extract", model="m", digest="d")
    asyncio.run(run(_attacher(_Completions(raises=RuntimeError("down"))), failed))
    assert failed.summary() is None
