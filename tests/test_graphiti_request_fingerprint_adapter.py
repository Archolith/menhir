"""Offline tests: the Menhir Graphiti adapter fingerprints the requests it used (#469).

The stub stands in for the fork's ``_generate_response`` but sends through the real
``openai_calls.acreate_chat_completion``, so the digest is checked against the shaped request
(model profile, provider extras) exactly as handed to the provider (review F4).
"""

from __future__ import annotations

from typing import Any

import pytest
from graphiti_core.llm_client.client import get_extraction_language_instruction
from graphiti_core.prompts.models import Message

import menhir.infrastructure.graphiti_request_log as request_log
from menhir.infrastructure.graphiti_llm_adapter import MenhirOpenAIGenericClient
from menhir.infrastructure.graphiti_request_log import (
    LOG_COMPLETE,
    LOG_INCOMPLETE,
    GraphitiRequestLog,
    capture_graphiti_requests,
    sent_request_digest,
)
from menhir.infrastructure.openai_calls import acreate_chat_completion

pytestmark = [pytest.mark.unit]

MODEL = "fp-test-model"
BASE = "https://api.openai.com/v1"
MAX_TOKENS = 100


class _Transport:
    """Records what reaches the provider; answers from ``outcomes``."""

    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.sent: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.sent.append(dict(kwargs))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _client(transport: _Transport, *, send: bool = True) -> MenhirOpenAIGenericClient:
    client = MenhirOpenAIGenericClient.__new__(MenhirOpenAIGenericClient)
    client.structured_output_mode = "json_schema"
    client.max_tokens = MAX_TOKENS
    client.model = MODEL
    client.temperature = 0.25

    async def generate(messages: list[Any], *args: Any, **kwargs: Any) -> Any:
        request = {
            "model": MODEL,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": 0.25,
            "max_tokens": kwargs.get("max_tokens"),
            "extra_body": {"provider": "x"},
        }
        if not send:  # a path that bypasses openai_calls
            return await transport.create(**request)
        return await acreate_chat_completion(
            transport.create, request, base_url=BASE, label="graphiti"
        )

    client._generate_response = generate  # type: ignore[method-assign]
    return client


def _msgs() -> list[Message]:
    return [Message(role="system", content="sys"), Message(role="user", content="usr")]


async def test_the_digest_is_of_the_request_as_sent_to_the_provider() -> None:
    transport = _Transport([{"ok": 1}])
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        result = await _client(transport).generate_response(_msgs(), prompt_name="extract.nodes")
    assert result == {"ok": 1}
    sent = transport.sent[0]
    # The adapter's language instruction and the provider extras are part of what was sent.
    assert sent["messages"][0]["content"] == "sys" + get_extraction_language_instruction(None)
    assert sent["extra_body"] == {"provider": "x"}
    assert log._entries == [("extract.nodes", MODEL, sent_request_digest(sent, BASE))]
    summary = log.summary()
    assert summary["status"] == LOG_COMPLETE and summary["request_count"] == 1


async def test_the_endpoint_is_part_of_the_digest() -> None:
    transport = _Transport([{"ok": 1}])
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        await _client(transport).generate_response(_msgs(), prompt_name="p")
    sent = transport.sent[0]
    assert log._entries[0][2] != sent_request_digest(sent, "https://other.example/v1")


async def test_a_retry_records_only_the_used_request() -> None:
    transport = _Transport([{"ok": 2}])
    client = _client(transport)
    calls = {"n": 0}
    inner = client._generate_response

    async def first_bad(messages: list[Any], *args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("bad payload")
        return await inner(messages, *args, **kwargs)

    client._generate_response = first_bad  # type: ignore[method-assign]
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        assert await client.generate_response(_msgs(), prompt_name="extract.edges") == {"ok": 2}
    assert len(transport.sent) == 1 and len(log._entries) == 1
    assert "bad payload" in transport.sent[0]["messages"][-1]["content"]
    assert log._entries[0][2] == sent_request_digest(transport.sent[0], BASE)


async def test_a_success_that_bypassed_openai_calls_marks_the_log_incomplete() -> None:
    transport = _Transport([{"ok": 3}])
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        assert await _client(transport, send=False).generate_response(
            _msgs(), prompt_name="p"
        ) == {"ok": 3}
    assert log.summary()["status"] == LOG_INCOMPLETE


async def test_no_bound_log_records_nothing_and_response_is_unchanged() -> None:
    transport = _Transport([{"ok": 4}])
    assert await _client(transport).generate_response(_msgs(), prompt_name="p") == {"ok": 4}
    late = GraphitiRequestLog()
    with capture_graphiti_requests(late):
        pass
    assert late.summary()["request_count"] == 0


async def test_a_digest_failure_does_not_retry_and_marks_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*_a: Any, **_kw: Any) -> str:
        raise RuntimeError("digest broke")

    monkeypatch.setattr(request_log, "sent_request_digest", boom)
    transport = _Transport([{"ok": 5}, {"ok": "never"}])
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        assert await _client(transport).generate_response(_msgs(), prompt_name="p") == {"ok": 5}
    assert len(transport.sent) == 1
    assert log._entries == [] and log.summary()["status"] == LOG_INCOMPLETE
