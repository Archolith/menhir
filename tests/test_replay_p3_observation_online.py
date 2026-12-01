"""Online tests: namespace erasure raises the observation floor and drops purged rows (#469 P3)."""

from __future__ import annotations

import sqlite3
import uuid as uuidlib
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.graphiti_observation import GraphitiObservation
from menhir.infrastructure import graphiti_observation_store as store
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import ErasureCoordinator

pytestmark = [pytest.mark.online]


def _obs(ns: str, capture_id: str) -> GraphitiObservation:
    return GraphitiObservation(namespace=ns, source_episode_uuid="src", capture_id=capture_id)


def _count(db: Path, table: str) -> int:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def test_namespace_erase_drops_observations_and_seals_the_floor(test_neo4j_repo: Any, tmp_path: Path) -> None:
    repo = test_neo4j_repo
    tag = f"p3-{uuidlib.uuid4().hex[:10]}"
    ns, other_ns = f"{tag}-a", f"{tag}-b"
    q = str(uuidlib.uuid4())
    db = tmp_path / "p3.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    coord = ErasureCoordinator(
        graph_adapter=MemoryGraphAdapter(neo4j=repo),
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    repo.execute(
        "CREATE (:Episodic {uuid:$q, group_id:$ns, namespace:$ns, processing_state:'READY', "
        "content:'memory', test_tag:$tag})",
        params={"q": q, "ns": ns, "tag": tag},
    )
    try:
        mine = store.stage(_obs(ns, "c1"), [store.ObservationSubject(q, "source")], [], 0, db_path=db)
        kept = store.stage(
            _obs(other_ns, "c1"), [store.ObservationSubject("elsewhere", "source")], [], 0, db_path=db
        )
        out = coord.erase_namespace(ns)
        assert out.get("reason") != "residual_content", out
        assert store.read(ns, None, mine, db_path=db) is None
        assert _count(db, "graphiti_observations") == 1
        assert store.read(other_ns, None, kept, db_path=db) is not None
        conn = sqlite3.connect(db)
        try:
            floor = conn.execute(
                "SELECT epoch FROM erasure_namespace_floor WHERE namespace = ?", (ns,)
            ).fetchone()
        finally:
            conn.close()
        assert floor is not None and floor[0] >= 1
        with pytest.raises(store.StageRefused):
            store.stage(_obs(ns, "late"), [store.ObservationSubject("x", "source")], [], 0, db_path=db)
    finally:
        repo.execute(
            "MATCH (n) WHERE n.test_tag = $t OR n.namespace_key IN [$a, $b] "
            "OR n.subject_uuid = $q DETACH DELETE n",
            params={"t": tag, "a": ns, "b": other_ns, "q": q},
        )
