"""Online tests for the embedding fingerprints the publish fence writes with the twin (#469 Phase 1).

Reuses the seed fixture and the fence driver of the dependency-fingerprint online tests.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.infrastructure.graphiti_request_log import (
    LOG_COMPLETE,
    LOG_INCOMPLETE,
    LOG_NOT_CAPTURED,
    GraphitiRequestLog,
)
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from tests.test_graphiti_dependency_fingerprints_online import (
    Seed,
    _drive,
    _fence,
)
from tests.test_graphiti_dependency_fingerprints_online import seed as _seed_fixture

pytestmark = [pytest.mark.online]

seed = _seed_fixture  # re-exported so pytest finds the fixture in this module

EMBED_FIELDS = (
    "ingest_graphiti_embed_status",
    "ingest_graphiti_embed_inputs_sha256",
    "ingest_graphiti_embed_vectors_sha256",
)
_RETURN = ", ".join(f"g.{f} AS {f}" for f in EMBED_FIELDS)


def _row(repo: Any, s: Seed) -> dict[str, Any] | None:
    rows = repo.execute(f"MATCH (g:Episodic {{uuid: $t}}) RETURN {_RETURN}", params={"t": s.twin})
    return dict(rows[0]) if rows else None


def _log_with_embeds() -> GraphitiRequestLog:
    log = GraphitiRequestLog()
    log.record_embeds(
        model="em", dimensions=4, base_url="http://e/v1", inputs=["a", "b"],
        vectors=[[0.0, 1.0, 2.0, 3.0], [1.0, 1.0, 1.0, 1.0]], source="network",
    )
    return log


def test_after_write_writes_the_embed_fields(test_neo4j_repo, seed) -> None:
    log = _log_with_embeds()
    _drive(test_neo4j_repo, _fence(seed, log), seed, [])
    summary = log.summary()
    assert _row(test_neo4j_repo, seed) == {
        "ingest_graphiti_embed_status": LOG_COMPLETE,
        "ingest_graphiti_embed_inputs_sha256": summary["embed_inputs_sha256"],
        "ingest_graphiti_embed_vectors_sha256": summary["embed_vectors_sha256"],
    }


def test_no_log_writes_not_captured_and_null_digests(test_neo4j_repo, seed) -> None:
    _drive(test_neo4j_repo, _fence(seed, None), seed, [])
    assert _row(test_neo4j_repo, seed) == {
        "ingest_graphiti_embed_status": LOG_NOT_CAPTURED,
        "ingest_graphiti_embed_inputs_sha256": None,
        "ingest_graphiti_embed_vectors_sha256": None,
    }


def test_incomplete_embeds_omit_the_digests(test_neo4j_repo, seed) -> None:
    log = _log_with_embeds()
    log.mark_embed_incomplete()
    _drive(test_neo4j_repo, _fence(seed, log), seed, [])
    assert _row(test_neo4j_repo, seed) == {
        "ingest_graphiti_embed_status": LOG_INCOMPLETE,
        "ingest_graphiti_embed_inputs_sha256": None,
        "ingest_graphiti_embed_vectors_sha256": None,
    }


def test_rolled_back_publish_leaves_no_embed_fields(test_neo4j_repo, seed) -> None:
    with pytest.raises(RuntimeError):
        _drive(test_neo4j_repo, _fence(seed, _log_with_embeds()), seed, [], then_raise=True)
    assert _row(test_neo4j_repo, seed) is None


def test_erasure_tombstone_removes_the_embed_fields(test_neo4j_repo, seed) -> None:
    _drive(test_neo4j_repo, _fence(seed, _log_with_embeds()), seed, [])
    before = _row(test_neo4j_repo, seed)
    assert all(before[f] is not None for f in EMBED_FIELDS)
    test_neo4j_repo.execute(
        "MATCH (g:Episodic {uuid: $t}) SET g.processing_state = 'PENDING', "
        "g.ingest_graphiti_replay_outcome = 'unavailable'",
        params={"t": seed.twin},
    )
    MemoryQueryRepository(test_neo4j_repo).delete_memory_with_scalar_cascade(
        seed.twin, operation_id=f"{seed.tag}-erase", scope_namespace=seed.ns
    )
    rows = test_neo4j_repo.execute(
        f"MATCH (g:Episodic {{uuid: $t}}) RETURN g.processing_substage AS stage, {_RETURN}",
        params={"t": seed.twin},
    )
    assert len(rows) == 1  # the tombstone is kept
    row = dict(rows[0])
    assert row.pop("stage") == "deleted_by_user"
    assert row == dict.fromkeys(EMBED_FIELDS)
