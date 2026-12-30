"""S1 lane "lifecycle": episode lifecycle queries and state writes on Neo4j and FalkorDB.

Counterexamples, each failing on the unpatched base:

1. A worker whose claim was taken over cannot mark the row ready or failed or requeue it.
2. An erase-marked or erased episode is absent from every list, fetch and reset query.
3. A parked episode with every retry field set is clean after a force reset.
4. A namespace-scoped listing never returns another namespace's row.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jRepository

pytestmark = pytest.mark.online

CLAIM_A = "2026-01-01T00:00:00.000000Z"
CLAIM_B = "2026-01-01T00:05:00.000000Z"


@pytest.fixture(params=["neo4j", "falkor"])
def repo(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Neo4jRepository | FalkorLiteRepository]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        falkor = FalkorLiteRepository(tmp_path / "lifecycle.rdb")
        try:
            yield falkor
        finally:
            falkor.close()


def _lifecycle(repo: Neo4jRepository | FalkorLiteRepository) -> MemoryGraphAdapter:
    return MemoryGraphAdapter(neo4j=repo)


def _time(repo: Any, name: str) -> str:
    return f"datetime(${name})" if isinstance(repo, Neo4jRepository) else f"${name}"


def _episode(repo: Any, *, state: str = "ENRICHING", namespace: str = "ns-a", **props: Any) -> str:
    uuid = f"ep-{uuid4().hex}"
    props = {
        "uuid": uuid, "namespace": namespace, "processing_state": state, "content": "c",
        "processing_owner": "w1" if state == "ENRICHING" else None,
        "processing_attempts": 1, "processing_stage": "extracting", **props,
    }
    repo.execute(
        f"CREATE (n:Episodic) SET n = $props, n.processing_started_at = {_time(repo, 'claim')}",
        {
            "props": {k: v for k, v in props.items() if v is not None},
            # FalkorDB stores the canonical UTC spelling the claim path writes.
            "claim": CLAIM_B if isinstance(repo, Neo4jRepository) else encode_instant(CLAIM_B),
        },
    )
    return uuid


def _state(repo: Any, uuid: str) -> dict[str, Any]:
    return repo.execute("MATCH (n:Episodic {uuid: $u}) RETURN n.processing_state AS state, "
                        "n.processing_owner AS owner", {"u": uuid})[0]


def _mark(repo: Any, uuid: str) -> None:
    repo.execute("CREATE (:ErasureMarker {subject_uuid: $u})", {"u": uuid})


def test_stale_claim_cannot_write_ready_failed_or_pending(repo) -> None:
    """Worker A's claim (instant A) was taken over by B (instant B), same worker id. A's late
    ready / failed / requeue are refused and B's claim survives."""
    lifecycle = _lifecycle(repo)
    uuid = _episode(repo)

    assert not lifecycle.mark_episode_ready(
        uuid, worker_id="w1", resolved_episode_uuid="r", nodes_touched=1, edges_touched=1,
        claim_started_at=CLAIM_A,
    )
    assert not lifecycle.mark_episode_failed(uuid, "boom", worker_id="w1", claim_started_at=CLAIM_A)
    assert not lifecycle.mark_episode_pending(uuid, worker_id="w1", claim_started_at=CLAIM_A)
    assert _state(repo, uuid) == {"state": "ENRICHING", "owner": "w1"}

    assert lifecycle.mark_episode_ready(
        uuid, worker_id="w1", resolved_episode_uuid="r", nodes_touched=1, edges_touched=1,
        claim_started_at=CLAIM_B,
    )


def test_marked_episode_is_absent_from_every_read_and_write(repo) -> None:
    lifecycle = _lifecycle(repo)
    marked = _episode(repo, content="zephyr marked")
    live = _episode(repo, content="zephyr live")
    failed = _episode(repo, state="FAILED", content="zephyr failed")
    _mark(repo, marked)
    _mark(repo, failed)

    assert lifecycle.fetch_episode_processing(marked)["source_search_eligible"] is False  # row served (#662), never eligible
    assert lifecycle.fetch_episode_processing(live) is not None
    listed = {r["uuid"] for r in lifecycle.list_episode_processing(limit=50)}
    assert marked not in listed and failed not in listed and live in listed
    # Only the live episode is counted pending: the erase-marked and FAILED rows are not.
    assert lifecycle.count_waiting_episodes(namespace="ns-a") == 1
    assert marked not in {r["uuid"] for r in lifecycle.fetch_stale_enriching_episodes(limit=50)}

    assert not lifecycle.force_reset_failed_episode(failed)
    assert not lifecycle.mark_episode_pending(marked, worker_id="w1", claim_started_at=CLAIM_B)
    assert not lifecycle.mark_episode_ready(
        marked, worker_id="w1", resolved_episode_uuid="r", nodes_touched=0, edges_touched=0,
        claim_started_at=CLAIM_B,
    )
    assert _state(repo, marked)["state"] == "ENRICHING"
    assert _state(repo, failed)["state"] == "FAILED"


def test_erased_episode_is_not_served_or_written(repo) -> None:
    lifecycle = _lifecycle(repo)
    erased = _episode(repo, erased_at="2026-01-01T00:00:00Z")

    assert lifecycle.fetch_episode_processing(erased)["source_search_eligible"] is False  # row served (#662), never eligible
    assert erased not in {r["uuid"] for r in lifecycle.list_episode_processing(limit=50)}
    assert not lifecycle.mark_episode_failed(erased, "x", worker_id="w1", claim_started_at=CLAIM_B)


def test_force_reset_clears_every_retry_backoff_and_park_field(repo) -> None:
    lifecycle = _lifecycle(repo)
    uuid = _episode(
        repo, state="FAILED", transient_retries=4, fenced_requeues=3, retry_parked_for="x",
        retry_parked_reason="exhausted", retry_parked_at="2026-01-01T00:00:00Z",
        processing_substage="retry_parked", processing_llm_tasks_attempt=2,
    )
    repo.execute(f"MATCH (n:Episodic {{uuid: $u}}) SET n.retry_after = {_time(repo, 'claim')}",
                 {"u": uuid, "claim": CLAIM_B})

    assert lifecycle.force_reset_failed_episode(uuid)

    row = repo.execute(
        "MATCH (n:Episodic {uuid: $u}) RETURN n.processing_state AS state, n.retry_after AS ra, "
        "n.transient_retries AS tr, n.fenced_requeues AS fr, n.retry_parked_at AS pa, "
        "n.retry_parked_for AS pf, n.retry_parked_reason AS pr, n.processing_attempts AS att, "
        "n.processing_substage AS sub, n.processing_llm_tasks_attempt AS llm", {"u": uuid},
    )[0]
    assert row["state"] == "PENDING"
    assert all(row[k] is None for k in ("ra", "tr", "fr", "pa", "pf", "pr", "sub"))
    assert row["att"] == 0 and row["llm"] == 0


def test_namespace_scoped_listing_excludes_other_namespace(repo) -> None:
    lifecycle = _lifecycle(repo)
    mine = _episode(repo, namespace="ns-a")
    theirs = _episode(repo, namespace="ns-b")

    scoped = {r["uuid"] for r in lifecycle.list_episode_processing(limit=50, namespace="ns-a")}
    assert mine in scoped and theirs not in scoped
    unscoped = {r["uuid"] for r in lifecycle.list_episode_processing(limit=50)}
    assert {mine, theirs} <= unscoped


def test_reset_zero_extraction_clears_retry_state_and_skips_erased(repo) -> None:
    """A READY zero-extraction episode carrying every retry/backoff/park field is requeued and
    cleared; an erase-marked episode with the same shape is left untouched."""
    maintenance = build_graph_backend(repo).episode_maintenance()

    def _seed(*, erased: bool = False) -> str:
        uuid = _episode(
            repo,
            state="READY",
            transient_retries=4,
            fenced_requeues=3,
            retry_parked_for="backoff",
            retry_parked_reason="exhausted",
            retry_parked_at="2026-01-01T00:00:00Z",
            processing_substage="retry_parked",
            processing_substage_started_at="2026-01-01T00:00:00Z",
            processing_attempts=3,
            processing_llm_tasks_attempt=2,
            erased_at="2026-01-01T00:00:00Z" if erased else None,
        )
        repo.execute(
            f"MATCH (n:Episodic {{uuid: $u}}) SET n.retry_after = {_time(repo, 'claim')}",
            {"u": uuid, "claim": CLAIM_B},
        )
        return uuid

    live = _seed()
    erased = _seed(erased=True)

    assert maintenance.reset_zero_extraction_episodes() == 1

    live_row = repo.execute(
        "MATCH (n:Episodic {uuid: $u}) RETURN n.processing_state AS state, "
        "n.processing_stage AS stage, n.processing_progress AS progress, "
        "n.processing_steps_completed AS steps, n.processing_owner AS owner, "
        "n.processing_lease_expires_at AS lease, n.processing_heartbeat_at AS heartbeat, "
        "n.processing_error AS error, n.retry_after AS ra, n.transient_retries AS tr, "
        "n.fenced_requeues AS fr, n.retry_parked_at AS pa, n.retry_parked_for AS pf, "
        "n.retry_parked_reason AS pr, n.processing_substage AS sub, "
        "n.processing_substage_started_at AS ps, n.processing_attempts AS att, "
        "n.processing_llm_tasks_attempt AS llm",
        {"u": live},
    )[0]
    assert live_row["state"] == "PENDING"
    assert live_row["stage"] == "queued"
    assert live_row["progress"] == 0.0
    assert live_row["steps"] == 0
    assert live_row["owner"] is None
    assert live_row["lease"] is None
    assert live_row["heartbeat"] is not None
    assert live_row["error"] == "zero_extraction_reset"
    assert all(live_row[k] is None for k in ("ra", "tr", "fr", "pa", "pf", "pr", "sub", "ps"))
    assert live_row["att"] == 0
    assert live_row["llm"] == 0

    erased_row = repo.execute(
        "MATCH (n:Episodic {uuid: $u}) RETURN n.processing_state AS state, "
        "n.retry_after AS ra, n.transient_retries AS tr, n.fenced_requeues AS fr, "
        "n.retry_parked_at AS pa, n.retry_parked_for AS pf, n.retry_parked_reason AS pr, "
        "n.processing_substage AS sub, n.processing_substage_started_at AS ps, "
        "n.processing_attempts AS att, n.processing_llm_tasks_attempt AS llm",
        {"u": erased},
    )[0]
    assert erased_row["state"] == "READY"
    assert erased_row["ra"] is not None
    assert erased_row["tr"] == 4
    assert erased_row["fr"] == 3
    assert erased_row["pa"] is not None
    assert erased_row["pf"] == "backoff"
    assert erased_row["pr"] == "exhausted"
    assert erased_row["sub"] == "retry_parked"
    assert erased_row["ps"] is not None
    assert erased_row["att"] == 3
    assert erased_row["llm"] == 2
