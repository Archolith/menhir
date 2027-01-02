"""Unit tests for conflict MCP tools: list_conflicts, run_llm_conflict_review."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from tests._erasure_fence_fakes import NoErase


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_tool(cls, backend: MagicMock):
    tool = cls()
    tool.get_backend = MagicMock(return_value=backend)
    return tool


def _group_row(
    group_id: str = "g1",
    status: str = "unresolved",
    members: list[dict] | None = None,
) -> dict:
    """A conflict group row in the shape the backends really return: no group-level status."""
    return {
        "group_id": group_id,
        "created_at": "2026-03-29T12:00:00Z",
        "members": members or [
            {"uuid": "aaa", "name": "Fact A", "content": "A is true", "status": status},
            {"uuid": "bbb", "name": "Fact B", "content": "B is true", "status": status},
        ],
    }


# ---------------------------------------------------------------------------
# ListConflictsTool
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_list_conflicts_empty() -> None:
    from menhir.mcp.tools.conflict.list_conflicts import ListConflictsTool

    backend = MagicMock()
    backend.list_conflict_groups = AsyncMock(return_value=[])
    tool = _make_tool(ListConflictsTool, backend)

    raw = asyncio.run(tool.endpoint(status="unresolved", limit=10))
    data = json.loads(raw)

    assert data["count"] == 0
    assert data["groups"] == []
    backend.list_conflict_groups.assert_awaited_once()


@pytest.mark.unit
def test_list_conflicts_returns_members_and_suggestion() -> None:
    from menhir.mcp.tools.conflict.list_conflicts import ListConflictsTool

    backend = MagicMock()
    backend.list_conflict_groups = AsyncMock(return_value=[_group_row()])
    tool = _make_tool(ListConflictsTool, backend)

    raw = asyncio.run(tool.endpoint(status="unresolved", limit=25))
    data = json.loads(raw)

    assert data["count"] == 1
    group = data["groups"][0]
    assert group["group_id"] == "g1"
    assert group["member_count"] == 2
    assert group["members"][0]["tag"] == "older"
    assert group["members"][1]["tag"] == "newer"
    assert "suggested_resolution" in group
    assert group["suggested_resolution"]["action"] == "replace"


@pytest.mark.unit
def test_list_conflicts_status_all() -> None:
    from menhir.mcp.tools.conflict.list_conflicts import ListConflictsTool

    backend = MagicMock()
    backend.list_conflict_groups = AsyncMock(return_value=[
        _group_row("g1", "unresolved"),
        _group_row("g2", "resolved"),
    ])
    tool = _make_tool(ListConflictsTool, backend)

    raw = asyncio.run(tool.endpoint(status="all", limit=50))
    data = json.loads(raw)

    assert data["count"] == 2
    assert data["groups"][0]["status"] == "unresolved"
    assert data["groups"][1]["status"] == "resolved"
    # When status=all, the filter should be None
    call_kwargs = backend.list_conflict_groups.call_args.kwargs
    assert call_kwargs["status"] is None


@pytest.mark.unit
def test_list_conflicts_group_status_from_members() -> None:
    from menhir.mcp.tools.conflict.list_conflicts import ListConflictsTool

    mixed_row = _group_row(
        "g1",
        members=[
            {"uuid": "aaa", "name": "Fact A", "content": "A is true", "status": "unresolved"},
            {"uuid": "bbb", "name": "Fact B", "content": "B is true", "status": "resolved"},
        ],
    )
    statusless_row = _group_row(
        "g2",
        members=[
            {"uuid": "ccc", "name": "Fact C", "content": "C is true"},
            {"uuid": "ddd", "name": "Fact D", "content": "D is true", "status": ""},
        ],
    )
    backend = MagicMock()
    backend.list_conflict_groups = AsyncMock(return_value=[mixed_row, statusless_row])
    tool = _make_tool(ListConflictsTool, backend)

    filtered = json.loads(asyncio.run(tool.endpoint(status="unresolved", limit=25)))
    assert filtered["groups"][0]["status"] == "mixed"
    assert filtered["groups"][1]["status"] == "unresolved"

    unfiltered = json.loads(asyncio.run(tool.endpoint(status="all", limit=25)))
    assert unfiltered["groups"][0]["status"] == "mixed"
    assert unfiltered["groups"][1]["status"] == "unknown"


@pytest.mark.unit
def test_list_conflicts_single_member_no_suggestion() -> None:
    from menhir.mcp.tools.conflict.list_conflicts import ListConflictsTool

    single_member_row = _group_row(members=[{"uuid": "aaa", "name": "X", "content": "x", "status": "unresolved"}])
    backend = MagicMock()
    backend.list_conflict_groups = AsyncMock(return_value=[single_member_row])
    tool = _make_tool(ListConflictsTool, backend)

    raw = asyncio.run(tool.endpoint())
    data = json.loads(raw)

    group = data["groups"][0]
    assert group["member_count"] == 1
    assert "suggested_resolution" not in group


# ---------------------------------------------------------------------------
# RunLLMReviewTool
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_run_llm_review_returns_counts() -> None:
    from menhir.mcp.tools.conflict.run_llm_review import RunLLMReviewTool

    backend = MagicMock()
    backend.confirm_pending_conflicts = AsyncMock(return_value={
        "processed": 5,
        "confirmed": 3,
        "cleared": 1,
        "errors": 1,
    })
    tool = _make_tool(RunLLMReviewTool, backend)

    raw = asyncio.run(tool.endpoint(limit=10))
    data = json.loads(raw)

    assert data["processed"] == 5
    assert data["confirmed"] == 3
    assert data["cleared"] == 1
    backend.confirm_pending_conflicts.assert_awaited_once_with(limit=10, verbose=True)


@pytest.mark.unit
def test_run_llm_review_default_limit() -> None:
    from menhir.mcp.tools.conflict.run_llm_review import RunLLMReviewTool

    backend = MagicMock()
    backend.confirm_pending_conflicts = AsyncMock(return_value={"processed": 0})
    tool = _make_tool(RunLLMReviewTool, backend)

    asyncio.run(tool.endpoint())

    backend.confirm_pending_conflicts.assert_awaited_once_with(limit=20, verbose=True)


@pytest.mark.unit
def test_run_llm_review_zero_pending() -> None:
    from menhir.mcp.tools.conflict.run_llm_review import RunLLMReviewTool

    backend = MagicMock()
    backend.confirm_pending_conflicts = AsyncMock(return_value={
        "processed": 0,
        "confirmed": 0,
        "cleared": 0,
        "errors": 0,
    })
    tool = _make_tool(RunLLMReviewTool, backend)

    raw = asyncio.run(tool.endpoint(limit=5))
    data = json.loads(raw)

    assert data["processed"] == 0


@pytest.mark.unit
def test_single_member_group_not_counted_cleared_when_resolve_updates_zero() -> None:
    """S4.2.1 F02: single-member group only counts as cleared when resolve actually updated rows."""
    from types import SimpleNamespace

    from menhir.services.lifecycle_conflicts import LifecycleConflictMixin

    class _Svc(LifecycleConflictMixin):
        def __init__(self, resolved_count: int) -> None:
            self.graph_adapter = NoErase.on(SimpleNamespace(
                list_conflict_groups=lambda **_k: [
                    {"group_id": "g-solo", "members": [{"uuid": "u1", "name": "solo"}]}
                ],
                resolve_conflict_group=lambda *_a, **_k: {"resolved": resolved_count},
            ))
            self.llm = object()
            self.graphiti_client = None

    no_op = asyncio.run(_Svc(resolved_count=0).confirm_pending_conflicts(limit=5))
    assert no_op["cleared"] == 0

    did_clear = asyncio.run(_Svc(resolved_count=1).confirm_pending_conflicts(limit=5))
    assert did_clear["cleared"] == 1


@pytest.mark.unit
def test_list_conflicts_promoted_safe_suggestion() -> None:
    """S4.2.3 F02: never suggest removing PROMOTED and handle 3+ member groups."""
    from menhir.mcp.tools.conflict.list_conflicts import ListConflictsTool

    row = _group_row(
        members=[
            {"uuid": "newer", "name": "N", "content": "n", "scope": "PERSISTENT"},
            {"uuid": "older-promoted", "name": "P", "content": "p", "scope": "PROMOTED"},
            {"uuid": "third", "name": "T", "content": "t", "scope": "PERSISTENT"},
        ]
    )
    backend = MagicMock()
    backend.list_conflict_groups = AsyncMock(return_value=[row])
    tool = _make_tool(ListConflictsTool, backend)

    data = json.loads(asyncio.run(tool.endpoint()))
    group = data["groups"][0]
    assert group["suggested_resolution"]["keep_uuid"] == "older-promoted"
    assert "remove_uuid" not in group["suggested_resolution"]


@pytest.mark.unit
def test_resolve_conflict_dry_run_predicts_promoted_refusal_and_direct_group_lookup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """S4.2.3 F03/F04/F06/F08: direct group_id lookup bypasses 200 cap; dry-run predicts refusal; suppression failure warns."""
    import logging

    from menhir.mcp.tools.conflict.resolve_conflict import ResolveConflictTool

    row = _group_row(
        members=[
            {"uuid": "keep", "name": "K", "content": "k", "scope": "PERSISTENT", "status": "unresolved"},
            {"uuid": "prom", "name": "P", "content": "p", "scope": "PROMOTED", "status": "unresolved"},
        ]
    )
    backend = MagicMock()
    backend.list_conflict_groups = AsyncMock(return_value=[row])
    tool = _make_tool(ResolveConflictTool, backend)

    preview = json.loads(
        asyncio.run(tool.endpoint(group_id="g1", action="replace", keep_uuid="keep", dry_run=True))
    )
    assert preview["would_refuse"] is True
    assert preview["refusal_reason"] == "promoted_removal_requires_override"
    assert preview["nodes_gone"] == 0
    assert preview["group_clear_count"] == 0
    assert backend.list_conflict_groups.call_args.kwargs["group_id"] == "g1"
    assert backend.list_conflict_groups.call_args.kwargs["limit"] == 1

    backend.resolve_conflict_group = AsyncMock(return_value={"resolved": 2, "member_uuids": ["keep", "prom"]})
    backend.record_conflict_resolution = AsyncMock(side_effect=RuntimeError("sqlite locked"))
    with caplog.at_level(logging.WARNING):
        res = json.loads(asyncio.run(tool.endpoint(group_id="g1", action="keep_both")))
    assert res["suppression_failures"] == 1
    assert "Failed to record suppression" in caplog.text
    assert backend.list_conflict_groups.await_count == 2
