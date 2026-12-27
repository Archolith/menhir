"""MCP refusals for direct writes an erase forbids (ADR 0028), offline.

``add_memory``'s TEMPORAL path writes through ``create_temporal``, ``add_todo`` through
``create_todo`` and ``add_candidate`` through ``create_candidate``; any may be refused while an
erase runs or because the content it cites was erased, in-process or over HTTP. The
queue_episode refusal is pinned in ``tests/test_erased_ingest_callers.py``.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from menhir.config import MemorySettings
from menhir.core.backend_impl import BackendClient
from menhir.domain.erased_write import ErasedWriteRefusedError, erased_write_refusal
from menhir.mcp.tools.ingest.add_candidate import AddCandidateTool
from menhir.mcp.tools.ingest.add_memory import AddMemoryTool
from menhir.mcp.tools.ops.add_todo import AddTodoTool
from tests.mcp.error_contract import error_of, text_of

#: Admission reason -> the code the refusal carries.
REFUSALS = {
    "retry_key_erased": "erased",
    "erasing_ops": "erase_in_progress",
}

#: What a direct write says: nothing was stored, and unlike the queue path there is no
#: idempotency key to advise on.
ADVICE = {
    "erased": "it cites erased content. Do not retry with that citation.",
    "erase_in_progress": "an erase is in progress. Try again later.",
}

MESSAGES = {
    "store memory": {
        code: f"Cannot store memory: it was not stored, {advice}"
        for code, advice in ADVICE.items()
    },
    "add todo": {
        code: f"Cannot add todo: it was not stored, {advice}"
        for code, advice in ADVICE.items()
    },
}


@pytest.mark.parametrize("reason,code", list(REFUSALS.items()))
def test_add_memory_temporal_refuses_a_write_an_erase_forbids(
    reason: str, code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = SimpleNamespace(create_temporal=AsyncMock(side_effect=erased_write_refusal(reason)))
    monkeypatch.setattr(AddMemoryTool, "get_backend", lambda self: backend)
    result = asyncio.run(
        AddMemoryTool().execute(text="dentist", type="TEMPORAL", valid_at="2027-02-16")
    )
    error_of(result, code=code, tool=AddMemoryTool.name)
    assert text_of(result) == MESSAGES["store memory"][code]
    assert "idempotency_key" not in text_of(result)


@pytest.mark.parametrize("reason,code", list(REFUSALS.items()))
def test_add_todo_refuses_a_write_an_erase_forbids(
    reason: str, code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = SimpleNamespace(create_todo=AsyncMock(side_effect=erased_write_refusal(reason)))
    monkeypatch.setattr(AddTodoTool, "get_backend", lambda self: backend)
    result = asyncio.run(AddTodoTool().execute(text="pay the invoice"))
    error_of(result, code=code, tool=AddTodoTool.name)
    assert text_of(result) == MESSAGES["add todo"][code]
    assert "idempotency_key" not in text_of(result)


#: A candidate is not a citation to drop: what was staged under the erased cluster is gone, so the
#: advice is a new cluster_id -- and only for a genuinely new topic.
CANDIDATE_ERASED = (
    "the candidate was erased; use a new cluster_id only for a genuinely new topic."
)
CANDIDATE_ADVICE = {**ADVICE, "erased": CANDIDATE_ERASED}


@pytest.mark.parametrize("reason,code", list(REFUSALS.items()))
def test_add_candidate_refuses_a_write_an_erase_forbids(
    reason: str, code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = SimpleNamespace(
        create_candidate=AsyncMock(side_effect=erased_write_refusal(reason))
    )
    monkeypatch.setattr(AddCandidateTool, "get_backend", lambda self: backend)
    result = asyncio.run(
        AddCandidateTool().execute(content="c", source="s", cluster_id="k", label="l")
    )
    error_of(result, code=code, tool=AddCandidateTool.name)
    assert text_of(result) == (
        f"Cannot stage candidate: it was not stored, {CANDIDATE_ADVICE[code]}"
    )
    assert "idempotency_key" not in text_of(result)


# ---------------------------------------------------------------------------
# The same refusal over HTTP: what the server answers, read back by BackendClient
# ---------------------------------------------------------------------------

#: The status the server answers a refused write with: 410 for good, 503 while an erase runs
#: (api/server_support.py ``_erased_write_refused_handler``).
WIRE_STATUS = {"erased": 410, "erase_in_progress": 503}

#: A direct write an erase can refuse: the tool, its client operation, its refusal prefix and the
#: arguments each needs to reach that operation.
WRITES = {
    "add_memory": (
        AddMemoryTool,
        "create_temporal",
        "Cannot store memory",
        {"text": "dentist", "type": "TEMPORAL", "valid_at": "2027-02-16"},
        {"content": "dentist", "target_date": "2027-02-16"},
    ),
    "add_todo": (
        AddTodoTool,
        "create_todo",
        "Cannot add todo",
        {"text": "pay the invoice"},
        {"content": "pay the invoice"},
    ),
    "add_candidate": (
        AddCandidateTool,
        "create_candidate",
        "Cannot stage candidate",
        {"content": "c", "source": "s", "cluster_id": "k", "label": "l"},
        {"content": "c", "source": "s", "cluster_id": "k", "label": "l"},
    ),
}


def _refusing_client(code: str) -> BackendClient:
    """A client whose transport answers every write with the server's refusal for *code*."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            WIRE_STATUS[code],
            json={
                "error": "ErasedWriteRefused",
                "detail": "this write was not stored",
                "code": code,
                "reason": "retry_key_erased" if code == "erased" else "erasing_ops",
            },
        )

    http = httpx.AsyncClient(
        base_url="http://menhir.test", transport=httpx.MockTransport(handler)
    )
    return BackendClient("http://menhir.test", client=http, settings=MemorySettings())


@pytest.mark.parametrize("code", list(WIRE_STATUS), ids=list(WIRE_STATUS))
@pytest.mark.parametrize("write", list(WRITES), ids=list(WRITES))
def test_a_refused_http_write_reaches_the_tool_as_a_refusal(
    write: str, code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_cls, operation, prefix, tool_kwargs, call_kwargs = WRITES[write]

    with pytest.raises(ErasedWriteRefusedError) as raised:
        asyncio.run(getattr(_refusing_client(code), operation)(**call_kwargs))
    assert raised.value.code == code

    client = _refusing_client(code)
    monkeypatch.setattr(tool_cls, "get_backend", lambda self: client)
    result = asyncio.run(tool_cls().execute(**tool_kwargs))

    error_of(result, code=code, tool=tool_cls.name)
    advice = CANDIDATE_ADVICE[code] if tool_cls is AddCandidateTool else ADVICE[code]
    assert text_of(result) == f"{prefix}: it was not stored, {advice}"
    assert "idempotency_key" not in text_of(result)
