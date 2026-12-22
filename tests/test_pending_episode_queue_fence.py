"""S3.1.5/F02: pending-episode fetch carries the queue-episode and erase fences."""

from __future__ import annotations

from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.infrastructure.cypher import EPISODE_NOT_ERASED
from menhir.infrastructure.erasure_fence_cypher import EPISODE_ERASURE_CLEAR
from menhir.infrastructure.episode_lifecycle import EpisodeLifecycleRepository


class _RecordingNeo4j:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def execute(self, query: str, *, params: dict[str, object]) -> list[dict[str, object]]:
        self.queries.append(query)
        return []


def test_pending_episode_fetch_query_has_queue_and_erase_fences() -> None:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = _RecordingNeo4j()
    repo.fetch_relevant_pending_episodes("zephyr", namespace="tenant-a")
    cypher = repo.neo4j.queries[-1]
    assert menhir_queue_episode_cypher("n") in cypher
    assert EPISODE_NOT_ERASED in cypher
    assert "_episode_marker.subject_uuid = n.uuid" in cypher
    assert "EvidenceNamespaceFence" in cypher
    assert "erasing_ops" in cypher
    assert cypher.index(EPISODE_ERASURE_CLEAR) < cypher.index("LIMIT")
    assert "coalesce(n.scope, 'PERSISTENT') <> 'CANDIDATE'" in cypher
    assert "coalesce(n.freshness, 'ACTIVE') <> 'GONE'" in cypher
