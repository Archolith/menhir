"""Live Neo4j parity for standalone search and exact-scope context TODOs."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from menhir.domain.namespace import DEFAULT_NAMESPACE
from menhir.domain.recall import RecallResult
from menhir.infrastructure.memory_graph_adapter_work_artifacts import WorkArtifactsMixin
from menhir.infrastructure.todo_repository import TodoRepository
from menhir.services.context_builder import ContextBuilderService

pytestmark = [pytest.mark.online, pytest.mark.timeout(60)]


class _ContextTodoAdapter(WorkArtifactsMixin):
    def __init__(self, repo: TodoRepository) -> None:
        self._todos = repo


def _seed(graph: Any) -> tuple[TodoRepository, str, dict[str, str]]:
    repo = TodoRepository(graph)
    keyword = f"zzkeyword{uuid4().hex[:8]}"
    uuids = {
        ns: repo.create_todo(content=f"{keyword} in {ns}", namespace=ns)["uuid"]
        for ns in ("ns-a-401", "ns-b-401", DEFAULT_NAMESPACE)
    }
    return repo, keyword, uuids


def test_search_by_query_scopes_to_namespace_plus_default(test_neo4j_repo: Any) -> None:
    repo, keyword, uuids = _seed(test_neo4j_repo)

    scoped = {r["uuid"] for r in repo.search_by_query(keyword, limit=10, namespace="ns-a-401")}
    assert scoped == {uuids["ns-a-401"], uuids[DEFAULT_NAMESPACE]}

    unrestricted = {r["uuid"] for r in repo.search_by_query(keyword, limit=10)}
    assert unrestricted == set(uuids.values())


@pytest.mark.asyncio
async def test_build_context_todo_section_uses_its_own_scope(
    test_neo4j_repo: Any,
) -> None:
    repo, keyword, _ = _seed(test_neo4j_repo)
    adapter = _ContextTodoAdapter(repo)
    recall = AsyncMock()
    recall.recall = AsyncMock(
        return_value=RecallResult(
            query="q", preset="knowledge", results=[], candidates_evaluated=0, nodes_touched=0
        )
    )
    svc = ContextBuilderService(recall_service=recall, graph_adapter=adapter)

    scoped = await svc.build_context(keyword, namespace="ns-a-401")
    assert f"{keyword} in ns-a-401" in scoped.context
    assert f"{keyword} in {DEFAULT_NAMESPACE}" not in scoped.context
    assert f"{keyword} in ns-b-401" not in scoped.context

    default = await svc.build_context(keyword, namespace=DEFAULT_NAMESPACE)
    assert f"{keyword} in {DEFAULT_NAMESPACE}" in default.context

    unrestricted = await svc.build_context(keyword)
    assert f"{keyword} in ns-b-401" in unrestricted.context
    assert f"{keyword} in {DEFAULT_NAMESPACE}" in unrestricted.context
