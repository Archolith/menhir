"""Reply notes for undo-merge history that no namespace can attribute."""

from __future__ import annotations

import asyncio
import sqlite3
import uuid as uuidlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.core.backend_runtime_data_ops_delete import NamespaceDeleteMixin
from menhir.domain.erasure import ERASED_MARKER
from menhir.infrastructure.departed_subjects_backfill import ENTITY_MERGE
from menhir.services import unattributed_undo
from tests.test_erasure_attempt_wiring import KEY
from tests.test_erasure_resend import _Backend, _Rig

pytestmark = [pytest.mark.unit]

KEPT = "undo-merge history that no longer names its namespace"
UNCHECKED = "undo-merge history could not be checked"
BASE_NOT_COVERED = [
    "structure graph (shared group, not namespace-scoped)",
    "default namespace (refused, never erased by this tool)",
]
MOMENT = "2025-01-01T00:00:00+00:00"


def _uid() -> str:
    return str(uuidlib.uuid4())


def _write(db: Path, sql: str, params: tuple[object, ...] = ()) -> None:
    conn = sqlite3.connect(db)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _rows(db: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _drop_merge_triggers(db: Path) -> None:
    for trigger in ("trg_cf165_merge_infer_lineage", "trg_cf165_merge_drop_unowned"):
        _write(db, f"DROP TRIGGER IF EXISTS {trigger}")


def _seed_merge(
    db: Path,
    *,
    survivor: str | None = None,
    absorbed: str | None = None,
    snapshot: str = "{}",
    survivor_namespace: str | None = None,
    absorbed_namespace: str | None = None,
) -> tuple[str, str]:
    survivor = survivor or _uid()
    absorbed = absorbed or _uid()
    _write(
        db,
        "INSERT INTO merge_audit (recorded_at, survivor_uuid, absorbed_uuid, similarity, "
        "snapshot_json, survivor_namespace, absorbed_namespace) "
        "VALUES (?, ?, ?, NULL, ?, ?, ?)",
        (MOMENT, survivor, absorbed, snapshot, survivor_namespace, absorbed_namespace),
    )
    return survivor, absorbed


def _seed_operation(
    db: Path,
    *,
    kind: str = ENTITY_MERGE,
    state: str = "COMMITTED",
    snapshot: str | None = "{}",
    target: str | None = None,
    subjects: tuple[str, ...] = (),
) -> str:
    op_id = f"op-{_uid()}"
    _write(
        db,
        "INSERT INTO graph_operations (op_id, operation_kind, target_uuid, request_json, "
        "before_snapshot_json, state, created_at, updated_at) "
        "VALUES (?, ?, ?, '{}', ?, ?, ?, ?)",
        (op_id, kind, target, snapshot, state, MOMENT, MOMENT),
    )
    for subject in subjects:
        _write(
            db,
            "INSERT INTO graph_operation_subjects (op_id, subject_uuid) VALUES (?, ?)",
            (op_id, subject),
        )
    return op_id


def _erase_states(db: Path) -> list[str]:
    return [
        str(row[0])
        for row in _rows(
            db,
            "SELECT state FROM graph_operations WHERE operation_kind = 'EXPLICIT_ERASURE'",
        )
    ]


def _delete(rig: _Rig, *, dry_run: bool = False) -> dict[str, Any]:
    return asyncio.run(_Backend(rig).delete_namespace(KEY, dry_run=dry_run))


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Rig:
    rig = _Rig(tmp_path)
    monkeypatch.setenv("MENHIR_MCP_TELEMETRY_DB", str(rig.db))
    rig.graph.live_node_uuids = lambda uuids: set()
    rig.graph.live_relationship_uuids = lambda uuids: set()
    rig.graph.reserved_episode_uuids_among = lambda uuids: set()
    _drop_merge_triggers(rig.db)
    return rig


def test_unattributed_merge_audit_is_reported_and_the_erase_commits(rig: _Rig) -> None:
    _seed_merge(rig.db)

    reply = _delete(rig)

    assert (reply["reason"], reply["complete"]) == ("erased", False)
    assert KEPT in reply["not_covered"]
    assert UNCHECKED not in reply["not_covered"]
    assert _erase_states(rig.db) == ["COMMITTED"]


def test_unattributed_merge_audit_is_reported_in_the_dry_run(rig: _Rig) -> None:
    _seed_merge(rig.db)

    reply = _delete(rig, dry_run=True)

    assert reply["dry_run"] is True
    assert KEPT in reply["not_covered"]
    assert _erase_states(rig.db) == []


def test_terminal_entity_merge_snapshot_is_counted(rig: _Rig) -> None:
    _seed_operation(rig.db, state="COMMITTED", snapshot="{}", subjects=(_uid(),))

    reply = _delete(rig)

    assert (reply["reason"], reply["complete"]) == ("erased", False)
    assert KEPT in reply["not_covered"]
    assert _erase_states(rig.db) == ["COMMITTED"]


@pytest.mark.parametrize(
    "case",
    [
        "live-node",
        "live-relationship",
        "reserved-episode",
        "departed",
        "erasure-subject",
        "pending-journal",
        "survivor-namespace",
        "absorbed-namespace",
        "blank-empty",
        "blank-marker",
        "blank-operation",
    ],
)
def test_matched_namespaced_or_blank_snapshot_rows_are_not_counted(
    rig: _Rig, case: str
) -> None:
    if case == "live-node":
        live, _ = _seed_merge(rig.db)
        rig.graph.live_node_uuids = lambda uuids: {u for u in uuids if u == live}
    elif case == "live-relationship":
        live, _ = _seed_merge(rig.db)
        rig.graph.live_relationship_uuids = lambda uuids: {u for u in uuids if u == live}
    elif case == "reserved-episode":
        live, _ = _seed_merge(rig.db)
        rig.graph.reserved_episode_uuids_among = (
            lambda uuids: {u for u in uuids if u == live}
        )
    elif case == "departed":
        _, absorbed = _seed_merge(rig.db)
        _write(
            rig.db,
            "INSERT INTO departed_subjects (subject_uuid, namespace, kind, recorded_at) "
            "VALUES (?, 'team', 'node', ?)",
            (absorbed, MOMENT),
        )
    elif case == "erasure-subject":
        _, absorbed = _seed_merge(rig.db)
        _write(
            rig.db,
            "INSERT INTO erasure_subjects (op_id, subject_type, subject_value, recorded_at, "
            "purged_at) VALUES ('op-other', 'NODE_UUID', ?, ?, NULL)",
            (absorbed, MOMENT),
        )
    elif case == "pending-journal":
        _, absorbed = _seed_merge(rig.db)
        open_op = _seed_operation(rig.db, state="PREPARED", snapshot=None)
        _write(
            rig.db,
            "INSERT INTO graph_operation_subjects (op_id, subject_uuid) VALUES (?, ?)",
            (open_op, absorbed),
        )
    elif case == "survivor-namespace":
        _seed_merge(rig.db, survivor_namespace="team")
    elif case == "absorbed-namespace":
        _seed_merge(rig.db, absorbed_namespace="team")
    elif case == "blank-empty":
        _seed_merge(rig.db, snapshot="")
    elif case == "blank-marker":
        _seed_merge(rig.db, snapshot=ERASED_MARKER)
    elif case == "blank-operation":
        _seed_operation(rig.db, snapshot=None, subjects=(_uid(),))
    else:  # pragma: no cover - the parametrisation names every case
        raise AssertionError(case)

    reply = _delete(rig)

    assert reply["complete"] is True, case
    assert KEPT not in reply["not_covered"], case
    assert UNCHECKED not in reply["not_covered"], case
    assert _erase_states(rig.db) == ["COMMITTED"]


@pytest.mark.parametrize("failure", ["raises", "none"])
def test_a_graph_failure_reports_could_not_be_checked(
    rig: _Rig, failure: str
) -> None:
    survivor, _ = _seed_merge(rig.db)

    def live_node_uuids(uuids: list[str]) -> Any:
        if survivor in uuids:
            if failure == "raises":
                raise RuntimeError("injected")
            return None
        return set()

    rig.graph.live_node_uuids = live_node_uuids

    reply = _delete(rig, dry_run=True)

    assert UNCHECKED in reply["not_covered"]
    assert KEPT not in reply["not_covered"]


def test_hitting_the_row_bound_reports_could_not_be_checked(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(unattributed_undo, "MAX_ROWS", 1)
    monkeypatch.setattr(unattributed_undo, "PAGE_SIZE", 1)
    live, _ = _seed_merge(rig.db)
    _seed_merge(rig.db)
    rig.graph.live_node_uuids = lambda uuids: {u for u in uuids if u == live}

    reply = _delete(rig, dry_run=True)

    assert UNCHECKED in reply["not_covered"]
    assert KEPT not in reply["not_covered"]


def test_the_graph_reads_do_not_grow_with_the_rows_on_one_page(rig: _Rig) -> None:
    asked: list[tuple[str, int]] = []

    def live_node_uuids(uuids: list[str]) -> set[str]:
        asked.append(("live_node", len(uuids)))
        return set(uuids)

    def live_relationship_uuids(uuids: list[str]) -> set[str]:
        asked.append(("live_relationship", len(uuids)))
        return set()

    def reserved_episode_uuids_among(uuids: list[str]) -> set[str]:
        asked.append(("reserved_episode", len(uuids)))
        return set()

    rig.graph.live_node_uuids = live_node_uuids
    rig.graph.live_relationship_uuids = live_relationship_uuids
    rig.graph.reserved_episode_uuids_among = reserved_episode_uuids_among
    for _ in range(50):
        _seed_merge(rig.db)

    reply = _delete(rig, dry_run=True)

    assert asked == [("live_node", 100)]
    assert UNCHECKED not in reply["not_covered"]
    assert KEPT not in reply["not_covered"]


def test_a_table_holding_exactly_max_rows_matched_rows_is_checked(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(unattributed_undo, "MAX_ROWS", 6)
    monkeypatch.setattr(unattributed_undo, "PAGE_SIZE", 4)
    for _ in range(6):
        _seed_merge(rig.db)
    rig.graph.live_node_uuids = lambda uuids: set(uuids)

    reply = _delete(rig, dry_run=True)

    assert UNCHECKED not in reply["not_covered"]
    assert KEPT not in reply["not_covered"]


def test_one_row_past_max_rows_reports_the_check_as_unchecked(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(unattributed_undo, "MAX_ROWS", 6)
    monkeypatch.setattr(unattributed_undo, "PAGE_SIZE", 4)
    for _ in range(7):
        _seed_merge(rig.db)
    rig.graph.live_node_uuids = lambda uuids: set(uuids)

    reply = _delete(rig, dry_run=True)

    assert UNCHECKED in reply["not_covered"]
    assert KEPT not in reply["not_covered"]


class _QuietGraph:
    """A graph that fails the test if the sidecar check asks it anything but the count."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def count_namespace(self, group_id: str, *, namespace: str | None = None) -> int:
        self.calls.append("count_namespace")
        return 0

    def live_node_uuids(self, uuids: list[str]) -> set[str]:
        raise AssertionError("the sidecar check must not ask the graph")

    def live_relationship_uuids(self, uuids: list[str]) -> set[str]:
        raise AssertionError("the sidecar check must not ask the graph")

    def reserved_episode_uuids_among(self, uuids: list[str]) -> set[str]:
        raise AssertionError("the sidecar check must not ask the graph")

    def snapshot_store_identity(self) -> tuple[str, str | None] | None:
        raise AssertionError("the sidecar check must not ask the store identity")


class _DryBackend(NamespaceDeleteMixin):
    """A backend with just enough of the provider to run the dry-run reply."""

    def __init__(self, graph: _QuietGraph) -> None:
        self.built = SimpleNamespace(graph_adapter=graph)

    async def _off_loop(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(fn, *args, **kwargs)


def test_a_missing_sidecar_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "absent.db"
    monkeypatch.setenv("MENHIR_MCP_TELEMETRY_DB", str(db))
    graph = _QuietGraph()
    before = sorted(path.name for path in tmp_path.iterdir())

    reply = asyncio.run(_DryBackend(graph).delete_namespace(KEY, dry_run=True))

    assert reply["not_covered"] == BASE_NOT_COVERED
    assert not db.exists()
    assert sorted(path.name for path in tmp_path.iterdir()) == before
    assert graph.calls == ["count_namespace"]


def test_a_database_without_tables_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()
    monkeypatch.setenv("MENHIR_MCP_TELEMETRY_DB", str(db))
    graph = _QuietGraph()
    before = sorted(path.name for path in tmp_path.iterdir())

    reply = asyncio.run(_DryBackend(graph).delete_namespace(KEY, dry_run=True))

    assert reply["not_covered"] == BASE_NOT_COVERED
    assert _rows(
        db,
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view', 'trigger', 'index')",
    ) == []
    assert sorted(path.name for path in tmp_path.iterdir()) == before
    assert graph.calls == ["count_namespace"]
