"""S3.1.4/F02: session-window neighbor reads carry the episode erase fences."""

from __future__ import annotations

from unittest.mock import MagicMock

from menhir.infrastructure.cypher import EPISODE_NOT_ERASED
from menhir.infrastructure.erasure_fence_cypher import EPISODE_ERASURE_CLEAR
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
    assert cypher.count(EPISODE_ERASURE_CLEAR) == 3
    assert cypher.index("_episode_marker.subject_uuid = anchor.uuid") < cypher.index("CALL (anchor")
    for neighbor_query in cypher.split("CALL (anchor, anchor_ts)")[1:]:
        assert neighbor_query.index(EPISODE_ERASURE_CLEAR) < neighbor_query.index("LIMIT $window")
        assert "EvidenceNamespaceFence" in neighbor_query
        assert "erasing_ops" in neighbor_query


def test_falkor_neighbors_queries_have_erased_fence():
    repo = MagicMock()
    repo.execute.return_value = [{"anchor_ts": "2026-01-01T00:00:00Z"}]
    get_session_episode_neighbors_falkor(repo, "s1", "anchor-1", window=2, namespace="ns")
    queries = [call[0][0] for call in repo.execute.call_args_list]
    # Anchor lookup + before + after must all share the same erase constraints.
    assert len(queries) == 3
    for i, cypher in enumerate(queries):
        assert cypher.index(EPISODE_ERASURE_CLEAR) < cypher.index("LIMIT")
        assert "EvidenceNamespaceFence" in cypher
        assert "erasing_ops" in cypher
        if i:
            assert EPISODE_NOT_ERASED in cypher
            assert "_episode_marker.subject_uuid = n.uuid" in cypher
        else:
            assert "_episode_marker.subject_uuid = anchor.uuid" in cypher
