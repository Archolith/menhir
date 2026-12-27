"""Online proof that a namespace erase purges sidecar history of departed items (#895).

Runs only with ``--run-online``: each behaviour is checked against the stood-up TEST Neo4j
(:7688) and against the embedded FalkorDB, through the real ``ErasureCoordinator`` and a real
per-test SQLite sidecar.
"""

from __future__ import annotations

import json
import sqlite3
import uuid as uuidlib
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from menhir.domain import merge_snapshot as ms
from menhir.infrastructure.departed_subjects import (
    KIND_NODE,
    Departure,
    record_departures,
)
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.delete_coordinator import DeleteCoordinator
from menhir.services.erasure_coordinator import (
    ERASED,
    GRAPH_ALREADY_ABSENT,
    ErasureCoordinator,
)
from menhir.services.saga_reconcile_outcomes import REPLAYED
from tests._falkor_indexes import build_installed_indexes
from tests.erasure_retry_claim import claim_for_retry

pytestmark = pytest.mark.online

_SUCCESS = (ERASED, GRAPH_ALREADY_ABSENT)


class _Rig:
    def __init__(self, repo: Any, tmp_path: Path) -> None:
        self.repo = repo
        self.ns = f"departed-{uuidlib.uuid4().hex[:8]}"
        self.other = f"{self.ns}-other"
        self.db = tmp_path / "departed.db"
        McpTelemetryStore(db_path=self.db)._ensure_ready()
        self.adapter = MemoryGraphAdapter(neo4j=repo)
        self.journal = GraphOperationsJournal(db_path=self.db)
        self.coord = ErasureCoordinator(
            graph_adapter=self.adapter,
            journal=self.journal,
            subjects=ErasureSubjectStore(db_path=self.db),
        )
        self.deleter = DeleteCoordinator(graph_adapter=self.adapter, journal=self.journal)

    def sql(self, query: str, *params: Any) -> list[tuple[Any, ...]]:
        with closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute(query, params).fetchall()

    def row(self) -> dict[str, Any]:
        rows = self.sql(
            "SELECT op_id FROM graph_operations WHERE operation_kind = 'EXPLICIT_ERASURE'"
        )
        assert len(rows) == 1
        row = self.journal.get(str(rows[0][0]))
        assert row is not None
        return row

    def replay(self) -> str:
        claim_for_retry(self.journal)
        row = self.row()
        return str(self.coord.replay_prepared_row(row, owner_token=row["owner_token"])[0])


@pytest.fixture(params=["neo4j", "falkor"])
def rig(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_Rig]:
    if request.param == "neo4j":
        yield _Rig(request.getfixturevalue("test_neo4j_repo"), tmp_path)
    else:
        pytest.importorskip("redislite.falkordb_client")
        repo = FalkorLiteRepository(
            tmp_path / "departed.rdb", database="menhir_departed_erase_test"
        )
        try:
            build_installed_indexes(repo)
            yield _Rig(repo, tmp_path)
        finally:
            repo.close(force=True)


def _sql(db: Path, query: str, *params: Any) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(db)) as conn, conn:
        return conn.execute(query, params).fetchall()


def _seed_revision(db: Path, node_uuid: str, canary: str) -> None:
    _sql(
        db,
        "INSERT INTO memory_revisions "
        "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
        "VALUES (?,?,?,?,?,?)",
        "2026-01-01T00:00:00Z", node_uuid, "content", canary, canary, "test",
    )


def _revision_text(db: Path, node_uuid: str) -> str:
    rows = _sql(
        db,
        "SELECT old_value, new_value FROM memory_revisions WHERE node_uuid = ?",
        node_uuid,
    )
    return " ".join(str(value) for row in rows for value in row if value)


def _seed_lifecycle_action(db: Path, node_uuid: str, canary: str) -> None:
    _sql(
        db,
        "INSERT INTO lifecycle_actions (recorded_at, action, node_uuid, trigger, notes) "
        "VALUES (?,?,?,?,?)",
        "2026-01-01T00:00:00Z", "action", node_uuid, "manual", canary,
    )


def _lifecycle_notes(db: Path, node_uuid: str) -> str:
    rows = _sql(db, "SELECT notes FROM lifecycle_actions WHERE node_uuid = ?", node_uuid)
    return " ".join(str(row[0]) for row in rows if row[0])


def _seed_failure_event(db: Path, episode_uuid: str, canary: str) -> None:
    _sql(
        db,
        "INSERT INTO failure_events "
        "(recorded_at, operation, episode_uuid, error, details_json) "
        "VALUES (?,?,?,?,?)",
        "2026-01-01T00:00:00Z", "enrich", episode_uuid, canary,
        json.dumps({"detail": canary}),
    )


def _failure_text(db: Path, episode_uuid: str) -> str:
    rows = _sql(
        db,
        "SELECT error, details_json FROM failure_events WHERE episode_uuid = ?",
        episode_uuid,
    )
    return " ".join(str(value) for row in rows for value in row if value)


def _seed_merge_audit(
    db: Path, absorbed_uuid: str, namespace: str, canary: str
) -> None:
    entry = {
        "absorbed_uuid": absorbed_uuid,
        "survivor_uuid": f"survivor-{absorbed_uuid}",
        "labels": ["Entity"],
        "properties": {
            "uuid": absorbed_uuid,
            "namespace": namespace,
            "content": canary,
        },
    }
    _sql(
        db,
        "INSERT INTO merge_audit "
        "(recorded_at, survivor_uuid, absorbed_uuid, similarity, snapshot_json, "
        "absorbed_namespace) VALUES (?,?,?,?,?,?)",
        "2026-01-01T00:00:00Z", f"survivor-{absorbed_uuid}", absorbed_uuid, 0.9,
        json.dumps(entry), namespace,
    )


def _merge_snapshot(db: Path, absorbed_uuid: str) -> str:
    rows = _sql(
        db,
        "SELECT snapshot_json FROM merge_audit WHERE absorbed_uuid = ?",
        absorbed_uuid,
    )
    return str(rows[0][0] or "") if rows else ""


def _encoded_node(uuid: str, namespace: str, canary: str) -> dict[str, object]:
    return ms.encode_node(
        uuid=uuid,
        labels=["Entity"],
        properties={"uuid": uuid, "namespace": namespace, "content": canary},
        relationships=[],
    )


def _seed_legacy_delete(
    db: Path, op_id: str, subject_uuid: str, namespace: str, canary: str
) -> None:
    raw = json.dumps(
        {
            "schema_version": ms.SCHEMA_VERSION,
            "nodes": {subject_uuid: _encoded_node(subject_uuid, namespace, canary)},
            "newly_unreferenced_evidence": [],
        }
    )
    _sql(
        db,
        "INSERT INTO graph_operations "
        "(op_id, operation_kind, request_json, before_snapshot_json, state, "
        "created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        op_id, "ENTITY_DELETE", "{}", raw, "COMMITTED",
        "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z",
    )
    _sql(
        db,
        "INSERT OR IGNORE INTO graph_operation_subjects (op_id, subject_uuid) VALUES (?,?)",
        op_id, subject_uuid,
    )


def _journal_snapshot_text(db: Path, op_id: str) -> str:
    rows = _sql(
        db,
        "SELECT before_snapshot_json FROM graph_operations WHERE op_id = ?",
        op_id,
    )
    return str(rows[0][0] or "") if rows else ""


def _subject_rows(db: Path, op_id: str) -> set[tuple[str, str]]:
    return {
        (str(row[0]), str(row[1]))
        for row in _sql(
            db,
            "SELECT subject_type, subject_value FROM erasure_subjects WHERE op_id = ?",
            op_id,
        )
    }


def _uid(rig: _Rig, name: str) -> str:
    return f"{rig.ns}-{name}-{uuidlib.uuid4().hex[:8]}"


def _entity(rig: _Rig, name: str, *, ns: str, content: str | None = None) -> str:
    uuid = _uid(rig, name)
    rig.repo.execute(
        "CREATE (n:Entity {uuid: $u, name: $name, content: $content, "
        "namespace: $ns, group_id: $ns})",
        params={"u": uuid, "name": name, "content": content or uuid, "ns": ns},
    )
    return uuid


def _episode(
    rig: _Rig,
    name: str,
    *,
    ns: str,
    reserved: list[str] | None = None,
    resolved: str | None = None,
    state: str = "DONE",
) -> str:
    uuid = _uid(rig, name)
    rig.repo.execute(
        "CREATE (n:Episodic {uuid: $u, namespace: $ns, group_id: $ns, "
        "processing_state: $state}) "
        "SET n.reserved_twin_uuids = $t, n.resolved_episode_uuid = $r",
        params={
            "u": uuid,
            "ns": ns,
            "state": state,
            "t": list(reserved or []),
            "r": resolved,
        },
    )
    return uuid


def _exists(repo: Any, label: str, uuid: str) -> bool:
    rows = repo.execute(
        f"MATCH (n:{label} {{uuid: $u}}) RETURN n.uuid AS u", params={"u": uuid}
    )
    return bool(rows)


def _edge_exists(repo: Any, uuid: str) -> bool:
    rows = repo.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r.uuid AS u", params={"u": uuid}
    )
    return bool(rows)


def test_c1_departed_item_merge_and_backfill_history_is_purged(rig: _Rig) -> None:
    item = _entity(rig, "item", ns=rig.ns, content="CANARY-ITEM-TEXT")
    absorbed = _entity(rig, "absorbed", ns=rig.ns, content="CANARY-ABSORBED-TEXT")
    item_delete = rig.deleter.delete_entity(item)
    assert item_delete["deleted"] == [item]
    item_delete_op = str(item_delete["op_id"])
    assert "CANARY-ITEM-TEXT" in _journal_snapshot_text(rig.db, item_delete_op)

    _seed_revision(rig.db, item, "CANARY-ITEM-REV")
    _seed_lifecycle_action(rig.db, item, "CANARY-ITEM-NOTE")
    _seed_failure_event(rig.db, item, "CANARY-ITEM-FAIL")
    _seed_revision(rig.db, absorbed, "CANARY-ABSORBED-REV")
    _seed_merge_audit(rig.db, absorbed, rig.ns, "CANARY-ABSORBED-MERGE")
    assert "CANARY-ABSORBED-MERGE" in _merge_snapshot(rig.db, absorbed)
    rig.repo.execute(
        "MATCH (n:Entity {uuid: $u}) DETACH DELETE n", params={"u": absorbed}
    )
    assert not _exists(rig.repo, "Entity", absorbed)
    assert rig.sql(
        "SELECT 1 FROM departed_subjects WHERE subject_uuid = ?", absorbed
    ) == []

    old = _entity(rig, "old", ns=rig.ns, content="CANARY-OLD-TEXT")
    rig.repo.execute(
        "MATCH (n:Entity {uuid: $u}) DETACH DELETE n", params={"u": old}
    )
    _seed_legacy_delete(rig.db, "legacy-delete", old, rig.ns, "CANARY-OLD-SNAPSHOT")
    _seed_revision(rig.db, old, "CANARY-OLD-REV")
    assert rig.sql("SELECT 1 FROM departed_subjects WHERE subject_uuid = ?", old) == []
    assert "CANARY-OLD-SNAPSHOT" in _journal_snapshot_text(rig.db, "legacy-delete")

    out = rig.coord.erase_namespace(rig.ns)

    assert out["reason"] in _SUCCESS
    assert _revision_text(rig.db, item) == ""
    assert _lifecycle_notes(rig.db, item) == ""
    assert "CANARY-ITEM-FAIL" not in _failure_text(rig.db, item)
    assert _journal_snapshot_text(rig.db, item_delete_op) == ""
    assert _revision_text(rig.db, absorbed) == ""
    assert "CANARY-ABSORBED-MERGE" not in _merge_snapshot(rig.db, absorbed)
    assert _revision_text(rig.db, old) == ""
    assert _journal_snapshot_text(rig.db, "legacy-delete") == ""


@pytest.mark.parametrize("point", ["before_delete", "after_delete"])
def test_c2_replay_after_crash_purges_departed_history_and_spares_other_namespace(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    item = _entity(rig, "departed", ns=rig.ns, content="CANARY-DEPARTED")
    assert rig.deleter.delete_entity(item)["deleted"] == [item]
    live = _entity(rig, "live", ns=rig.ns, content="CANARY-LIVE")
    keep = _entity(rig, "keep", ns=rig.other, content="CANARY-KEEP")
    _seed_revision(rig.db, item, "CANARY-DEPARTED-REV")

    if point == "before_delete":
        real_delete = rig.adapter.delete_namespace
        calls = {"n": 0}

        def fail_before_delete(*args: Any, **kwargs: Any) -> Any:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("injected crash before delete")
            return real_delete(*args, **kwargs)

        monkeypatch.setattr(rig.adapter, "delete_namespace", fail_before_delete)
    else:
        real_record = rig.journal.record_graph_step_finished
        calls = {"n": 0}

        def fail_after_delete(*args: Any, **kwargs: Any) -> Any:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("injected crash after delete")
            return real_record(*args, **kwargs)

        monkeypatch.setattr(rig.journal, "record_graph_step_finished", fail_after_delete)

    with pytest.raises(RuntimeError, match="injected crash"):
        rig.coord.erase_namespace(rig.ns)

    row = rig.row()
    assert row["state"] == "PREPARED"
    assert ("DEPARTED_UUID", item) in _subject_rows(rig.db, str(row["op_id"]))
    assert _exists(rig.repo, "Entity", live) is (point == "before_delete")
    assert _revision_text(rig.db, item) != ""

    assert rig.replay() == REPLAYED

    assert rig.row()["state"] == "COMMITTED"
    assert _revision_text(rig.db, item) == ""
    assert not _exists(rig.repo, "Entity", live)
    assert _exists(rig.repo, "Entity", keep)


def test_c5_departure_recorded_in_a_but_live_in_b_keeps_history_until_b_is_erased(
    rig: _Rig,
) -> None:
    item = _entity(rig, "travelled", ns=rig.other, content="CANARY-TRAVELLED")
    record_departures([Departure(item, rig.ns, KIND_NODE)], db_path=rig.db)
    _seed_revision(rig.db, item, "CANARY-TRAVELLED-REV")

    rig.coord.erase_namespace(rig.ns)

    assert "CANARY-TRAVELLED-REV" in _revision_text(rig.db, item)
    assert _exists(rig.repo, "Entity", item)

    rig.coord.erase_namespace(rig.other)

    assert _revision_text(rig.db, item) == ""
    assert not _exists(rig.repo, "Entity", item)


def test_c6_fact_edge_and_pending_episode_in_another_namespace_keep_history(
    rig: _Rig,
) -> None:
    left = _entity(rig, "left", ns=rig.other)
    right = _entity(rig, "right", ns=rig.other)
    edge = _uid(rig, "edge")
    rig.repo.execute(
        "MATCH (s:Entity {uuid: $s}), (t:Entity {uuid: $t}) "
        "CREATE (s)-[:RELATES_TO {uuid: $e, fact: 'fact', episodes: [], "
        "group_id: $ns, namespace: $ns}]->(t)",
        params={"s": left, "t": right, "e": edge, "ns": rig.other},
    )
    pending = _episode(rig, "pending", ns=rig.other, state="READY")
    # Recorded as having left the erased namespace, so only the liveness check spares it. Fact
    # edges are never recorded as departures.
    record_departures([Departure(pending, rig.ns, KIND_NODE)], db_path=rig.db)
    _seed_revision(rig.db, edge, "CANARY-EDGE")
    _seed_failure_event(rig.db, pending, "CANARY-PENDING")

    rig.coord.erase_namespace(rig.ns)

    assert "CANARY-EDGE" in _revision_text(rig.db, edge)
    assert "CANARY-PENDING" in _failure_text(rig.db, pending)
    assert _edge_exists(rig.repo, edge)
    assert _exists(rig.repo, "Episodic", pending)


def test_c7_reserved_twin_and_resolved_episode_gone_from_graph_are_purged(
    rig: _Rig,
) -> None:
    twin = _uid(rig, "twin")
    resolved = _uid(rig, "resolved")
    queue = _episode(
        rig, "queue", ns=rig.ns, reserved=[twin], resolved=resolved, state="READY"
    )
    unrelated = _entity(rig, "unrelated", ns=rig.other)

    assert set(rig.adapter.namespace_reserved_episode_uuids(rig.ns)) == {twin, resolved}
    assert rig.adapter.live_node_uuids([unrelated, twin, resolved]) == {unrelated}

    _seed_revision(rig.db, twin, "CANARY-TWIN")
    _seed_revision(rig.db, resolved, "CANARY-RESOLVED-REV")
    _seed_failure_event(rig.db, resolved, "CANARY-RESOLVED-FAIL")

    out = rig.coord.erase_namespace(rig.ns)

    assert out["reason"] in _SUCCESS
    rows = _subject_rows(rig.db, str(out["op_id"]))
    assert ("DEPARTED_UUID", twin) in rows
    assert ("DEPARTED_UUID", resolved) in rows
    assert _revision_text(rig.db, twin) == ""
    assert _revision_text(rig.db, resolved) == ""
    assert "CANARY-RESOLVED-FAIL" not in _failure_text(rig.db, resolved)
    assert not _exists(rig.repo, "Episodic", queue)
