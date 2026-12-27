"""Online end-to-end proof of the unmatched-history clear (#895 PR 3).

Runs only with ``--run-online``: the clear asks the live TEST Neo4j (:7688) and the embedded
FalkorDB which uuids are still in the graph, and blanks only the sidecar rows whose uuids are
gone.
"""

from __future__ import annotations

import sqlite3
import threading
import uuid as uuidlib
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.erasure import ERASED_MARKER
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.pending_actions import PendingActionStore
from menhir.infrastructure.telemetry import McpTelemetryStore, default_telemetry_db_path
from menhir.services.unmatched_history_clear import run_unmatched_history_clear
from tests._falkor_indexes import build_installed_indexes

pytestmark = pytest.mark.online

_CANARY = "CANARY-unmatched-history-text-online"
_OLDEST = "2000-01-01T00:00:00Z"


class _Rig:
    def __init__(self, repo: Any, prefix: str) -> None:
        self.repo = repo
        self.adapter = MemoryGraphAdapter(neo4j=repo)
        self.prefix = prefix

    def uid(self, name: str) -> str:
        # The clear only treats values that parse as uuids as keys.
        return str(uuidlib.uuid5(uuidlib.NAMESPACE_OID, f"{self.prefix}-{name}"))


@pytest.fixture(params=["neo4j", "falkor"])
def rig(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_Rig]:
    prefix = f"unmatched-clear-{uuidlib.uuid4().hex[:8]}"
    if request.param == "neo4j":
        yield _Rig(request.getfixturevalue("test_neo4j_repo"), prefix)
    else:
        pytest.importorskip("redislite.falkordb_client")
        repo = FalkorLiteRepository(
            tmp_path / "unmatched_clear.rdb",
            database="menhir_unmatched_history_clear_test",
        )
        try:
            build_installed_indexes(repo)
            yield _Rig(repo, prefix)
        finally:
            repo.close(force=True)


def _entity(rig: _Rig, uuid: str, *, ns: str, created_at: str) -> None:
    rig.repo.execute(
        "CREATE (n:Entity {uuid: $u, namespace: $ns, group_id: $ns, created_at: $at})",
        params={"u": uuid, "ns": ns, "at": created_at},
    )


def _relationship(rig: _Rig, left: str, right: str, edge: str, *, rel_type: str) -> None:
    rig.repo.execute(
        f"MATCH (a:Entity {{uuid: $a}}), (b:Entity {{uuid: $b}}) "
        f"CREATE (a)-[r:{rel_type} {{uuid: $edge}}]->(b)",
        params={"a": left, "b": right, "edge": edge},
    )


def _prepare_sidecar() -> Path:
    db_path = Path(default_telemetry_db_path())
    GraphOperationsJournal(db_path=db_path)._ensure_ready()
    McpTelemetryStore(db_path=db_path)._ensure_ready()
    PendingActionStore(db_path=db_path)._ensure_ready()
    ErasureSubjectStore(db_path=db_path).ensure_ready()
    return db_path


def _insert_revision(db_path: Path, node_uuid: str, recorded_at: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO memory_revisions (recorded_at, node_uuid, field, old_value, "
            "new_value, changed_by) VALUES (?, ?, 'content', ?, ?, 'ingest')",
            (recorded_at, node_uuid, _CANARY, _CANARY),
        )
        conn.commit()
    finally:
        conn.close()


def _revision_rows(db_path: Path, uuids: list[str]) -> dict[str, tuple[object, object]]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT node_uuid, old_value, new_value FROM memory_revisions "
            f"WHERE node_uuid IN ({','.join('?' for _ in uuids)})",
            uuids,
        ).fetchall()
    finally:
        conn.close()
    return {str(row[0]): (row[1], row[2]) for row in rows}


def _done_at(db_path: Path) -> object:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT done_at FROM unmatched_history_clear WHERE id = 1").fetchone()
    finally:
        conn.close()
    return None if row is None else row[0]


def _age_the_claim(db_path: Path) -> None:
    claimed = datetime.now(timezone.utc) - timedelta(hours=25)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE unmatched_history_clear SET started_at = ?, cutoff = ? WHERE id = 1",
            (claimed.isoformat(), (claimed - timedelta(hours=1)).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


def _is_blank(value: object) -> bool:
    return value in (None, "", ERASED_MARKER)


def test_clear_keeps_live_rows_and_blanks_dead_uuids(rig: _Rig) -> None:
    # Random, like a real item's: a name-derived uuid does not prove this is the right graph.
    live_node = str(uuidlib.uuid4())
    other_node = rig.uid("other-node")
    live_edge = rig.uid("live-edge")
    dead_node = rig.uid("dead-node")
    dead_edge = rig.uid("dead-edge")
    _entity(rig, live_node, ns=rig.prefix, created_at=_OLDEST)
    _entity(rig, other_node, ns=rig.prefix, created_at=_OLDEST)
    _relationship(rig, live_node, other_node, live_edge, rel_type="RELATES_TO")

    db_path = _prepare_sidecar()
    recorded_at = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    uuids = [live_node, live_edge, dead_node, dead_edge]
    for node_uuid in uuids:
        _insert_revision(db_path, node_uuid, recorded_at)

    # The first start only claims the clear; one at least a day later may run it.
    status = run_unmatched_history_clear(rig.adapter, db_path, stop=threading.Event())
    assert status == "not_due"
    assert set(_revision_rows(db_path, uuids).values()) == {(_CANARY, _CANARY)}
    _age_the_claim(db_path)

    status = run_unmatched_history_clear(rig.adapter, db_path, stop=threading.Event())

    assert status == "done"
    rows = _revision_rows(db_path, uuids)
    for live_uuid in (live_node, live_edge):
        assert rows[live_uuid] == (_CANARY, _CANARY)
    for dead_uuid in (dead_node, dead_edge):
        assert all(_is_blank(value) for value in rows[dead_uuid])
    assert _done_at(db_path) is not None
