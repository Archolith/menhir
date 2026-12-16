"""S3 audit fixes: StrEnum scope/freshness/processing states (S3.1.5/F01, S3.2.3/F03) and
Neo4j "[UTC]"-suffixed timestamps in recall ordering/recency (S3.6.2/F06). Offline."""

from __future__ import annotations

import math

import pytest

from menhir.domain.models import FreshnessState, NodeScope, ProcessingState
from menhir.services.recall_pipeline_core import _valid_at_sort_key
from menhir.services.recall_policies import _scalar_history_evidence_days_ago
from menhir.services.recall_support_pending import RecallPendingMixin
from tests.test_explicit_recall_limit_661 import _context_tool


def test_state_enums_stringify_to_their_value() -> None:
    assert str(NodeScope.SESSION) == "SESSION"
    assert str(FreshnessState.COMPRESSED) == "COMPRESSED"
    assert str(ProcessingState.PENDING) == "PENDING"
    assert f"{NodeScope.PERSISTENT}" == "PERSISTENT"


def test_missing_scope_session_row_is_not_admitted_without_include_session() -> None:
    scope = str(None or NodeScope.SESSION)
    assert not RecallPendingMixin._session_scope_admitted(
        scope, None, include_session=False, session_id=None)
    assert RecallPendingMixin._session_scope_admitted(
        scope, None, include_session=True, session_id=None)


def test_valid_at_sort_key_accepts_neo4j_utc_suffix() -> None:
    plain = _valid_at_sort_key("2026-07-21T19:13:04.572Z")
    assert math.isfinite(plain)
    assert _valid_at_sort_key("2026-07-21T19:13:04.572Z[UTC]") == plain
    assert _valid_at_sort_key("garbage") == float("-inf")
    assert _valid_at_sort_key(None) == float("-inf")


def test_scalar_history_days_ago_accepts_neo4j_utc_suffix() -> None:
    days = _scalar_history_evidence_days_ago({"last_valid_at": "2020-01-01T00:00:00Z[UTC]"})
    assert days > 365  # parsed, not the 30.0 fallback


@pytest.mark.asyncio
async def test_context_memories_uses_stripped_namespace_for_content_reads(monkeypatch) -> None:
    """S3.5.2/F05: a whitespace namespace is unscoped everywhere, not just at the receipt check."""
    tool, backend = _context_tool(monkeypatch)
    await tool.execute(reader_id="bot", query="q", namespace="   ")
    assert backend.recall.await_args.kwargs["namespace"] is None
    assert backend.fetch_recent_memories.await_args.kwargs["namespace"] is None
    assert backend.list_todos.await_args.kwargs["namespace"] is None
    await tool.execute(reader_id="bot", query="q", namespace=" t1 ")
    assert backend.recall.await_args.kwargs["namespace"] == "t1"
