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

from menhir.infrastructure.consolidation_queries_conflict_status import (
    _counted_conflict_member_cypher,
)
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
    assert "erased_at" in query
    assert "deleted_by_user" in query
    assert "view_kind" in query
    assert "structure_role" in query


@pytest.mark.unit
def test_promote_memory_falkor_dialect_avoids_exists_subquery() -> None:
    class _StubFalkor(_StubNeo4j):
        cypher_engine = "falkor"

    stub = _StubFalkor()
    repo = MemoryQueryRepository(stub)

    assert repo.promote_memory("node-1") is True
    query = stub.calls[0]["query"]
    assert "OPTIONAL MATCH (_em:ErasureMarker)" in query
    assert "WHERE _em_cnt = 0" in query
    assert "WITH n, (NOT " in query
    assert "NOT EXISTS {" not in query
    assert "memory_retired" in query


@pytest.mark.unit
def test_conflict_status_writes_and_listing_exclude_retired_erased_and_handle_foreign_singleton() -> None:
    """S4.2.2 F01/F02: Neo4j conflict listing & writes exclude retired/erased and handle foreign singletons."""
    from menhir.infrastructure.consolidation_queries import ConsolidationRepository

    neo4j = _StubNeo4j(
        responses=[
            [],
            [],
            [{"updated": 1}],
            [{"dissolved": False, "remaining_uuids": []}],
        ]
    )
    repo = ConsolidationRepository(neo4j)

    repo.list_conflict_groups(status="pending_llm_review", namespace="work")
    q_list = neo4j.calls[0]["query"]
    assert "memory_retired" in q_list
    assert "ErasureMarker" in q_list
    assert "EXISTS { MATCH (:Episodic)-[:MENTIONS]->(" in q_list

    repo.list_conflict_groups(status="pending_llm_review", namespace="work", include_all_members=True)
    q_list_all = neo4j.calls[1]["query"]
    assert q_list_all.count("memory_retired") >= 2
    assert q_list_all.count("ErasureMarker") >= 2

    repo.set_conflict_member_status(
        "g1", "u1", from_status="pending_llm_review", to_status="unresolved", namespace="work"
    )
    q_status = neo4j.calls[2]["query"]
    assert "memory_retired" in q_status
    assert "ErasureMarker" in q_status
    assert "EXISTS { MATCH (:Episodic)-[:MENTIONS]->(" in q_status

    res = repo.remove_conflict_member(
        "g1", "u1", from_status="pending_llm_review", namespace="work"
    )
    q_remove = neo4j.calls[3]["query"]
    assert "memory_retired" in q_remove
    assert "ErasureMarker" in q_remove
    assert "[x IN others WHERE" in q_remove
    assert "other_count = 0 OR (other_count = 1 AND size(writable) = 1)" in q_remove
    assert _counted_conflict_member_cypher("o") in q_remove
    assert res == {"removed": True, "dissolved": False, "remaining_uuids": []}


@pytest.mark.unit
def test_conflict_member_counts_ignore_retired_and_erasure_marked_members() -> None:
    """The removal, its diagnosis and the auto-resolve count only non-retired, unmarked members."""
    from menhir.infrastructure.consolidation_queries import ConsolidationRepository
    from menhir.infrastructure.consolidation_queries_conflict_status import (
        _counted_conflict_member_cypher,
    )

    counted_o = _counted_conflict_member_cypher("o")
    counted_m = _counted_conflict_member_cypher("m")

    neo4j = _StubNeo4j(responses=[[], [{"uuid": "c", "visible": True}], [{"member_uuids": []}]])
    repo = ConsolidationRepository(neo4j)

    repo.remove_conflict_member(
        "g1", "u1", from_status="pending_llm_review", namespace="work", reviewed_uuids=["u2"]
    )
    q_remove = neo4j.calls[0]["query"]
    assert counted_o in q_remove
    assert "OPTIONAL MATCH (o:Entity)" in q_remove
    assert q_remove.index("OPTIONAL MATCH (o:Entity)") < q_remove.index(counted_o)

    q_diagnosis = neo4j.calls[1]["query"]
    assert counted_o in q_diagnosis

    repo.auto_resolve_settled_conflict_group("g1")
    q_auto = neo4j.calls[2]["query"]
    assert counted_m in q_auto
    assert q_auto.index(counted_m) < q_auto.index("collect(m) AS members")


@pytest.mark.unit
def test_falkor_conflict_queries_exclude_retired_erased_and_handle_foreign_singleton() -> None:
    """FalkorDB conflict listing & writes mirror retired/erased guards and foreign-singleton handling."""
    from contextlib import nullcontext

    from menhir.infrastructure.falkor_backend._consolidation_cypher_conflicts import (
        remove_conflict_member_falkor,
        set_conflict_member_status_falkor,
    )
    from menhir.infrastructure.falkor_backend._consolidation_cypher_resolution import (
        list_conflict_groups_falkor,
    )

    class _StubFalkorRepo(_StubNeo4j):
        class _Locks:
            def hold(self, _key: str) -> object:
                return nullcontext()

        fence_locks = _Locks()

    # 1. list_conflict_groups_falkor + set_conflict_member_status_falkor
    repo = _StubFalkorRepo(responses=[[], [{"updated": 1}]])
    list_conflict_groups_falkor(repo, status="pending_llm_review", namespace="work")
    assert "memory_retired" in repo.calls[0]["query"]
    assert "OPTIONAL MATCH (_em:ErasureMarker)" in repo.calls[0]["query"]
    assert "NOT EXISTS {" not in repo.calls[0]["query"]

    assert (
        set_conflict_member_status_falkor(
            repo,
            "g1",
            "u1",
            from_status="pending_llm_review",
            to_status="unresolved",
            namespace="work",
        )
        is True
    )
    assert "memory_retired" in repo.calls[1]["query"]
    assert "OPTIONAL MATCH (_em:ErasureMarker)" in repo.calls[1]["query"]
    assert "NOT EXISTS {" not in repo.calls[1]["query"]

    # 2. remove_conflict_member_falkor: foreign-only singleton -> dissolved=False, remaining=[]
    repo_foreign = _StubFalkorRepo(
        responses=[
            [{"other_count": 1, "remaining_uuids": []}],
            [{"dissolved_count": 0}],
        ]
    )
    res_foreign = remove_conflict_member_falkor(
        repo_foreign, "g1", "u1", from_status="pending_llm_review", namespace="work"
    )
    assert res_foreign == {"removed": True, "dissolved": False, "remaining_uuids": []}
    assert "OPTIONAL MATCH (_em:ErasureMarker)" in repo_foreign.calls[0]["query"]
    assert "NOT EXISTS {" not in repo_foreign.calls[0]["query"]
    assert "o IS NOT NULL AND NOT " in repo_foreign.calls[0]["query"]
    assert "OPTIONAL MATCH (_emo:ErasureMarker)" in repo_foreign.calls[0]["query"]
    assert "OPTIONAL MATCH (_em:ErasureMarker)" in repo_foreign.calls[1]["query"]

    # 3. remove_conflict_member_falkor: in-scope singleton -> dissolved=True, remaining=["u2"]
    repo_local = _StubFalkorRepo(
        responses=[
            [{"other_count": 1, "remaining_uuids": ["u2"]}],
            [{"dissolved_count": 1}],
        ]
    )
    res_local = remove_conflict_member_falkor(
        repo_local, "g1", "u1", from_status="pending_llm_review", namespace="work"
    )
    assert res_local == {"removed": True, "dissolved": True, "remaining_uuids": ["u2"]}

    # 4. remove_conflict_member_falkor: empty remainder -> dissolved=True without dissolve query
    repo_empty = _StubFalkorRepo(responses=[[{"other_count": 0, "remaining_uuids": []}]])
    res_empty = remove_conflict_member_falkor(
        repo_empty, "g1", "u1", from_status="pending_llm_review", namespace="work"
    )
    assert res_empty == {"removed": True, "dissolved": True, "remaining_uuids": []}
    assert len(repo_empty.calls) == 1


@pytest.mark.unit
def test_falkor_conflict_member_counts_ignore_retired_and_erasure_marked_members() -> None:
    """FalkorDB removal, diagnosis and auto-resolve count only non-retired, unmarked members."""
    from contextlib import nullcontext

    from menhir.infrastructure.falkor_backend._consolidation_cypher_conflicts import (
        auto_resolve_settled_conflict_group_falkor,
        remove_conflict_member_falkor,
    )

    class _StubFalkorRepo(_StubNeo4j):
        class _Locks:
            def hold(self, _key: str) -> object:
                return nullcontext()

        fence_locks = _Locks()

    # 1. removal: the counted state of each partner is computed before the collect.
    repo = _StubFalkorRepo(responses=[[{"other_count": 0, "remaining_uuids": []}]])
    remove_conflict_member_falkor(
        repo, "g1", "u1", from_status="pending_llm_review", namespace="work", reviewed_uuids=["u2"]
    )
    q_remove = repo.calls[0]["query"]
    assert "OPTIONAL MATCH (o:Entity)" in q_remove
    assert "OPTIONAL MATCH (_emo:ErasureMarker)" in q_remove
    assert "o IS NOT NULL AND NOT " in q_remove
    assert "memory_retired" in q_remove
    assert "collect(CASE WHEN _o_active AND emo_cnt = 0 THEN o ELSE null END) AS raw_others" in q_remove
    assert "[o IN raw_others WHERE o IS NOT NULL] AS others" in q_remove
    assert q_remove.index("OPTIONAL MATCH (o:Entity)") < q_remove.index("AS raw_others")
    assert q_remove.index("AS raw_others") < q_remove.index("AS others")
    assert q_remove.index("AS others") < q_remove.index("size(others)")
    assert "NOT EXISTS {" not in q_remove

    # 2. diagnosis of the refusal: the same exclusion, as a WHERE.
    repo_diag = _StubFalkorRepo(responses=[[], [{"uuid": "c", "visible": True}]])
    remove_conflict_member_falkor(
        repo_diag, "g1", "u1", from_status="pending_llm_review", namespace="work", reviewed_uuids=["u2"]
    )
    q_diagnosis = repo_diag.calls[1]["query"]
    assert "OPTIONAL MATCH (_emo:ErasureMarker)" in q_diagnosis
    assert "memory_retired" in q_diagnosis
    assert "WHERE emo_cnt = 0" in q_diagnosis
    assert "NOT EXISTS {" not in q_diagnosis

    # 3. auto-resolve: only counted members reach the collect.
    repo_auto = _StubFalkorRepo(responses=[[{"member_uuids": []}]])
    auto_resolve_settled_conflict_group_falkor(repo_auto, "g1")
    q_auto = repo_auto.calls[0]["query"]
    assert "OPTIONAL MATCH (_em:ErasureMarker)" in q_auto
    assert "AS _m_active" in q_auto
    assert "memory_retired" in q_auto
    assert "WHERE em_cnt = 0" in q_auto
    assert q_auto.index("WHERE em_cnt = 0") < q_auto.index("collect(m) AS members")
    assert "NOT EXISTS {" not in q_auto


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

    secret = "ghp_" + "1234567890abcdef1234567890abcdef1234"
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
