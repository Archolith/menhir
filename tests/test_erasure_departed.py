"""#895 counterexamples: a namespace erase purges history of items that already left it.

Real SQLite sidecars under ``tmp_path`` and fake graph adapters only. The fence rig is
reused from ``tests/test_erasure_attempt_wiring.py`` where an attempt's relist matters.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from menhir.domain import merge_snapshot as ms
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.departed_subjects import (
    KIND_NODE,
    Departure,
    departures_from_node,
    ensure_schema,
    record_departures,
)
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.namespace_erase_members import NamespaceMembers, member_hash
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services import erasure_coordinator, erasure_departed
from menhir.services.erasure_coordinator import (
    ERASED,
    GRAPH_ALREADY_ABSENT,
    MEMBERSHIP_CAPTURE_FAILED,
    NOTHING_TO_ERASE,
    ErasureCoordinator,
)
from menhir.services.saga_reconcile_outcomes import REPLAYED
from tests.test_erasure_attempt_wiring import KEY as WIRE_KEY
from tests.test_erasure_attempt_wiring import _Rig as WireRig

pytestmark = [pytest.mark.unit]

_LEGACY_SEED_GUARDS = (
    "trg_cf165_mcp_missing_lineage",
    "trg_cf165_merge_infer_lineage",
    "trg_cf165_merge_drop_unowned",
    "trg_cf165_recall_reason_insert",
    "trg_cf165_recall_reason_update",
)
_SUCCESS = (ERASED, GRAPH_ALREADY_ABSENT)


class _Adapter:
    """A graph whose membership, liveness and reserved uuids the test controls."""

    def __init__(
        self,
        *,
        members: list[str] | None = None,
        live: set[str] | None = None,
        reserved: list[str] | None = None,
    ) -> None:
        self.members = list(members or [])
        self.live = set(live or ())
        self.reserved = list(reserved or [])
        self.deleted_namespaces: list[str] = []
        self.delete_calls: list[tuple[str, str | None]] = []
        self.live_calls: list[list[str]] = []

    def capture_namespace_uuids(self, group_id: str, *, namespace: str | None = None):
        return list(self.members)

    def capture_namespace_members(self, group_id: str, *, namespace: str | None = None):
        return NamespaceMembers(
            frozenset(self.members),
            frozenset(member_hash(f"uuid|{u}") for u in self.members),
            0,
        )

    def live_node_uuids(self, uuids: list[str]) -> set[str]:
        self.live_calls.append(list(uuids))
        return set(uuids) & self.live

    def namespace_reserved_episode_uuids(self, group_id: str, *, namespace: str | None = None):
        return list(self.reserved)

    def delete_namespace(self, group_id: str, *, namespace: str | None = None, attempt=None):
        self.deleted_namespaces.append(group_id)
        self.delete_calls.append((group_id, namespace))
        return len(self.members)


def _coordinator(db: Path, adapter: Any) -> ErasureCoordinator:
    coord = ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    with sqlite3.connect(db) as conn:
        for trigger in _LEGACY_SEED_GUARDS:
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        conn.commit()
    return coord


def _fresh(tmp_path: Path, adapter: Any) -> tuple[ErasureCoordinator, Path]:
    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    return _coordinator(db, adapter), db


def _seed_revision(db: Path, node_uuid: str, canary: str = "secret") -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO memory_revisions "
            "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
            "VALUES (?,?,?,?,?,?)",
            ("t", node_uuid, "content", canary, canary, "test"),
        )


def _revision_text(db: Path, node_uuid: str) -> str:
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT old_value, new_value FROM memory_revisions WHERE node_uuid = ?",
            (node_uuid,),
        ).fetchone()
    return " ".join(str(v) for v in (row or ()) if v)


def _seed_lifecycle_action(db: Path, node_uuid: str, canary: str) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO lifecycle_actions (recorded_at, action, node_uuid, trigger, notes) "
            "VALUES (?,?,?,?,?)",
            ("t", "action", node_uuid, "manual", canary),
        )


def _seed_failure_event(db: Path, episode_uuid: str, canary: str) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO failure_events "
            "(recorded_at, operation, episode_uuid, error, details_json) "
            "VALUES (?,?,?,?,?)",
            ("t", "enrich", episode_uuid, canary, json.dumps({"detail": canary})),
        )


def _seed_merge_audit(db: Path, absorbed_uuid: str, canary: str) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO merge_audit "
            "(recorded_at, survivor_uuid, absorbed_uuid, similarity, snapshot_json) "
            "VALUES (?,?,?,?,?)",
            ("t", "survivor", absorbed_uuid, 0.9, json.dumps({"content": canary})),
        )


def _encoded_node(uuid: str, namespace: str) -> dict[str, object]:
    return ms.encode_node(
        uuid=uuid,
        labels=["Entity"],
        properties={"uuid": uuid, "namespace": namespace},
        relationships=[],
    )


def _seed_journal_snapshot(
    db: Path,
    op_id: str,
    subject_uuid: str,
    canary: str,
    *,
    state: str = "COMMITTED",
    snapshot: str | None = None,
) -> None:
    raw = snapshot if snapshot is not None else json.dumps({"content": canary})
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO graph_operations "
            "(op_id, operation_kind, request_json, before_snapshot_json, state, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (op_id, "ENTITY_DELETE", "{}", raw, state, "t", "t"),
        )
        conn.execute(
            "INSERT OR IGNORE INTO graph_operation_subjects (op_id, subject_uuid) "
            "VALUES (?,?)",
            (op_id, subject_uuid),
        )


def _journal_snapshot_text(db: Path, op_id: str) -> str:
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT before_snapshot_json FROM graph_operations WHERE op_id = ?", (op_id,)
        ).fetchone()
    return str(row[0] or "") if row else ""


def _departed_rows(db: Path) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(
            "SELECT subject_uuid, namespace FROM departed_subjects ORDER BY subject_uuid, namespace"
        ).fetchall()


def _subject_rows(db: Path, op_id: str) -> list[tuple[str, str]]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(
            "SELECT subject_type, subject_value FROM erasure_subjects WHERE op_id = ?",
            (op_id,),
        ).fetchall()


def _counts(db: Path) -> dict[str, int]:
    tables = (
        "departed_subjects",
        "departed_subjects_backfill",
        "erasure_subjects",
        "graph_operations",
    )
    out: dict[str, int] = {}
    with closing(sqlite3.connect(db)) as conn:
        for table in tables:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            out[table] = (
                int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                if exists
                else 0
            )
    return out


# ---------------------------------------------------------------- C1


def test_c1_departed_item_history_is_purged_by_namespace_erase(tmp_path: Path) -> None:
    item = "departed-item"
    coord, db = _fresh(tmp_path, _Adapter())
    record_departures([Departure(item, "ns-a", KIND_NODE)], db_path=db)
    _seed_revision(db, item, "CANARY-REV")
    _seed_lifecycle_action(db, item, "CANARY-NOTE")
    _seed_failure_event(db, item, "CANARY-FAIL")
    _seed_journal_snapshot(db, "old-delete", item, "CANARY-SNAP")

    out = coord.erase_namespace("ns-a")

    assert out["reason"] in _SUCCESS
    assert _revision_text(db, item) == ""
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT notes FROM lifecycle_actions WHERE node_uuid = ?", (item,)
        ).fetchone()[0] is None
        error, details = conn.execute(
            "SELECT error, details_json FROM failure_events WHERE episode_uuid = ?", (item,)
        ).fetchone()
    assert "CANARY-FAIL" not in f"{error} {details}"
    assert _journal_snapshot_text(db, "old-delete") == ""
    assert ("DEPARTED_UUID", item) in _subject_rows(db, out["op_id"])
    assert coord.subjects.count_unpurged(out["op_id"]) == 0


def test_c1_absorbed_node_and_backfill_only_row_are_purged(tmp_path: Path) -> None:
    absorbed = "absorbed-node"
    old = "backfill-only"
    coord, db = _fresh(tmp_path, _Adapter())
    record_departures([Departure(absorbed, "ns-a", KIND_NODE)], db_path=db)
    _seed_merge_audit(db, absorbed, "CANARY-ABSORBED")
    _seed_revision(db, absorbed, "CANARY-REV")
    # This older journal row has no departed_subjects row: only the backfill scan finds it.
    _seed_journal_snapshot(
        db,
        "legacy-delete",
        old,
        "",
        snapshot=json.dumps({"nodes": {old: _encoded_node(old, "ns-b")}}),
    )
    _seed_revision(db, old, "CANARY-OLD")

    assert coord.erase_namespace("ns-a")["reason"] in _SUCCESS
    assert "CANARY-ABSORBED" not in _journal_snapshot_text(db, "legacy-delete")
    with closing(sqlite3.connect(db)) as conn:
        snapshot = conn.execute(
            "SELECT snapshot_json FROM merge_audit WHERE absorbed_uuid = ?", (absorbed,)
        ).fetchone()[0]
    assert "CANARY-ABSORBED" not in str(snapshot or "")
    assert _revision_text(db, absorbed) == ""
    assert _revision_text(db, old) != ""  # ns-b was not erased yet

    assert coord.erase_namespace("ns-b")["reason"] in _SUCCESS
    assert _revision_text(db, old) == ""
    assert _journal_snapshot_text(db, "legacy-delete") == ""
    assert any(
        uuid == old and namespace == "ns-b" for uuid, namespace in _departed_rows(db)
    )


# ---------------------------------------------------------------- C2


@pytest.mark.parametrize("point", ["before_delete", "after_delete"])
def test_c2_replay_after_crash_finishes_and_never_deletes_departed_uuid(
    tmp_path: Path, point: str
) -> None:
    rig = WireRig(tmp_path)
    departed = "gone-item"
    rig.sql(
        "INSERT INTO departed_subjects (subject_uuid, namespace, kind, recorded_at) "
        "VALUES (?,?,?,?)",
        departed, WIRE_KEY, KIND_NODE, "t",
    )
    rig.sql(
        "INSERT INTO memory_revisions "
        "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
        "VALUES (?,?,?,?,?,?)",
        "t", departed, "content", "CANARY", "CANARY", "test",
    )

    def fail() -> None:
        raise RuntimeError("injected crash")

    rig.graph.hooks[point] = fail
    with pytest.raises(RuntimeError, match="injected crash"):
        rig.erase("namespace")
    op_id = rig.row()["op_id"]
    assert rig.row()["state"] == "PREPARED"
    assert ("DEPARTED_UUID", departed) in _subject_rows(rig.db, op_id)

    rig.graph.hooks.clear()
    assert rig.replay() == REPLAYED

    assert _revision_text(rig.db, departed) == ""
    assert rig.row()["state"] == "COMMITTED"
    assert ("NODE_UUID", departed) not in _subject_rows(rig.db, op_id)
    for attempt in rig.graph.attempts:
        if attempt.members is not None:
            assert departed not in attempt.members.node_uuids
    assert departed not in str(rig.graph.events)


# ---------------------------------------------------------------- C3


def test_c3_item_leaving_between_capture_and_relist_is_still_covered(tmp_path: Path) -> None:
    rig = WireRig(tmp_path)
    # First capture (capture_namespace_uuids) sees n-1; the pre-PREPARE listing still does;
    # the relist after the seal no longer does because the node left in between.
    rig.graph.member_lists = [["n-1"], []]
    rig.sql(
        "INSERT INTO memory_revisions "
        "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
        "VALUES (?,?,?,?,?,?)",
        "t", "n-1", "content", "CANARY", "CANARY", "test",
    )

    out = rig.erase("namespace")

    assert out["reason"] == ERASED
    assert rig.subjects("NODE_UUID") == {"n-1"}
    assert _revision_text(rig.db, "n-1") == ""


# ---------------------------------------------------------------- C4


def _wire_live(rig: WireRig, *, fail_at: int | None) -> dict[str, Any]:
    state = {"calls": 0}

    def live(uuids: list[str]) -> set[str]:
        state["calls"] += 1
        if fail_at is not None and state["calls"] == fail_at:
            raise RuntimeError("liveness read failed SECRET")
        return set()

    rig.graph.live_node_uuids = live
    return state


def test_c4_post_seal_liveness_failure_keeps_fence_and_retry_succeeds(
    tmp_path: Path,
) -> None:
    rig = WireRig(tmp_path)
    departed = "gone-item"
    record_departures([Departure(departed, WIRE_KEY, KIND_NODE)], db_path=rig.db)
    rig.sql(
        "INSERT INTO memory_revisions "
        "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
        "VALUES (?,?,?,?,?,?)",
        "t", departed, "content", "CANARY", "CANARY", "test",
    )
    state = _wire_live(rig, fail_at=2)

    with pytest.raises(RuntimeError, match="liveness read failed"):
        rig.erase("namespace")

    op_id = rig.row()["op_id"]
    assert rig.row()["state"] == "PREPARED"
    assert rig.fences.entry()[0] == [op_id]
    assert rig.graph.events == []
    assert _revision_text(rig.db, departed) != ""
    assert rig.subjects("DEPARTED_UUID") == set()

    state["calls"] = 0
    rig.graph.live_node_uuids = lambda uuids: set()
    assert rig.replay() == REPLAYED
    assert rig.graph.events == ["delete", "turns"]
    assert _revision_text(rig.db, departed) == ""
    assert rig.fences.entry() == ([], [])


def test_c4_post_seal_departure_read_failure_keeps_fence_and_retry_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = WireRig(tmp_path)
    departed = "gone-item"
    record_departures([Departure(departed, WIRE_KEY, KIND_NODE)], db_path=rig.db)
    rig.sql(
        "INSERT INTO memory_revisions "
        "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
        "VALUES (?,?,?,?,?,?)",
        "t", departed, "content", "CANARY", "CANARY", "test",
    )
    real = erasure_departed.fetch_departed_uuids
    calls = {"n": 0}

    def fetch(conn: sqlite3.Connection, keys) -> set[str]:
        calls["n"] += 1
        if calls["n"] == 2:
            raise sqlite3.OperationalError("read failed SECRET")
        return real(conn, keys)

    monkeypatch.setattr(erasure_departed, "fetch_departed_uuids", fetch)

    with pytest.raises(sqlite3.OperationalError):
        rig.erase("namespace")

    op_id = rig.row()["op_id"]
    assert rig.row()["state"] == "PREPARED"
    assert rig.fences.entry()[0] == [op_id]
    assert rig.graph.events == []
    assert _revision_text(rig.db, departed) != ""

    assert rig.replay() == REPLAYED
    assert _revision_text(rig.db, departed) == ""
    assert rig.fences.entry() == ([], [])


@pytest.mark.parametrize("source", ["live", "departures"])
def test_c4_preflight_failure_returns_membership_capture_failed_without_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    rig = WireRig(tmp_path)
    departed = "gone-item"
    record_departures([Departure(departed, WIRE_KEY, KIND_NODE)], db_path=rig.db)
    rig.sql(
        "INSERT INTO memory_revisions "
        "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
        "VALUES (?,?,?,?,?,?)",
        "t", departed, "content", "CANARY", "CANARY", "test",
    )
    if source == "live":
        rig.graph.live_node_uuids = lambda uuids: (_ for _ in ()).throw(
            RuntimeError("preflight failed SECRET")
        )
    else:
        def boom(conn, keys):
            raise sqlite3.OperationalError("preflight failed SECRET")

        monkeypatch.setattr(erasure_departed, "fetch_departed_uuids", boom)

    out = rig.coord.erase_namespace(WIRE_KEY)

    assert out["reason"] == MEMBERSHIP_CAPTURE_FAILED
    assert out["diagnostics"]["error"] in {"RuntimeError", "OperationalError"}
    assert "SECRET" not in str(out)
    assert rig.fences.entry() == ([], [])
    assert rig.graph.events == []
    assert rig.sql(
        "SELECT COUNT(*) FROM graph_operations WHERE operation_kind = 'EXPLICIT_ERASURE'"
    ) == [(0,)]
    assert _revision_text(rig.db, departed) != ""


# ---------------------------------------------------------------- C5


def test_c5_departure_in_a_but_live_in_b_keeps_history_until_b_is_erased(
    tmp_path: Path,
) -> None:
    item = "travelled-item"
    adapter = _Adapter(live={item})
    coord, db = _fresh(tmp_path, adapter)
    record_departures([Departure(item, "ns-a", KIND_NODE)], db_path=db)
    _seed_revision(db, item, "CANARY")

    assert coord.erase_namespace("ns-a")["reason"] == NOTHING_TO_ERASE
    assert _revision_text(db, item) != ""

    adapter.members = [item]
    assert coord.erase_namespace("ns-b")["reason"] == ERASED
    assert _revision_text(db, item) == ""


# ---------------------------------------------------------------- C6


def test_c6_live_fact_edge_and_pending_episode_elsewhere_keep_history(tmp_path: Path) -> None:
    edge = "live-fact-edge"
    pending = "pending-episode"
    # live_node_uuids matches nodes only, so an edge is safe by namespace keying, not liveness.
    adapter = _Adapter(live={pending}, reserved=[pending])
    coord, db = _fresh(tmp_path, adapter)
    record_departures([Departure(edge, "ns-b", KIND_NODE)], db_path=db)
    _seed_revision(db, edge, "CANARY-EDGE")
    _seed_failure_event(db, pending, "CANARY-PENDING")

    out = coord.erase_namespace("ns-a")

    assert out["reason"] == NOTHING_TO_ERASE
    assert _revision_text(db, edge) != ""
    with closing(sqlite3.connect(db)) as conn:
        error = conn.execute(
            "SELECT error FROM failure_events WHERE episode_uuid = ?", (pending,)
        ).fetchone()[0]
    assert "CANARY-PENDING" in str(error)
    assert ("DEPARTED_UUID", edge) not in _subject_rows(db, out["op_id"])
    assert ("DEPARTED_UUID", pending) not in _subject_rows(db, out["op_id"])


# ---------------------------------------------------------------- C7


def test_c7_reserved_twin_of_live_queue_node_already_gone_is_purged(tmp_path: Path) -> None:
    queue_node = "queue-node"
    twin = "reserved-twin"
    adapter = _Adapter(members=[queue_node], live={queue_node}, reserved=[twin])
    coord, db = _fresh(tmp_path, adapter)
    _seed_failure_event(db, twin, "CANARY-TWIN")

    out = coord.erase_namespace("ns-a")

    assert out["reason"] == ERASED
    assert ("DEPARTED_UUID", twin) in _subject_rows(db, out["op_id"])
    with closing(sqlite3.connect(db)) as conn:
        error = conn.execute(
            "SELECT error FROM failure_events WHERE episode_uuid = ?", (twin,)
        ).fetchone()[0]
    assert "CANARY-TWIN" not in str(error or "")


# ---------------------------------------------------------------- C8


def _seed_many_departures(db: Path, count: int, namespace: str = "big") -> list[str]:
    uuids = [f"departed-{i:06d}" for i in range(count)]
    with closing(sqlite3.connect(db)) as conn, conn:
        ensure_schema(conn)
        conn.executemany(
            "INSERT OR IGNORE INTO departed_subjects "
            "(subject_uuid, namespace, kind, recorded_at) VALUES (?,?,?,?)",
            ((uuid, namespace, KIND_NODE, "t") for uuid in uuids),
        )
    return uuids


def test_c8_40000_departed_uuids_real_erase_succeeds(tmp_path: Path) -> None:
    coord, db = _fresh(tmp_path, _Adapter())
    _seed_many_departures(db, 40_000)
    _seed_revision(db, "departed-039999", "CANARY-40K")

    out = coord.erase_namespace("big")

    assert out["reason"] in _SUCCESS
    assert _revision_text(db, "departed-039999") == ""
    assert coord.subjects.count_unpurged(out["op_id"]) == 0


def test_c8_40000_departed_uuids_dry_run_succeeds(tmp_path: Path) -> None:
    coord, db = _fresh(tmp_path, _Adapter())
    _seed_many_departures(db, 40_000)
    _seed_revision(db, "departed-039999", "CANARY-40K")
    before = _counts(db)

    out = coord.erase_namespace("big", dry_run=True)

    assert out["reason"] != NOTHING_TO_ERASE
    assert out["subjects"] >= 40_000
    assert out["would_purge"].get("memory_revisions.old_value") == 1
    assert _counts(db) == before
    assert _revision_text(db, "departed-039999") != ""


# ---------------------------------------------------------------- C10


def test_c10_stored_members_and_replay_inventory_never_include_departed(tmp_path: Path) -> None:
    coord, db = _fresh(tmp_path, _Adapter())
    op_id = "op-inventory"
    with closing(sqlite3.connect(db)) as conn, conn:
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json=json.dumps(
                {"namespace": "ns-a", "member_count": 1, "targets": []}
            ),
            target_key="erasure:namespace:ns-a",
            op_id=op_id,
            conn=conn,
        )
        coord.subjects.record_subjects(
            op_id,
            [
                ("NAMESPACE", "ns-a"),
                ("NODE_UUID", "member"),
                ("GRAPH_MEMBER", member_hash("uuid|member")),
                ("DEPARTED_UUID", "gone"),
            ],
            conn=conn,
        )
        conn.commit()

    members = coord._stored_members(op_id)
    assert members is not None
    assert members.node_uuids == frozenset({"member"})
    assert "gone" not in members.node_uuids

    node_uuids, _namespaces, derived = coord._load_replay_inventory(
        op_id, markers=set(), owner_token=oo.process_owner_token()
    )
    assert "gone" not in node_uuids
    assert "gone" not in derived
    assert "member" in node_uuids


# ---------------------------------------------------------------- C11


def test_c11_revision_for_departed_uuid_after_erase_is_refused(tmp_path: Path) -> None:
    item = "departed-item"
    coord, db = _fresh(tmp_path, _Adapter())
    record_departures([Departure(item, "ns-a", KIND_NODE)], db_path=db)
    _seed_revision(db, item, "CANARY")
    assert coord.erase_namespace("ns-a")["reason"] in _SUCCESS
    before = _revision_row_count(db, item)

    store = McpTelemetryStore(db_path=db)
    assert store.record_memory_revision_unless_erased(
        node_uuid=item, field="content", old_value="a", new_value="b", changed_by="ingest"
    ) is False
    assert _revision_row_count(db, item) == before


def _revision_row_count(db: Path, node_uuid: str) -> int:
    with closing(sqlite3.connect(db)) as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM memory_revisions WHERE node_uuid = ?", (node_uuid,)
            ).fetchone()[0]
        )


# ---------------------------------------------------------------- C12


def test_c12_prepared_delete_snapshot_survives_first_erase_and_second_clears_it(
    tmp_path: Path,
) -> None:
    other = "other-delete-item"
    adapter = _Adapter(live={other})
    coord, db = _fresh(tmp_path, adapter)
    _seed_journal_snapshot(
        db, "other-prepared", other, "CANARY-OTHER", state="PREPARED"
    )
    record_departures([Departure(other, "ns-a", KIND_NODE)], db_path=db)

    # The other delete is still PREPARED and its node still live, so this erase does not own it.
    first = coord.erase_namespace("ns-a")
    assert first["reason"] not in _SUCCESS
    assert "CANARY-OTHER" in _journal_snapshot_text(db, "other-prepared")

    # That delete commits (removing the node), and a second erase of the namespace clears it.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "UPDATE graph_operations SET state = 'COMMITTED' WHERE op_id = ?",
            ("other-prepared",),
        )
    adapter.live = set()
    adapter.members = []
    second = coord.erase_namespace("ns-a")

    assert second["reason"] in _SUCCESS
    assert "CANARY-OTHER" not in _journal_snapshot_text(db, "other-prepared")


# ---------------------------------------------------------------- C13


def test_c13_backfill_between_batches_allows_writer_and_claim_renewal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _Adapter()
    coord, db = _fresh(tmp_path, adapter)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE hook_writes (n INTEGER NOT NULL)")
        for index in range(7):
            conn.execute(
                "INSERT INTO graph_operations "
                "(op_id, operation_kind, request_json, state, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?)",
                (f"batch-row-{index}", "NOOP", "{}", "COMMITTED", "t", "t"),
            )
    token = oo.process_owner_token()
    op_id = "replay-backfill"
    with closing(sqlite3.connect(db)) as conn, conn:
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json=json.dumps(
                {"namespace": "ns-batch", "member_count": 0, "targets": []}
            ),
            target_key="erasure:namespace:ns-batch",
            op_id=op_id,
            owner_token=token,
            conn=conn,
        )
        coord.subjects.record_subjects(op_id, [("NAMESPACE", "ns-batch")], conn=conn)
        conn.commit()
    real_backfill = erasure_departed.backfill_departures
    hooks: list[int] = []

    def hooked(db_path, *, batch_size=500, batch_hook=None):
        return real_backfill(
            db_path, batch_size=2, batch_hook=batch_hook
        )

    def hook() -> None:
        hooks.append(1)
        with closing(sqlite3.connect(db, timeout=0)) as other:
            other.execute("BEGIN IMMEDIATE")
            other.execute("INSERT INTO hook_writes (n) VALUES (1)")
            other.commit()
        assert coord.journal.renew_owner_heartbeat(
            op_id, seconds=30, owner_token=token
        )

    def backfill_with_hook(db_path):
        return hooked(db_path, batch_size=2, batch_hook=hook)

    monkeypatch.setattr(erasure_departed, "backfill_departures", backfill_with_hook)
    row = coord.journal.get(op_id)
    outcome, _diag = coord.replay_prepared_row(row, owner_token=token)

    assert outcome == REPLAYED
    assert len(hooks) >= 4
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM hook_writes").fetchone()[0] == len(hooks)


# ---------------------------------------------------------------- C14


@pytest.mark.parametrize("member", [False, True], ids=["outside-members", "member"])
def test_c14_item_returning_between_preflight_and_seal_keeps_history_unless_member(
    tmp_path: Path, member: bool
) -> None:
    rig = WireRig(tmp_path)
    item = "returning-item"
    record_departures([Departure(item, WIRE_KEY, KIND_NODE)], db_path=rig.db)
    rig.sql(
        "INSERT INTO memory_revisions "
        "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
        "VALUES (?,?,?,?,?,?)",
        "t", item, "content", "CANARY", "CANARY", "test",
    )
    rig.graph.member_lists = [[], [item] if member else []]
    calls = {"n": 0}

    def live(uuids: list[str]) -> set[str]:
        calls["n"] += 1
        return set() if calls["n"] == 1 else {item}

    rig.graph.live_node_uuids = live
    out = rig.erase("namespace")

    assert out["reason"] == ERASED
    if member:
        assert _revision_text(rig.db, item) == ""
        assert ("NODE_UUID", item) in _subject_rows(rig.db, out["op_id"])
    else:
        assert _revision_text(rig.db, item) == "CANARY CANARY"
        assert ("DEPARTED_UUID", item) not in _subject_rows(rig.db, out["op_id"])


# ---------------------------------------------------------------- C15


def test_c15_deleted_with_group_and_namespace_reached_by_either_erase(tmp_path: Path) -> None:
    group, scoped = "group-g", "ns-x"
    departures = departures_from_node(
        "u-grouped", ["Entity"], {"group_id": group, "namespace": scoped}
    )
    assert {d.namespace for d in departures} == {group, scoped}
    for index, erase_key in enumerate((group, scoped)):
        case = tmp_path / f"case-{index}"
        case.mkdir()
        coord, db = _fresh(case, _Adapter())
        record_departures(departures, db_path=db)
        _seed_revision(db, "u-grouped", "CANARY")

        assert coord.erase_namespace(erase_key)["reason"] in _SUCCESS
        assert _revision_text(db, "u-grouped") == ""


# ---------------------------------------------------------------- C16


def test_c16_recorded_replay_never_runs_departed_step_and_late_departure_keeps_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = WireRig(tmp_path)
    with monkeypatch.context() as patched:
        patched.setattr(
            erasure_coordinator,
            "purge_content",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("purge failed")),
        )
        with pytest.raises(RuntimeError, match="purge failed"):
            rig.erase("namespace")
    assert rig.row()["state"] == "PREPARED"
    assert rig.fences.entry() == ([], [])
    op_id = rig.row()["op_id"]
    assert rig.row()["erasure_graph_step"] is not None

    late = "left-after-release"
    record_departures([Departure(late, WIRE_KEY, KIND_NODE)], db_path=rig.db)
    rig.sql(
        "INSERT INTO memory_revisions "
        "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
        "VALUES (?,?,?,?,?,?)",
        "t", late, "content", "CANARY-LATE", "CANARY-LATE", "test",
    )

    def forbidden(*_args: Any, **_kwargs: Any) -> set[str]:
        raise AssertionError("the departed step must not run for a recorded namespace step")

    monkeypatch.setattr(ErasureCoordinator, "_departed_uuids", forbidden)
    assert rig.replay() == REPLAYED

    assert _revision_text(rig.db, late) == "CANARY-LATE CANARY-LATE"
    assert ("DEPARTED_UUID", late) not in _subject_rows(rig.db, op_id)
    assert rig.row()["state"] == "COMMITTED"


# ---------------------------------------------------------------- dry run


def test_dry_run_writes_nothing_and_counts_departed_uuids(tmp_path: Path) -> None:
    item = "departed-dry"
    legacy = "legacy-dry-item"
    adapter = _Adapter()
    coord, db = _fresh(tmp_path, adapter)
    record_departures([Departure(item, "ns-dry", KIND_NODE)], db_path=db)
    _seed_revision(db, item, "CANARY-DRY")
    _seed_journal_snapshot(
        db,
        "legacy-dry",
        legacy,
        "",
        snapshot=json.dumps({"nodes": {legacy: _encoded_node(legacy, "ns-dry")}}),
    )
    _seed_revision(db, legacy, "CANARY-LEGACY")
    before = _counts(db)

    out = coord.erase_namespace("ns-dry", dry_run=True)

    assert out["reason"] in _SUCCESS
    assert out["reason"] != NOTHING_TO_ERASE
    assert out["dry_run"] is True
    assert out["subjects"] >= 3  # NAMESPACE + the recorded and backfill-scanned uuids
    assert out["would_purge"].get("memory_revisions.old_value") == 2
    assert out["would_purge"].get("memory_revisions.new_value") == 2
    assert _counts(db) == before
    assert _revision_text(db, item) == "CANARY-DRY CANARY-DRY"
    assert _revision_text(db, legacy) == "CANARY-LEGACY CANARY-LEGACY"
    assert adapter.deleted_namespaces == []


def test_dry_run_departed_code_creates_no_departed_table(tmp_path: Path) -> None:
    db = tmp_path / "plain.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    adapter = _Adapter()

    assert erasure_departed.departed_for_namespace(
        adapter, db, "ns-none", None, dry_run=True
    ) == set()
    with closing(sqlite3.connect(db)) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    assert "departed_subjects" not in tables
    assert "departed_subjects_backfill" not in tables
