"""Structured candidate review over MCP: the statuses, the tier and the capability flags.

The structured approval path answers with a status dict rather than a bool, so the tool has to
tell apart "another caller is approving it", "the fence moved under us", "it was already
approved" and "this deployment cannot do it yet". The properties tested here:

- every structured status becomes the right refusal code or the right sentence, and a structured
  approval never looks up a memory with the candidate's uuid (there is none);
- a reject refuses a candidate that is mid-approval instead of deleting it underneath the saga;
- list_candidates marks a structured row and its approval state, and leaves a plain row alone;
- the capability flags say structured candidates are storable but not yet approvable;
- the evidence tier is computed at the trusted boundary: operator -> "user", anything else ->
  "agent".
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.mcp.error_contract import error_of, text_of

from menhir.api.routes_support_core import _STRUCTURED_CANDIDATE_CAPABILITIES
from menhir.core.backend_runtime_admin_ops import RuntimeProviderAdminOpsMixin
from menhir.mcp.tools.ingest.list_candidates import ListCandidatesTool
from menhir.mcp.tools.ingest.review_candidate import _PHASE_TEXT, ReviewCandidateTool


# ---------------------------------------------------------------------------
# review_candidate: the structured approval statuses
# ---------------------------------------------------------------------------


def _review(backend: Any) -> ReviewCandidateTool:
    tool = ReviewCandidateTool()
    tool.get_backend = lambda: backend  # type: ignore[method-assign]
    return tool


def _review_backend(
    *, candidate: dict | None = None, approve: dict | None = None
) -> MagicMock:
    backend = MagicMock()
    backend.fetch_candidate = AsyncMock(return_value=candidate or {"uuid": "c-a"})
    backend.approve_candidate = AsyncMock(
        return_value=approve or {"status": "approved", "conflicts_detected": 0}
    )
    backend.reject_candidate = AsyncMock(return_value={"status": "rejected"})
    backend.fetch_memory_by_uuid = AsyncMock(return_value={"uuid": "c-a"})
    return backend


@pytest.mark.asyncio
async def test_approve_reports_an_approval_already_in_progress() -> None:
    backend = _review_backend(approve={"status": "approval_in_progress"})
    out = await _review(backend).execute(uuid="c-a", decision="approve")
    error_of(out, code="approval_in_progress")
    assert "being approved by another caller" in text_of(out)


@pytest.mark.asyncio
async def test_approve_reports_a_fenced_approval_with_its_reason() -> None:
    backend = _review_backend(approve={"status": "failed", "reason": "fenced:epoch_moved"})
    out = await _review(backend).execute(uuid="c-a", decision="approve")
    error = error_of(out, code="approval_failed")
    assert "fenced:epoch_moved" in error["message"]
    assert "fenced:epoch_moved" in text_of(out)


@pytest.mark.asyncio
async def test_approve_says_already_approved_without_a_memory_lookup() -> None:
    backend = _review_backend(approve={"status": "already_approved", "uuid": "c-a"})
    out = await _review(backend).execute(uuid="c-a", decision="approve")
    assert "already approved" in text_of(out)
    backend.fetch_memory_by_uuid.assert_not_awaited()


@pytest.mark.asyncio
async def test_approve_reports_an_unsupported_structured_approval() -> None:
    backend = _review_backend(
        approve={"status": "unsupported", "reason": "mention_form_not_available"}
    )
    out = await _review(backend).execute(uuid="c-a", decision="approve")
    error = error_of(out, code="unsupported")
    assert "mention_form_not_available" in error["message"]


@pytest.mark.asyncio
async def test_a_structured_approval_names_the_subject_and_its_assertions() -> None:
    backend = _review_backend(
        approve={
            "status": "approved",
            "uuid": "c-a",
            "subject_uuid": "s1",
            "assertion_ids": ["a", "b"],
        }
    )
    out = await _review(backend).execute(uuid="c-a", decision="approve")
    text = text_of(out)
    assert "2 typed assertion(s)" in text and "s1" in text
    # A structured approval writes assertions to a subject; there is no memory to look up.
    backend.fetch_memory_by_uuid.assert_not_awaited()


# ---------------------------------------------------------------------------
# review_candidate: reject refuses a candidate mid-approval
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["ingesting", "binding", "rejecting"])
async def test_reject_refuses_a_candidate_that_is_being_approved(phase: str) -> None:
    # The service answers approval_in_progress from its own CAS result (never "already approved").
    backend = _review_backend(candidate={"uuid": "c-a", "approval_state": phase})
    backend.reject_candidate = AsyncMock(
        return_value={"status": "approval_in_progress", "uuid": "c-a", "phase": phase}
    )
    out = await _review(backend).execute(uuid="c-a", decision="reject")
    error_of(out, code="approval_in_progress")
    assert _PHASE_TEXT[phase] in text_of(out)


@pytest.mark.asyncio
async def test_reject_surfaces_a_failed_erase_and_an_already_approved_outcome() -> None:
    backend = _review_backend()
    backend.reject_candidate = AsyncMock(
        return_value={"status": "failed", "reason": "reject_erase_failed:x"}
    )
    out = await _review(backend).execute(uuid="c-a", decision="reject")
    error_of(out, code="reject_failed")
    backend.reject_candidate = AsyncMock(return_value={"status": "already_approved"})
    out = await _review(backend).execute(uuid="c-a", decision="reject")
    error_of(out, code="already_approved")


@pytest.mark.asyncio
async def test_reject_of_an_approved_structured_candidate_is_already_approved() -> None:
    # done is PERSISTENT: fetch_candidate reads it as missing and the repository refuses the reject.
    backend = _review_backend()
    backend.fetch_candidate = AsyncMock(return_value=None)
    backend.reject_candidate = AsyncMock(return_value={"status": "not_found"})
    out = await _review(backend).execute(uuid="c-a", decision="reject")
    error_of(out, code="already_approved")


@pytest.mark.asyncio
async def test_a_plain_candidate_reject_is_unchanged() -> None:
    backend = _review_backend(candidate={"uuid": "c-a"})
    out = await _review(backend).execute(uuid="c-a", decision="reject")
    assert text_of(out) == "Rejected candidate c-a; it was deleted."
    backend.reject_candidate.assert_awaited_once_with("c-a")


# ---------------------------------------------------------------------------
# list_candidates: structured rows are marked
# ---------------------------------------------------------------------------


def _list_tool(rows: list[dict]) -> ListCandidatesTool:
    backend = MagicMock()
    backend.list_candidates = AsyncMock(return_value=rows)
    tool = ListCandidatesTool()
    tool.get_backend = lambda: backend  # type: ignore[method-assign]
    return tool


@pytest.mark.asyncio
async def test_list_marks_a_structured_row_with_its_approval_state() -> None:
    tool = _list_tool([{
        "uuid": "c-1", "namespace": "tenant-a", "label": "uses postgres",
        "structured": {"subject_uuid": "s1", "assertions": []},
        "approval_state": "failed",
    }])
    out = await tool.endpoint()
    assert "structured=yes approval_state=failed" in out


@pytest.mark.asyncio
async def test_list_leaves_a_plain_row_unmarked() -> None:
    tool = _list_tool([{"uuid": "c-1", "namespace": "tenant-a", "label": "uses postgres"}])
    out = await tool.endpoint()
    assert "structured=" not in out


# ---------------------------------------------------------------------------
# Capabilities: storable, not yet approvable
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_structured_candidate_capabilities_are_declared() -> None:
    assert _STRUCTURED_CANDIDATE_CAPABILITIES["structured_candidate_approval_entity"] is True
    assert _STRUCTURED_CANDIDATE_CAPABILITIES["structured_candidate_approval"] is True
    assert _STRUCTURED_CANDIDATE_CAPABILITIES["structured_candidates"] is True


# ---------------------------------------------------------------------------
# Tier: the evidence tier is computed at the trusted boundary
# ---------------------------------------------------------------------------


class _RecordingCandidateService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def approve(self, uuid: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((uuid, kwargs))
        return {"status": "approved", "uuid": uuid}


class _StubProvider(RuntimeProviderAdminOpsMixin):
    """Only what approve_candidate touches: `built.candidate_service` and `_off_loop`."""

    def __init__(self) -> None:
        self.service = _RecordingCandidateService()
        self.built = MagicMock()
        self.built.candidate_service = self.service

    async def _off_loop(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("tier", "expected"),
    [("operator", "user"), ("agent", "agent"), ("readonly", "agent"), ("", "agent")],
)
def test_approve_candidate_computes_the_evidence_tier_from_the_request(
    monkeypatch, tier: str, expected: str
) -> None:
    monkeypatch.setattr("menhir.core.request_context.get_request_tier", lambda: tier)
    provider = _StubProvider()
    asyncio.run(provider.approve_candidate("c-a", namespace="tenant-a"))
    assert provider.service.calls == [
        ("c-a", {"evidence_tier": expected, "namespace": "tenant-a"})
    ]
