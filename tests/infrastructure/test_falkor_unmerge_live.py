"""Live FalkorDBLite regression for durable entity unmerge and vector recall."""

from pathlib import Path

import pytest
from graphiti_core.search.search_filters import SearchFilters
from graphiti_core.search.search_utils import node_similarity_search

from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.services.merge_coordinator import MergeCoordinator
from menhir.services.unmerge_coordinator import UnmergeCoordinator


@pytest.mark.online
@pytest.mark.asyncio
async def test_unmerge_restores_native_name_embedding(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "unmerge.rdb")
    driver = None
    try:
        adapter = MemoryGraphAdapter(repo)
        journal = GraphOperationsJournal(db_path=tmp_path / "saga.db")
        repo.execute(
            """
            CREATE (s:Entity {uuid:'survivor', name:'survivor', namespace:'tenant',
                              group_id:'tenant', freshness:'ACTIVE', scope:'PERSISTENT',
                              summary:'survivor summary', source:'codex',
                              created_at:'2026-01-01T00:00:00Z',
                              name_embedding:vecf32([0.0, 1.0])}),
                   (a:Entity {uuid:'absorbed', name:'absorbed', namespace:'tenant',
                              group_id:'tenant', freshness:'ACTIVE', scope:'PERSISTENT',
                              summary:'absorbed summary', source:'codex',
                              created_at:'2026-01-01T00:00:00Z',
                              name_embedding:vecf32([1.0, 0.0])})
            """
        )
        driver = repo.graphiti_driver()

        async def vector_hits() -> list[str]:
            return [
                node.uuid
                for node in await node_similarity_search(
                    driver, [1.0, 0.0], SearchFilters(), group_ids=["tenant"], min_score=0.9
                )
            ]

        # Use Graphiti's actual native name-vector lane, with no full-text branch to hide failures.
        assert await vector_hits() == ["absorbed"]
        merged = MergeCoordinator(graph_adapter=adapter, journal=journal).merge(
            survivor_uuid="survivor", absorbed_uuid="absorbed", similarity=0.97,
        )
        assert merged["merged"] == 1, merged
        assert await vector_hits() == []

        restored = UnmergeCoordinator(graph_adapter=adapter, journal=journal).unmerge(merged["op_id"])
        assert restored["restored"] == 1, restored
        assert await vector_hits() == ["absorbed"]
    finally:
        try:
            if driver is not None:
                await driver.close()
        finally:
            repo.close()
