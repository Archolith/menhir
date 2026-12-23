"""Unit tests for the PROMOTED tier writer path (SSOT-08).

Covers MemoryQueryRepository.promote_memory, its MemoryGraphAdapter delegate,
and the promote_memory MCP tool endpoint. No live Neo4j: a stub captures the
Cypher/params.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.memory_queries import MemoryQueryRepository


@dataclass
class _StubNeo4j:
    responses: list[list[dict[str, object]]] = field(default_factory=list)
    calls: list[dict[str, object]] = field(default_factory=list)

    def execute(self, query: str, params: dict[str, object] | None = None) -> list[dict[str, object]]:
        self.calls.append({"query": query, "params": params or {}})
        if self.responses:
            return self.responses.pop(0)
        return [{"nodes_updated": 1}]


@pytest.mark.unit
def test_promote_memory_sets_scope_and_pins_confidence() -> None:
    neo4j = _StubNeo4j()
    repo = MemoryQueryRepository(neo4j)

    result = repo.promote_memory("node-1")

    assert result is True
    query, params = neo4j.calls[0]["query"], neo4j.calls[0]["params"]
    assert "SET n.scope = 'PROMOTED'" in query
    assert "n.source_confidence = 1.0" in query
    assert params["node_uuid"] == "node-1"


@pytest.mark.unit
def test_promote_memory_guards_on_persistent_or_promoted_scope() -> None:
    neo4j = _StubNeo4j()
    repo = MemoryQueryRepository(neo4j)

    repo.promote_memory("node-1")

    query = neo4j.calls[0]["query"]
    assert "n.scope IN ['PERSISTENT', 'PROMOTED']" in query
    assert "memory_retired" in query
    assert "ErasureMarker" in query
    assert "view_kind" in query
    assert "structure_role" in query


@pytest.mark.unit
def test_conflict_status_writes_exclude_retired_erased_and_scope_remaining_uuids() -> None:
    """S4.2.2 F01/F02: conflict status writes exclude retired/erased and scope remaining_uuids."""
    from menhir.infrastructure.consolidation_queries import ConsolidationRepository

    neo4j = _StubNeo4j(responses=[[{"updated": 1}], [{"dissolved": False, "remaining_uuids": ["u2"]}]])
    repo = ConsolidationRepository(neo4j)

    repo.set_conflict_member_status(
        "g1", "u1", from_status="pending_llm_review", to_status="unresolved", namespace="work"
    )
    q1 = neo4j.calls[0]["query"]
    assert "memory_retired" in q1
    assert "ErasureMarker" in q1

    repo.remove_conflict_member(
        "g1", "u1", from_status="pending_llm_review", namespace="work"
    )
    q2 = neo4j.calls[1]["query"]
    assert "memory_retired" in q2
    assert "ErasureMarker" in q2
    assert "[x IN others WHERE" in q2


@pytest.mark.unit
def test_promote_memory_returns_false_when_node_not_eligible() -> None:
    neo4j = _StubNeo4j(responses=[[{"nodes_updated": 0}]])
    repo = MemoryQueryRepository(neo4j)

    assert repo.promote_memory("session-node") is False


@pytest.mark.unit
def test_promote_memory_is_idempotent_on_already_promoted() -> None:
    # Guard includes 'PROMOTED' itself so re-promoting succeeds rather than
    # silently no-oping as "not found".
    neo4j = _StubNeo4j(responses=[[{"nodes_updated": 1}]])
    repo = MemoryQueryRepository(neo4j)

    assert repo.promote_memory("already-promoted") is True


@pytest.mark.unit
def test_adapter_delegates_promote_memory() -> None:
    neo4j = _StubNeo4j()
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    assert adapter.promote_memory("node-1") is True
    assert "SET n.scope = 'PROMOTED'" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_promote_memory_tool_success_message() -> None:
    from menhir.mcp.tools.ingest.promote_memory import PromoteMemoryTool

    backend = MagicMock()
    backend.promote_memory = AsyncMock(return_value=True)
    tool = PromoteMemoryTool()
    tool.get_backend = MagicMock(return_value=backend)

    result = asyncio.run(tool.endpoint(node_uuid="node-1"))

    assert "Promoted memory node-1" in result
    backend.promote_memory.assert_awaited_once_with("node-1")


@pytest.mark.unit
def test_promote_memory_tool_strips_and_rejects_blank_uuid() -> None:
    from menhir.mcp.contracts import McpToolRefusal
    from menhir.mcp.tools.ingest.promote_memory import PromoteMemoryTool

    backend = MagicMock()
    backend.promote_memory = AsyncMock(return_value=True)
    tool = PromoteMemoryTool()
    tool.get_backend = MagicMock(return_value=backend)

    with pytest.raises(McpToolRefusal) as exc_info:
        asyncio.run(tool.endpoint(node_uuid="   "))
    assert exc_info.value.code == "invalid_argument"
    backend.promote_memory.assert_not_awaited()

    result = asyncio.run(tool.endpoint(node_uuid="  node-1  "))
    assert "Promoted memory node-1" in result
    backend.promote_memory.assert_awaited_once_with("node-1")


@pytest.mark.unit
def test_add_todo_echoes_scrubbed_content_not_raw_secret() -> None:
    """S4.3.5 F16: add_todo must echo scrubbed todo content instead of raw text."""
    from menhir.mcp.tools.ops.add_todo import AddTodoTool

    secret = "ghp_1234567890abcdef1234567890abcdef1234"
    backend = MagicMock()
    backend.create_todo = AsyncMock(
        return_value={"uuid": "todo-1", "priority": "normal", "content": "rotate [REDACTED]"}
    )
    tool = AddTodoTool()
    tool.get_backend = MagicMock(return_value=backend)

    out = asyncio.run(tool.endpoint(text=f"rotate {secret}"))
    assert secret not in out
    assert "rotate [REDACTED]" in out


@pytest.mark.unit
def test_promote_memory_tool_not_found_message() -> None:
    from menhir.mcp.tools.ingest.promote_memory import PromoteMemoryTool

    backend = MagicMock()
    backend.promote_memory = AsyncMock(return_value=False)
    tool = PromoteMemoryTool()
    tool.get_backend = MagicMock(return_value=backend)

    from tests.mcp.error_contract import error_of, text_of

    result = asyncio.run(tool.execute(node_uuid="missing"))

    error_of(result, code="not_found")
    assert "No PERSISTENT memory found" in text_of(result)


@pytest.mark.unit
def test_promote_memory_tool_requires_operator_tier() -> None:
    from menhir.mcp.tools.ingest.promote_memory import PromoteMemoryTool

    assert PromoteMemoryTool.required_tier == "operator"
