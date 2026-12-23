"""Merge and merge undo against erases (ADR 0028 step 3), offline.

Real journal, real erase inventory, real ``ErasureCoordinator`` and real write admission over a
temp SQLite file. The graph is a stub that keeps the merge state, the namespace epoch, the listed
erases and the erasure markers.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain import merge_delta as md
from menhir.domain import merge_snapshot as ms
from menhir.infrastructure.correlation_queries import CorrelationRepository
from menhir.infrastructure.correlation_queries_merge import MERGE_REFUSED_BY_FENCE
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.publish_fence import (
    COPY_FLAGGED_CYPHER,
    COPY_NODE_KEY_CYPHER,
    COPY_RECHECK_CYPHER,
    CopyFenced,
    execute_copy_fenced,
    fence_lock_cypher,
)
from menhir.infrastructure.telemetry.async_writer import TELEMETRY_WRITER
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import ERASED, ErasureCoordinator
from menhir.services.legacy_unmerge_coordinator import LegacyUnmergeCoordinator
from menhir.services.merge_coordinator import (
    MergeCoordinator,
    pair_key,
)
from menhir.services.saga_erasure_epoch import ERASED_SINCE_PREPARE
from menhir.services.saga_operator import _planned_close
from menhir.services.saga_reconcile_outcomes import (
    REPLAYED,
    WOULD_FAIL,
    WOULD_MARK_ALREADY_APPLIED,
    WOULD_NEEDS_REVIEW,
)
from menhir.services.unmerge_coordinator import (
    UNMERGE_REFUSED_BY_ERASE,
    UnmergeCoordinator,
)
from tests._erasure_fence_fakes import admit_copies
from tests.test_erasure_journal_snapshots import FakeAdapter

pytestmark = [pytest.mark.unit]

SECRET = "the erased sentence"
_BOTH = {"survivor_present": True, "absorbed_present": True, "lineage_recorded": False}
_MERGED = {"survivor_present": True, "absorbed_present": False, "lineage_recorded": True}


class Crash(BaseException):
    """The process dies inside the graph write: nothing settles the row."""


class Graph:
    """Merge and undo adapter whose writes go through the real ``execute_copy_fenced``."""

    def __init__(self, relationships: list[dict[str, Any]] | None = None) -> None:
        self.state = dict(_BOTH)
        self.stamp: str | None = None
        self.epoch = 0
        self.listed: set[str] = set()
        self.marked: set[str] = set()
        self.writes = 0
        self.crash = False
        self.on_capture: Callable[[], None] | None = None
        self.on_peers: Callable[[], None] | None = None
        self.on_write: Callable[[], None] | None = None
        self.relationships = relationships or []

    # ---- the store the fence runs against
    def execute_write(self, work: Callable[[Any], Any], **_kw: Any) -> Any:
        return work(self)

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any) -> list[dict]:
        if query == COPY_NODE_KEY_CYPHER:
            return [{"fence_key": "ns"}]
        if query == fence_lock_cypher("$namespace_key"):
            return []
        if query == COPY_RECHECK_CYPHER:
            return [{
                "epoch": self.epoch,
                "erasing_ops": len(self.listed),
                "marked": bool(self.marked & set((params or {}).get("sources", []))),
            }]
        if query == COPY_FLAGGED_CYPHER:
            return [{"flagged": 0}]
        raise AssertionError(f"unexpected statement: {query[:80]}")

    # ---- reads
    def evaluate_merge_eligibility(self, survivor_uuid, absorbed_uuid):
        return SimpleNamespace(allowed=True, reason_code=None, diagnostics={})

    def capture_merge_snapshot(self, survivor_uuid, absorbed_uuid, *, similarity=None):
        snapshot = ms.build_snapshot(
            survivor=ms.encode_node(
                uuid=survivor_uuid, labels=["Entity"], properties={"summary": "kept"},
                relationships=[],
            ),
            absorbed=ms.encode_node(
                uuid=absorbed_uuid, labels=["Entity"], properties={"summary": SECRET},
                relationships=self.relationships,
            ),
            similarity=similarity,
        )
        if self.on_capture is not None:
            self.on_capture()
        return snapshot

    def read_merge_copy_epoch(self, survivor_uuid):
        return self.epoch

    def fetch_merge_state(self, survivor_uuid, absorbed_uuid):
        return {**self.state, "last_merge_op_id": self.stamp}

    def fetch_survivor_properties(self, survivor_uuid):
        return md.replay_survivor_merge({"summary": "kept"}, {"summary": SECRET})

    def peers_exist(self, uuids):
        if self.on_peers is not None:
            self.on_peers()
        return set(uuids)

    # ---- writes
    def _write(self, read_epoch: int, sources: list[str], anchors: Any, apply: Callable) -> None:
        if self.on_write is not None:
            self.on_write()
        if self.crash:
            raise Crash

        def work(_tx: Any) -> None:
            self.writes += 1
            apply()

        execute_copy_fenced(
            self, None, read_epoch, sources, work,
            key_from_uuid=sources[0], anchor_uuids=anchors,
        )

    def merge_entity(self, survivor_uuid, absorbed_uuid, *, similarity, read_epoch,
                     operation_id=None, expected_fact_uuids=None, expected_mention_surfaces=None):
        def apply() -> None:
            self.state, self.stamp = dict(_MERGED), operation_id

        try:
            self._write(read_epoch, [survivor_uuid, absorbed_uuid], (), apply)
        except CopyFenced as exc:
            return {"merged": 0, "reason": MERGE_REFUSED_BY_FENCE, "fence_reason": exc.reason}
        return {"merged": 1}

    def restore_merge_snapshot(self, **kw):
        def apply() -> None:
            self.state = dict(_BOTH)

        self._write(kw["read_epoch"], [kw["survivor_uuid"]], kw["anchor_uuids"], apply)
        return {"restored": 1}


class World:
    def __init__(self, tmp_path, relationships: list[dict[str, Any]] | None = None) -> None:
        self.db = tmp_path / "t.db"
        McpTelemetryStore(db_path=self.db)._ensure_ready()
        self.graph = Graph(relationships)
        self.journal = GraphOperationsJournal(db_path=self.db)
        self.subjects = ErasureSubjectStore(db_path=self.db)
        self.merger = MergeCoordinator(graph_adapter=self.graph, journal=self.journal)
        self.undoer = UnmergeCoordinator(graph_adapter=self.graph, journal=self.journal)
        self.eraser = ErasureCoordinator(
            graph_adapter=FakeAdapter(), journal=self.journal, subjects=self.subjects
        )

    def merge(self) -> dict[str, Any]:
        return self.merger.merge(survivor_uuid="s", absorbed_uuid="a", similarity=0.9)

    def erase(self, uuid: str) -> dict[str, Any]:
        """One erase whose graph step raises the namespace epoch, as releasing its fence does."""
        out = self.eraser.erase_memory(uuid)
        self.graph.epoch += 1
        return out

    def full_erase(self, uuid: str) -> None:
        assert self.erase(uuid)["reason"] == ERASED

    def finish_quarantined_erase(self, op_id: str) -> None:
        """The operator's retry of an erase an unresolved row had quarantined."""
        token = "retry-token"
        assert self.journal.reopen_quarantined_erasure(op_id, owner_token=token, operator="test")
        outcome, detail = self.eraser.replay_prepared_row(
            {"op_id": op_id, "operation_kind": "EXPLICIT_ERASURE"}, owner_token=token
        )
        assert outcome == REPLAYED, detail
        assert self.journal.get(op_id)["state"] == "COMMITTED"

    def rows(self, kind: str) -> list[tuple[str, str, str | None, str | None]]:
        with sqlite3.connect(self.db) as conn:
            return conn.execute(
                "SELECT op_id, state, last_error, before_snapshot_json FROM graph_operations "
                "WHERE operation_kind = ?",
                (kind,),
            ).fetchall()

    def stored_text(self) -> bool:
        with sqlite3.connect(self.db) as conn:
            dump = conn.execute(
                "SELECT COALESCE(before_snapshot_json, '') || COALESCE(request_json, '') || "
                "COALESCE(last_error, '') FROM graph_operations"
            ).fetchall()
        return any(SECRET in row[0] for row in dump)


def _crashed_merge(world: World) -> str:
    world.graph.crash = True
    with pytest.raises(Crash):
        world.merge()
    world.graph.crash = False
    (op_id, state, _, _), = world.rows("ENTITY_MERGE")
    assert state == "PREPARED"
    return op_id


def _committed_merge(world: World) -> str:
    result = world.merge()
    assert result["merged"] == 1, result
    return result["op_id"]


def _replay(world: World, coordinator: Any, op_id: str) -> tuple[str, str]:
    """Dry-run classification, then the live replay: ``(forecast, live outcome)``."""
    row = world.journal.get(op_id)
    forecast, _ = coordinator.classify_prepared_row(row)
    assert world.journal.get(op_id)["state"] == "PREPARED"
    live, _ = coordinator.replay_prepared_row(row, owner_token=str(row["owner_token"]))
    return forecast, live


# 1
def test_undo_is_refused_while_the_purge_is_held_back(tmp_path, monkeypatch) -> None:
    world = World(tmp_path)
    merge_op = _committed_merge(world)

    def held(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("telemetry drain timed out")

    monkeypatch.setattr(TELEMETRY_WRITER, "drain_strict", held)
    with pytest.raises(RuntimeError):
        world.erase("a")
    world.graph.epoch += 1  # the graph fence was released before the purge

    result = world.undoer.unmerge(merge_op)

    assert result["reason"] == "PREPARE_FAILED"
    assert world.rows("ENTITY_UNMERGE") == []
    assert world.graph.writes == 1


# 2
def test_a_full_erase_after_the_merge_read_its_snapshot_refuses_prepare(tmp_path) -> None:
    world = World(tmp_path)
    world.graph.on_capture = lambda: world.full_erase("a")

    result = world.merge()

    assert result["reason"] == "PREPARE_FAILED"
    assert world.rows("ENTITY_MERGE") == []
    assert world.graph.writes == 0
    assert not world.stored_text()


# 2
def test_a_full_erase_after_the_undo_read_its_snapshot_refuses_prepare(tmp_path) -> None:
    world = World(tmp_path)
    merge_op = _committed_merge(world)
    world.graph.on_peers = lambda: world.full_erase("a")

    result = world.undoer.unmerge(merge_op)

    assert result["reason"] == "PREPARE_FAILED"
    assert world.rows("ENTITY_UNMERGE") == []
    assert not world.stored_text()


# 3
def test_a_purge_finishing_after_the_merge_read_refuses_prepare(tmp_path) -> None:
    world = World(tmp_path)
    world.subjects.record_subjects("erase", [("NODE_UUID", "a")])
    world.graph.on_capture = lambda: world.subjects.mark_purged("erase")

    assert world.merge()["reason"] == "PREPARE_FAILED"
    assert world.rows("ENTITY_MERGE") == []


# 3
def test_a_purge_finishing_after_the_undo_read_refuses_prepare(tmp_path) -> None:
    world = World(tmp_path)
    merge_op = _committed_merge(world)
    world.subjects.record_subjects("erase", [("NODE_UUID", "a")])
    world.graph.on_peers = lambda: world.subjects.mark_purged("erase")

    assert world.undoer.unmerge(merge_op)["reason"] == "PREPARE_FAILED"
    assert world.rows("ENTITY_UNMERGE") == []


_PEER = [{"type": "RELATES_TO", "direction": "out", "peer_uuid": "peer-1", "properties": {}}]


# 4, 10
def test_a_prepared_merge_replayed_after_an_erase_fails_and_frees_the_pair(tmp_path) -> None:
    world = World(tmp_path, _PEER)
    op_id = _crashed_merge(world)
    erase_op = world.erase("peer-1")["op_id"]
    assert world.stored_text()  # the unresolved row's snapshot cannot be purged yet

    assert _replay(world, world.merger, op_id) == (WOULD_FAIL, REPLAYED)

    (_, state, _, _), = world.rows("ENTITY_MERGE")
    assert state == "FAILED"
    assert world.graph.writes == 0
    with sqlite3.connect(world.db) as conn:
        held = conn.execute(
            "SELECT COUNT(*) FROM graph_operation_locks WHERE op_id = ?", (op_id,)
        ).fetchone()[0]
    assert held == 0
    world.finish_quarantined_erase(erase_op)
    assert not world.stored_text()


# 5, 10
def test_a_prepared_undo_replayed_after_an_erase_fails(tmp_path) -> None:
    world = World(tmp_path, _PEER)
    merge_op = _committed_merge(world)
    world.graph.crash = True
    with pytest.raises(Crash):
        world.undoer.unmerge(merge_op)
    world.graph.crash = False
    (op_id, state, _, _), = world.rows("ENTITY_UNMERGE")
    assert state == "PREPARED"
    erase_op = world.erase("peer-1")["op_id"]

    assert _replay(world, world.undoer, op_id) == (WOULD_FAIL, REPLAYED)

    (_, state, _, _), = world.rows("ENTITY_UNMERGE")
    assert state == "FAILED"
    assert world.graph.writes == 1  # the merge only
    world.finish_quarantined_erase(erase_op)
    assert not world.stored_text()


def _row_without_epoch(world: World, kind: str, before: dict[str, Any]) -> str:
    from menhir.services.merge_coordinator import merge_state_fingerprint

    op_id = f"old-{kind}"
    after = _MERGED if before == _BOTH else _BOTH
    request = {
        "op_id": op_id, "survivor_uuid": "s", "absorbed_uuid": "a", "merge_op_id": "m",
        "similarity": 0.9,
        "expected_before_sha256": merge_state_fingerprint(before, op_id=op_id),
    }
    world.journal.prepare(
        operation_kind=kind,
        op_id=op_id,
        request_json=json.dumps(request),
        target_key=pair_key("s", "a"),
        before_snapshot_json=ms.dumps(world.graph.capture_merge_snapshot("s", "a")),
        expected_after_sha256=merge_state_fingerprint(
            {**after, "last_merge_op_id": op_id if after == _MERGED else None}, op_id=op_id
        ),
        owner_token="tok",
        erasure_watermark=world.journal.read_erasure_watermark(),
    )
    return op_id


# 6, 10
@pytest.mark.parametrize(
    ("kind", "before"), [("ENTITY_MERGE", _BOTH), ("ENTITY_UNMERGE", _MERGED)]
)
def test_a_row_without_an_epoch_at_its_before_state_fails_unwritten(tmp_path, kind, before) -> None:
    world = World(tmp_path)
    world.graph.state = dict(before)
    op_id = _row_without_epoch(world, kind, before)
    coordinator = world.merger if kind == "ENTITY_MERGE" else world.undoer

    assert _replay(world, coordinator, op_id) == (WOULD_FAIL, REPLAYED)

    assert world.journal.get(op_id)["state"] == "FAILED"
    assert world.graph.writes == 0


# 6, 10
@pytest.mark.parametrize(
    ("kind", "before"), [("ENTITY_MERGE", _BOTH), ("ENTITY_UNMERGE", _MERGED)]
)
def test_a_row_without_an_epoch_that_was_applied_is_committed(tmp_path, kind, before) -> None:
    world = World(tmp_path)
    op_id = _row_without_epoch(world, kind, before)
    applied = _MERGED if kind == "ENTITY_MERGE" else _BOTH
    world.graph.state = dict(applied)
    world.graph.stamp = op_id if kind == "ENTITY_MERGE" else None
    coordinator = world.merger if kind == "ENTITY_MERGE" else world.undoer

    assert _replay(world, coordinator, op_id) == (WOULD_MARK_ALREADY_APPLIED, REPLAYED)

    assert world.journal.get(op_id)["state"] == "COMMITTED"
    assert world.graph.writes == 0


def _finish_listed_erase(world: World) -> None:
    world.graph.listed.clear()
    world.graph.epoch += 1


# 7
def test_an_epoch_read_while_an_erase_is_listed_refuses_the_merge_write(tmp_path) -> None:
    world = World(tmp_path)
    world.graph.listed.add("erase")
    world.graph.on_write = lambda: _finish_listed_erase(world)

    result = world.merge()

    assert result["merged"] == 0
    (_, state, last_error, _), = world.rows("ENTITY_MERGE")
    assert state == "FAILED"
    assert "epoch_moved" in last_error
    assert world.graph.writes == 0


# 7
def test_an_epoch_read_while_an_erase_is_listed_refuses_the_undo_write(tmp_path) -> None:
    world = World(tmp_path)
    merge_op = _committed_merge(world)
    world.graph.listed.add("erase")
    world.graph.on_write = lambda: _finish_listed_erase(world)

    result = world.undoer.unmerge(merge_op)

    assert result["reason"] == UNMERGE_REFUSED_BY_ERASE
    assert result["diagnostics"] == {"fence_reason": "epoch_moved"}
    (_, state, _, _), = world.rows("ENTITY_UNMERGE")
    assert state == "FAILED"
    assert world.graph.writes == 1


# 8
def test_an_old_finished_erase_and_a_running_unrelated_one_do_not_stop_a_merge(tmp_path) -> None:
    world = World(tmp_path)
    world.subjects.record_subjects("old", [("NODE_UUID", "s")])
    world.subjects.mark_purged("old")
    world.subjects.record_subjects("running", [("NODE_UUID", "unrelated")])
    world.graph.epoch = 3

    merge_op = _committed_merge(world)

    assert world.undoer.unmerge(merge_op)["restored"] == 1


_FACT = [{
    "type": "RELATES_TO", "direction": "out", "peer_uuid": "peer-1",
    "properties": {"uuid": "fact-1", "episodes": ["episode-1"]},
}]


# 9
@pytest.mark.parametrize("uuid", ["fact-1", "episode-1"])
def test_a_uuid_only_inside_snapshot_relationships_blocks_the_undo(tmp_path, uuid) -> None:
    world = World(tmp_path, _FACT)
    merge_op = _committed_merge(world)
    world.subjects.record_subjects("erase", [("EPISODE_UUID", uuid)])

    assert world.undoer.unmerge(merge_op)["reason"] == "PREPARE_FAILED"
    assert world.rows("ENTITY_UNMERGE") == []


# 9
def test_a_marker_on_a_snapshot_uuid_refuses_the_undo_write(tmp_path) -> None:
    world = World(tmp_path, _FACT)
    merge_op = _committed_merge(world)
    world.graph.marked.add("episode-1")

    result = world.undoer.unmerge(merge_op)

    assert result["diagnostics"] == {"fence_reason": "source_marked"}
    (_, state, _, _), = world.rows("ENTITY_UNMERGE")
    assert state == "FAILED"
    assert world.graph.writes == 1


_LEGACY = {
    "survivor_uuid": "s",
    "absorbed_uuid": "a",
    "properties": {"uuid": "a", "name": SECRET},
    "relationships": [],
    "mentioned_by_episodes": ["episode-1"],
}


def _legacy(world: World) -> dict[str, Any]:
    world.graph.state = dict(_MERGED)
    audit = SimpleNamespace(
        fetch_merge_audit=lambda **_kw: [{"snapshot_json": json.dumps(_LEGACY)}]
    )
    coordinator = LegacyUnmergeCoordinator(
        graph_adapter=world.graph, journal=world.journal, telemetry_store=audit
    )
    return coordinator.unmerge_legacy("a", manifest=["a"], acknowledge_degraded=True)


# 9
def test_an_episode_only_in_a_legacy_entry_blocks_its_undo(tmp_path) -> None:
    world = World(tmp_path)
    world.subjects.record_subjects("erase", [("EPISODE_UUID", "episode-1")])

    assert _legacy(world)["reason"] == "PREPARE_FAILED"
    assert world.rows("LEGACY_ENTITY_UNMERGE") == []
    assert world.graph.writes == 0


def test_a_legacy_undo_the_fence_refuses_ends_failed(tmp_path) -> None:
    world = World(tmp_path)
    world.graph.marked.add("episode-1")

    result = _legacy(world)

    assert result["reason"] == UNMERGE_REFUSED_BY_ERASE
    assert result["exact"] is False
    (_, state, _, _), = world.rows("LEGACY_ENTITY_UNMERGE")
    assert state == "FAILED"
    assert world.graph.writes == 0


def _prepared_row(world: World, kind: str) -> str:
    if kind == "ENTITY_MERGE":
        return _crashed_merge(world)
    merge_op = _committed_merge(world)
    world.graph.crash = True
    with pytest.raises(Crash):
        world.undoer.unmerge(merge_op)
    world.graph.crash = False
    (op_id, _, _, _), = world.rows("ENTITY_UNMERGE")
    return op_id


# 10: neither before-state nor after-state, epoch moved, and provably not applied
@pytest.mark.parametrize(("kind", "drifted"), [
    ("ENTITY_MERGE", {**_BOTH, "absorbed_present": False}),
    ("ENTITY_UNMERGE", {**_MERGED, "absorbed_present": True}),
])
def test_a_drifted_unapplied_row_fails_once_the_epoch_moved(tmp_path, kind, drifted) -> None:
    world = World(tmp_path)
    op_id = _prepared_row(world, kind)
    world.graph.state = dict(drifted)
    world.graph.epoch += 1
    coordinator = world.merger if kind == "ENTITY_MERGE" else world.undoer
    row = world.journal.get(op_id)
    outcome, diag = coordinator.classify_prepared_row(row)

    assert _planned_close(kind, row, "op", outcome, diag) == {
        "action": "FAILED", "reason": f"operator op closed: {ERASED_SINCE_PREPARE}",
    }
    assert _replay(world, coordinator, op_id) == (WOULD_FAIL, REPLAYED)
    assert world.journal.get(op_id)["state"] == "FAILED"
    assert world.journal.get(op_id)["last_error"] == ERASED_SINCE_PREPARE


def test_an_undo_that_may_have_been_applied_is_not_closed_as_unapplied(tmp_path) -> None:
    world = World(tmp_path)
    op_id = _prepared_row(world, "ENTITY_UNMERGE")
    world.graph.state = {**_BOTH, "absorbed_present": False}  # lineage already removed
    world.graph.epoch += 1

    outcome, _ = world.undoer.classify_prepared_row(world.journal.get(op_id))

    assert outcome == WOULD_NEEDS_REVIEW


# ---------------------------------------------------------------- the repository boundary
class _Refusing:
    """Answers the fence with a moved epoch and records every other statement."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any) -> list:
        self.statements.append(query)
        return [{"deleted": 1, "uuid": "a", "relationships": []}]


def test_the_repository_restore_raises_when_the_epoch_moved() -> None:
    store = admit_copies(_Refusing())
    with pytest.raises(CopyFenced, match="epoch_moved"):
        CorrelationRepository(store).restore_merge_snapshot(
            survivor_uuid="s", absorbed_uuid="a", absorbed_labels=["Entity"],
            absorbed_properties={}, out_rels=[], in_rels=[], survivor_properties={},
            rebound_episodes=[], operation_id="op", read_epoch=1, anchor_uuids=[],
        )
    assert store.statements == []


def test_the_repository_merge_returns_a_refusal_when_the_epoch_moved(monkeypatch) -> None:
    store = admit_copies(_Refusing())
    repository = CorrelationRepository(store)
    monkeypatch.setattr(
        repository, "evaluate_merge_eligibility",
        lambda s, a: SimpleNamespace(allowed=True, reason_code=None, diagnostics={}),
    )

    result = repository.merge_entity("s", "a", similarity=0.9, read_epoch=1)

    assert result["merged"] == 0
    assert result["reason"] == MERGE_REFUSED_BY_FENCE
    assert result["fence_reason"] == "epoch_moved"
    assert len(store.statements) == 1  # the read-only snapshot; the mutation never ran
