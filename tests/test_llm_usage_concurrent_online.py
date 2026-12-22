"""One episode's model calls report from several threads at once, so no count may be lost."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any
import uuid as uuidlib

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

pytestmark = pytest.mark.online

_WORKERS, _ROUNDS = 8, 10


def test_concurrent_usage_writes_lose_no_counts(test_neo4j_repo: Any) -> None:
    adapter = MemoryGraphAdapter(neo4j=test_neo4j_repo)
    episode = f"llm-usage-{uuidlib.uuid4().hex}"
    adapter.create_pending_episode(
        episode_uuid=episode, name=episode, content="content", session_id=episode, user_id="u",
        source="claude-code", source_confidence=0.5, namespace=episode,
    )
    together = Barrier(_WORKERS, timeout=30)

    def report() -> int:
        written = 0
        for _ in range(_ROUNDS):
            together.wait()
            written += adapter.increment_episode_llm_usage(episode, phase="started", kind="chat")
        return written

    try:
        with ThreadPoolExecutor(_WORKERS) as pool:
            jobs = [pool.submit(report) for _ in range(_WORKERS)]
            assert sum(job.result(timeout=60) for job in jobs) == _WORKERS * _ROUNDS
        rows = test_neo4j_repo.execute(
            "MATCH (n:Episodic {uuid: $u}) RETURN n.processing_llm_tasks_total AS total, "
            "n.processing_llm_tasks_attempt AS attempt",
            params={"u": episode},
        )
        assert dict(rows[0]) == {"total": _WORKERS * _ROUNDS, "attempt": _WORKERS * _ROUNDS}
    finally:
        test_neo4j_repo.execute(
            "MATCH (n) WHERE n.namespace = $ns OR n.group_id = $ns DETACH DELETE n", params={"ns": episode}
        )
