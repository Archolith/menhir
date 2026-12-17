"""S3.1.4/F02: session-window neighbor reads carry the episode erase fences."""

from __future__ import annotations

from unittest.mock import MagicMock

from menhir.infrastructure.cypher import EPISODE_NOT_ERASED, EPISODE_NOT_MARKED
from menhir.infrastructure.falkor_backend.queries import get_session_episode_neighbors_falkor
from menhir.infrastructure.memory_queries import MemoryQueryRepository


def test_neo4j_neighbors_query_has_erase_fences():
    neo4j = MagicMock()
    neo4j.execute.return_value = []
    MemoryQueryRepository(neo4j=neo4j)._get_session_episode_neighbors_neo4j(
        "s1", "anchor-1", window=2, namespace="ns"
    )
    cypher = neo4j.execute.call_args[0][0]
    assert EPISODE_NOT_ERASED in cypher
    assert EPISODE_NOT_MARKED in cypher


def test_falkor_neighbors_queries_have_erased_fence():
    repo = MagicMock()
    repo.execute.return_value = [{"anchor_ts": "2026-01-01T00:00:00Z"}]
    get_session_episode_neighbors_falkor(repo, "s1", "anchor-1", window=2, namespace="ns")
    queries = [call[0][0] for call in repo.execute.call_args_list]
    # anchor lookup + before + after; the two neighbor reads must be fenced.
    assert len(queries) == 3
    for cypher in queries[1:]:
        assert EPISODE_NOT_ERASED in cypher
