"""Offline tests: the Menhir Graphiti adapter fingerprints successful requests (#469)."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from graphiti_core.llm_client.client import get_extraction_language_instruction
from graphiti_core.prompts.models import Message

import menhir.infrastructure.graphiti_llm_adapter as adapter
from menhir.infrastructure.graphiti_llm_adapter import MenhirOpenAIGenericClient
from menhir.infrastructure.graphiti_request_log import (
    GraphitiRequestLog,
    capture_graphiti_requests,
    request_digest,
)

pytestmark = [pytest.mark.unit]

MODEL = "fp-test-model"
MAX_TOKENS = 100


class _Stub:
    """Replacement for ``_generate_response``; snapshots the messages as sent on each call."""

    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.snapshots: list[list[tuple[str, str]]] = []

    async def __call__(self, messages: list[Any], *args: Any, **kwargs: Any) -> Any:
        self.snapshots.append([(m.role, m.content) for m in messages])
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    @property
    def calls(self) -> int:
        return len(self.snapshots)


def _client(stub: _Stub) -> MenhirOpenAIGenericClient:
    client = MenhirOpenAIGenericClient.__new__(MenhirOpenAIGenericClient)
    client.structured_output_mode = "json_schema"
    client.max_tokens = MAX_TOKENS
    client.model = MODEL
    client.temperature = 0.25
    client._generate_response = stub  # type: ignore[method-assign]
    return client


def _msgs() -> list[Message]:
    return [Message(role="system", content="sys"), Message(role="user", content="usr")]


def _expected(snapshot: list[tuple[str, str]], prompt_name: str | None) -> str:
    return request_digest(
        messages=[{"role": r, "content": c} for r, c in snapshot],
        model=MODEL,
        prompt_name=prompt_name,
        max_tokens=MAX_TOKENS,
        model_size=None,
        temperature=0.25,
        structured_output_mode="json_schema",
        response_schema={"type": "json_object"},
    )


async def test_one_successful_call_records_one_digest_of_the_request_as_sent() -> None:
    stub = _Stub([{"ok": 1}])
    client = _client(stub)
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        result = await client.generate_response(_msgs(), prompt_name="extract.nodes")
    assert result == {"ok": 1}
    assert len(log._entries) == 1
    prompt_name, model, digest = log._entries[0]
    assert (prompt_name, model) == ("extract.nodes", MODEL)
    sent = stub.snapshots[0]
    # The adapter appended the language instruction before sending; the digest covers it.
    assert sent[0][1] == "sys" + get_extraction_language_instruction(None)
    assert digest == _expected(sent, "extract.nodes")
    # A digest over the caller's original messages would differ.
    assert digest != _expected([("system", "sys"), ("user", "usr")], "extract.nodes")
    assert log.summary()["request_count"] == 1


async def test_retry_records_one_entry_covering_the_retry_message() -> None:
    stub = _Stub([ValueError("bad payload"), {"ok": 2}])
    client = _client(stub)
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        result = await client.generate_response(_msgs(), prompt_name="extract.edges")
    assert result == {"ok": 2}
    assert stub.calls == 2
    assert len(stub.snapshots[1]) == len(stub.snapshots[0]) + 1
    assert "bad payload" in stub.snapshots[1][-1][1]
    assert len(log._entries) == 1
    digest = log._entries[0][2]
    assert digest == _expected(stub.snapshots[1], "extract.edges")
    assert digest != _expected(stub.snapshots[0], "extract.edges")


async def test_no_bound_log_records_nothing_and_response_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    digested: list[int] = []
    monkeypatch.setattr(adapter, "request_digest", lambda **_kw: digested.append(1) or "x")
    stub = _Stub([{"ok": 3}])
    client = _client(stub)
    result = await client.generate_response(_msgs(), prompt_name="p")
    assert result == {"ok": 3}
    assert stub.calls == 1
    assert digested == []  # no log bound: no fingerprinting work at all
    # A log bound only afterwards sees nothing from the earlier call.
    late = GraphitiRequestLog()
    with capture_graphiti_requests(late):
        pass
    assert late.summary() is None


async def test_fingerprint_failure_does_not_retry_and_marks_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(**_kw: Any) -> str:
        raise RuntimeError("digest broke")

    monkeypatch.setattr(adapter, "request_digest", boom)
    stub = _Stub([{"ok": 4}, {"ok": "never"}])
    client = _client(stub)
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        result = await client.generate_response(_msgs(), prompt_name="p")
    assert result == {"ok": 4}
    assert stub.calls == 1
    assert log._entries == []
    assert log.summary() is None


async def test_fingerprint_failure_after_recorded_entries_still_voids_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = _Stub([{"ok": 1}, {"ok": 2}])
    client = _client(stub)
    log = GraphitiRequestLog()
    with capture_graphiti_requests(log):
        await client.generate_response(_msgs(), prompt_name="a")
        assert log.summary() is not None
        monkeypatch.setattr(
            adapter, "request_digest", lambda **_kw: (_ for _ in ()).throw(ValueError("x"))
        )
        await client.generate_response(copy.deepcopy(_msgs()), prompt_name="b")
    assert stub.calls == 2
    assert log.summary() is None
