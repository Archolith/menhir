"""The first attempt of an erase runs under its own attempt id (ADR 0028 decision 6).

A real SQLite journal, the real checked-delete guard, and an in-memory fence repository that is a
real ``ErasureFenceRepository`` (the coordinator's switch) over the guard's fake store. Replay is
still the legacy path.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from menhir.infrastructure.erasure_attempt_guard import run_checked
from menhir.infrastructure.erasure_fence import ErasureFenceRepository, SealResult
from menhir.infrastructure.erasure_fence_attempts import (
    ErasureAttemptLostError,
    ReleaseResult,
    attempt_entry,
)
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_backend import SagaOwnershipRevoked
from menhir.infrastructure.namespace_erase_members import NamespaceMembers, member_hash
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import (
    MEMBERSHIP_CAPTURE_FAILED,
    PREPARE_FAILED,
    ErasureCoordinator,
    MembershipCaptureFailedError,
)
from menhir.services.saga_writer_heartbeat import SagaOwnershipLost
from menhir.services.scheduler_tasks_telemetry import erasure_fence_orphans
from tests.erasure_retry_claim import claim_for_retry
from tests.test_erasure_attempt_guard import _GuardStore

pytestmark = [pytest.mark.unit]

KEY = "team"


class _Fences(ErasureFenceRepository):
    """Fence entries in memory; the guard and ``lists_op`` read them with their real statements."""

    # The frozen, slotted parent's ``__setattr__`` cannot be used from a subclass.
    __setattr__ = object.__setattr__

    def __init__(self) -> None:
        super().__init__(_GuardStore())
        self.attempts: list[str | None] = []
        self.released: list[tuple[str, str | None]] = []
        self.receipts: list[tuple[str, list[str], list[str]]] = []
        self.seal_keys = [KEY]
        self.list_on_seal = True
        self.seal_error: str | None = None  # "before" or "after" the entry lands
        self.release_error = False
        self.on_seal: Callable[[str], None] | None = None

    # -------------------------------------------------------------- state
    def entry(self) -> tuple[list[str], list[str]]:
        fence = self._store.fence(KEY)
        return list(fence.erasing_ops), list(fence.erasing_attempts)

    def replace(self, op_id: str, attempt_id: str = "B") -> None:
        self._store.fence(KEY).erasing_attempts = [attempt_entry(op_id, attempt_id)]

    def open(self) -> None:
        fence = self._store.fence(KEY)
        fence.erasing_ops, fence.erasing_attempts = [], []

    def work_statements(self) -> list[str]:
        return self._store.work_statements

    # -------------------------------------------------------------- repository
    def _seal(self, op_id: str, attempt_id: str | None, owns: Any) -> SealResult:
        if self.on_seal is not None:
            self.on_seal(op_id)
        if owns is not None and not owns():
            raise ErasureAttemptLostError("not owned")
        self.attempts.append(attempt_id)
        if self.seal_error == "before":
            raise RuntimeError("seal failed")
        if self.list_on_seal:
            fence = self._store.fence(KEY)
            if op_id not in fence.erasing_ops:
                fence.erasing_ops.append(op_id)
            fence.erasing_attempts = [attempt_entry(op_id, attempt_id)] if attempt_id else []
        if self.seal_error == "after":
            raise RuntimeError("seal failed")
        return SealResult(namespace_keys=list(self.seal_keys), sealed_epoch=1)

    def seal_memory(self, op_id, targets, *, caller_namespace, attempt_id=None, owns=None):
        return self._seal(op_id, attempt_id, owns)

    def seal_namespace(self, op_id, namespace, *, attempt_id=None, owns=None):
        return self._seal(op_id, attempt_id, owns)

    def release(self, op_id):
        self.released.append((op_id, None))
        self.open()
        return [KEY]

    def release_attempt(self, op_id, attempt_id):
        if self.release_error:
            raise RuntimeError("release failed SECRET-DETAIL")
        ops, entries = self.entry()
        if op_id not in ops:
            return ReleaseResult()
        if entries != [attempt_entry(op_id, attempt_id)]:
            return ReleaseResult(attempt_lost=True)
        self.released.append((op_id, attempt_id))
        self.open()
        return ReleaseResult(released=[KEY])

    def read_purge_receipt_nodes(self, op_id):
        return list(self.receipts)

    def read_purge_receipt(self, op_id):
        return set(), set()

    def sealed_closure_uuids(self, op_id):
        return set()

    def rederive_flagged_uuids(self, erased):
        return set()

    # tests/test_erased_key_records.py runs the real record methods; here they would only add
    # statements to ``work_statements``.
    def record_namespace_keys(self, attempt, group_id, namespace):
        return 0

    def record_memory_keys(self, attempt, uuids, caller_namespace):
        return 0


class _Graph:
    """Every guarded write runs through the real ``run_checked`` against the fence entries."""

    def __init__(self, fences: _Fences) -> None:
        self.fences = fences
        self.backend = SimpleNamespace(erasure_fence=lambda: fences)
        self.events: list[str] = []
        self.attempts: list[Any] = []
        self.member_lists: list[list[str]] = [["n-1"]]
        self.hooks: dict[str, Callable[[], None]] = {}

    def _hook(self, name: str) -> None:
        hook = self.hooks.get(name)
        if hook is not None:
            hook()

    def _write(self, name: str, attempt: Any) -> int:
        self._hook(f"before_{name}")
        self.attempts.append(attempt)

        def work(_tx: Any) -> int:
            self._hook(f"during_{name}")
            self.events.append(name)
            return 1

        deleted = work(None) if attempt is None else run_checked(self.fences._store, attempt, work)
        self._hook(f"after_{name}")
        return deleted

    def capture_namespace_uuids(self, group_id, *, namespace=None):
        return list(self.member_lists[0])

    def live_node_uuids(self, uuids):
        return set()

    def namespace_reserved_episode_uuids(self, group_id, *, namespace=None):
        return []

    def capture_namespace_members(self, group_id, *, namespace=None):
        self._hook("list")
        listed = self.member_lists[0]
        if len(self.member_lists) > 1:
            self.member_lists.pop(0)
        return NamespaceMembers(
            frozenset(listed), frozenset(member_hash(f"uuid|{u}") for u in listed), 0
        )

    def delete_namespace(self, group_id, *, namespace=None, attempt=None):
        return self._write("delete", attempt)

    def purge_turn_evidence(self, namespace, *, attempt=None):
        return self._write("turns", attempt)

    def delete_memory_detailed(
        self, target, *, erased_uuids=None, deletable_entity_uuids=None,
        receipt_op=None, attempt=None,
    ):
        self._write("delete", attempt)
        return {"touched": True}

    def scrub_merge_audit_for_episodes(self, erased, deleted=None, *, receipt_op=None, attempt=None):
        self._write("scrub", attempt)
        return {}


class _Rig:
    def __init__(self, tmp_path) -> None:
        self.db = tmp_path / "t.db"
        McpTelemetryStore(db_path=self.db)._ensure_ready()
        self.fences = _Fences()
        self.graph = _Graph(self.fences)
        self.coord = ErasureCoordinator(
            graph_adapter=self.graph,
            journal=GraphOperationsJournal(db_path=self.db),
            subjects=ErasureSubjectStore(db_path=self.db),
        )

    def sql(self, query: str, *params: Any) -> list[tuple]:
        with closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute(query, params).fetchall()

    def row(self) -> dict[str, Any]:
        [(op_id,)] = self.sql("SELECT op_id FROM graph_operations")
        row = self.coord.journal.get(op_id)
        assert row is not None
        return row

    def steal(self) -> None:
        self.sql("UPDATE graph_operations SET owner_token = 'someone-else'")

    def subjects(self, kind: str) -> set[str]:
        rows = self.sql(
            "SELECT subject_value FROM erasure_subjects WHERE subject_type = ?", kind
        )
        return {value for (value,) in rows}

    def erase(self, shape: str) -> dict[str, Any]:
        if shape == "memory":
            return self.coord.erase_memory("root")
        return self.coord.erase_namespace(KEY)

    def replay(self) -> str:
        claim_for_retry(self.coord.journal)
        row = self.row()
        return self.coord.replay_prepared_row(row, owner_token=row["owner_token"])[0]


SHAPES = ["memory", "namespace"]


@pytest.mark.parametrize("shape", SHAPES)
def test_every_graph_write_carries_the_one_attempt_and_only_it_is_released(tmp_path, shape):
    rig = _Rig(tmp_path)
    out = rig.erase(shape)

    assert out["reason"] == "erased"
    [attempt_id] = rig.fences.attempts
    assert attempt_id
    expected = ["delete", "scrub"] if shape == "memory" else ["delete", "turns"]
    assert rig.graph.events == expected
    assert {(a.attempt_id, a.op_id, a.sealed, a.members) for a in rig.graph.attempts} == {
        (attempt_id, out["op_id"], True, None)
    }
    assert rig.fences.released == [(out["op_id"], attempt_id)]
    assert rig.fences.entry() == ([], [])


@pytest.mark.parametrize("keys,listed,sealed", [([], True, True), ([], False, False)])
def test_sealed_is_false_only_with_no_key_and_no_listing_fence(tmp_path, keys, listed, sealed):
    rig = _Rig(tmp_path)
    rig.fences.seal_keys, rig.fences.list_on_seal = keys, listed
    rig.erase("memory")
    assert {a.sealed for a in rig.graph.attempts} == {sealed}


def test_every_member_hash_is_stored_including_uuid_ones(tmp_path):
    rig = _Rig(tmp_path)
    rig.erase("namespace")
    assert rig.subjects("GRAPH_MEMBER") == {member_hash("uuid|n-1")}
    assert "n-1" in rig.subjects("NODE_UUID")


def test_prepare_and_the_member_list_commit_together_or_not_at_all(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    real = ErasureSubjectStore.record_subjects

    def fail_on_members(self, op_id, subjects, *, conn=None):
        if any(kind == "GRAPH_MEMBER" for kind, _ in subjects):
            raise sqlite3.OperationalError("disk full")
        return real(self, op_id, subjects, conn=conn)

    monkeypatch.setattr(ErasureSubjectStore, "record_subjects", fail_on_members)
    assert rig.erase("namespace")["reason"] == PREPARE_FAILED
    assert rig.sql("SELECT op_id FROM graph_operations") == []
    assert rig.sql("SELECT op_id FROM erasure_subjects") == []
    assert rig.graph.events == []


def test_additions_found_after_the_seal_are_stored_before_the_first_delete(tmp_path):
    rig = _Rig(tmp_path)
    rig.graph.member_lists = [["n-1"], ["n-1", "n-late"]]
    seen: list[tuple[bool, bool]] = []
    rig.graph.hooks["before_delete"] = lambda: seen.append((
        "n-late" in rig.subjects("NODE_UUID"),
        member_hash("uuid|n-late") in rig.subjects("GRAPH_MEMBER"),
    ))
    rig.erase("namespace")
    assert seen == [(True, True)]
    # The additions also reach the sidecar purge.
    assert rig.sql(
        "SELECT purged_at IS NOT NULL FROM erasure_subjects "
        "WHERE subject_type = 'NODE_UUID' AND subject_value = 'n-late'"
    ) == [(1,)]


def test_failed_listing_before_prepare_abstains(tmp_path):
    rig = _Rig(tmp_path)

    def boom() -> None:
        raise RuntimeError("unreadable")

    rig.graph.hooks["list"] = boom
    assert rig.erase("namespace")["reason"] == MEMBERSHIP_CAPTURE_FAILED
    assert rig.sql("SELECT op_id FROM graph_operations") == []
    assert rig.graph.events == [] and rig.fences.attempts == []


def test_failed_listing_after_the_seal_deletes_nothing_and_stays_closed(tmp_path):
    rig = _Rig(tmp_path)
    calls: list[int] = []

    def boom_second() -> None:
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("unreadable")

    rig.graph.hooks["list"] = boom_second
    with pytest.raises(MembershipCaptureFailedError):
        rig.erase("namespace")
    assert rig.graph.events == [] and rig.fences.released == []
    assert rig.fences.entry()[0] == [rig.row()["op_id"]]


def _fail() -> None:
    raise RuntimeError("injected")


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    "point", ["seal", "floors", "before_delete", "during_delete", "after_delete", "record"]
)
def test_a_failed_first_attempt_stays_closed_and_a_retry_finishes(
    tmp_path, monkeypatch, shape, point
):
    if shape == "memory" and point == "floors":
        pytest.skip("a memory erase raises no floors")
    rig = _Rig(tmp_path)
    with monkeypatch.context() as patched:
        if point == "seal":
            rig.fences.seal_error = "after"
        elif point == "floors":
            patched.setattr(ErasureCoordinator, "_raise_floors", lambda *a: _fail())
        elif point == "record":
            patched.setattr(
                GraphOperationsJournal, "record_graph_step_finished", lambda *a, **k: _fail()
            )
        else:
            rig.graph.hooks[point] = _fail
        with pytest.raises(RuntimeError):
            rig.erase(shape)

    op_id = rig.row()["op_id"]
    assert rig.fences.released == []
    assert rig.fences.entry()[0] == [op_id]  # a writer is still refused
    assert rig.row()["state"] == "PREPARED" and "RuntimeError" in rig.row()["last_error"]

    rig.fences.seal_error = None
    rig.graph.hooks.clear()
    assert rig.replay() == "REPLAYED"
    assert rig.fences.entry() == ([], [])


@pytest.mark.parametrize("shape", SHAPES)
def test_a_seal_that_never_landed_leaves_the_namespace_open(tmp_path, shape):
    rig = _Rig(tmp_path)
    rig.fences.seal_error = "before"
    with pytest.raises(RuntimeError, match="seal failed"):
        rig.erase(shape)
    assert rig.fences.entry() == ([], []) and rig.graph.events == []
    assert rig.row()["state"] == "PREPARED"
    assert "blocked" not in rig.row()["last_error"]


def _assert_lost_and_untouched(rig: _Rig, shape: str, entry: tuple[list[str], list[str]]) -> None:
    assert rig.fences.released == []
    assert rig.fences.entry() == entry
    row = rig.row()
    assert row["state"] == "PREPARED"
    assert not row["last_error"]
    assert rig.sql("SELECT COUNT(*) FROM erasure_subjects WHERE purged_at IS NOT NULL "
                   "AND subject_type != 'GRAPH_MEMBER'") == [(0,)]


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("point", ["before_delete", "after_delete"])
def test_a_replaced_attempt_releases_nothing_and_writes_nothing(tmp_path, shape, point):
    """C1/S6: replaced before a write, the write is refused; replaced after it, the release is."""
    rig = _Rig(tmp_path)
    later = "before_scrub" if shape == "memory" else "before_turns"
    rig.graph.hooks[point if point == "before_delete" else later] = (
        lambda: rig.fences.replace(rig.row()["op_id"])
    )
    with pytest.raises(ErasureAttemptLostError):
        rig.erase(shape)

    assert rig.graph.events == ([] if point == "before_delete" else ["delete"])
    op_id = rig.row()["op_id"]
    _assert_lost_and_untouched(rig, shape, ([op_id], [attempt_entry(op_id, "B")]))


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("finished", [False, True])
def test_a_replacement_between_the_record_and_the_release_stops_before_the_purge(
    tmp_path, monkeypatch, shape, finished
):
    """C2: with the replacement's fence held, or already finished and open again."""
    rig = _Rig(tmp_path)
    real = GraphOperationsJournal.record_graph_step_finished

    def record_then_replace(self, op_id, **kwargs):
        real(self, op_id, **kwargs)
        rig.fences.open() if finished else rig.fences.replace(op_id)

    monkeypatch.setattr(GraphOperationsJournal, "record_graph_step_finished", record_then_replace)
    with pytest.raises(ErasureAttemptLostError):
        rig.erase(shape)

    op_id = rig.row()["op_id"]
    entry = ([], []) if finished else ([op_id], [attempt_entry(op_id, "B")])
    _assert_lost_and_untouched(rig, shape, entry)


@pytest.mark.parametrize("shape", SHAPES)
def test_a_late_delete_after_the_replacement_finished_changes_nothing(tmp_path, shape):
    rig = _Rig(tmp_path)
    rig.graph.hooks["before_delete"] = rig.fences.open
    with pytest.raises(ErasureAttemptLostError):
        rig.erase(shape)
    assert rig.graph.events == []
    _assert_lost_and_untouched(rig, shape, ([], []))


@pytest.mark.parametrize("shape", SHAPES)
def test_a_row_taken_before_the_seal_writes_no_fence_and_no_journal(tmp_path, shape):
    rig = _Rig(tmp_path)
    rig.fences.on_seal = lambda _op: rig.steal()
    with pytest.raises(ErasureAttemptLostError):
        rig.erase(shape)
    assert rig.graph.events == [] and rig.fences.attempts == []
    assert not rig.row()["last_error"]


def test_a_row_taken_after_the_seal_adds_nothing_to_the_member_list(tmp_path):
    rig = _Rig(tmp_path)
    rig.graph.member_lists = [["n-1"], ["n-1", "n-late"]]
    calls: list[int] = []

    def steal_on_second() -> None:
        calls.append(1)
        if len(calls) == 2:
            rig.steal()

    rig.graph.hooks["list"] = steal_on_second
    with pytest.raises(ErasureAttemptLostError):
        rig.erase("namespace")
    assert "n-late" not in rig.subjects("NODE_UUID")
    assert rig.subjects("GRAPH_MEMBER") == {member_hash("uuid|n-1")}
    assert rig.graph.events == [] and rig.fences.released == []


def test_receipts_are_recorded_then_cleared_under_the_attempt(tmp_path):
    rig = _Rig(tmp_path)
    rig.graph.hooks["after_scrub"] = lambda: rig.fences.receipts.append(("root", ["d-1"], ["f-1"]))
    rig.erase("memory")
    assert rig.subjects("DERIVED_UUID") == {"d-1"}
    assert rig.subjects("FLAGGED_UUID") == {"f-1"}
    [statement] = [s for s in rig.fences.work_statements() if "ErasurePurgeReceipt" in s]
    assert "r.deleted, []) = $deleted" in statement


def test_a_replaced_attempt_does_not_clear_receipts(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    real = GraphOperationsJournal.record_graph_step_finished

    def record_then_replace(self, op_id, **kwargs):
        real(self, op_id, **kwargs)
        rig.fences.receipts.append(("root", ["d-1"], []))
        rig.fences.replace(op_id)

    monkeypatch.setattr(GraphOperationsJournal, "record_graph_step_finished", record_then_replace)
    with pytest.raises(ErasureAttemptLostError):
        rig.erase("memory")
    assert rig.fences.work_statements() == []


def test_a_failing_release_is_reported_as_before(tmp_path, caplog):
    rig = _Rig(tmp_path)
    rig.fences.release_error = True
    out = rig.erase("memory")
    assert "fence_release_failed" in out["incomplete_reasons"]
    assert "fence release failed: RuntimeError" in caplog.text
    assert "SECRET-DETAIL" not in caplog.text


def test_a_failing_release_does_not_hide_the_delete_error(tmp_path):
    rig = _Rig(tmp_path)
    rig.fences.release_error = True
    rig.graph.hooks["during_delete"] = _fail
    with pytest.raises(RuntimeError, match="injected"):
        rig.erase("memory")


def _purged_count(rig: _Rig) -> int:
    [(count,)] = rig.sql(
        "SELECT COUNT(*) FROM erasure_subjects WHERE purged_at IS NOT NULL "
        "AND subject_type != 'GRAPH_MEMBER'"
    )
    return count


@pytest.mark.parametrize("shape", SHAPES)
def test_a_revocation_at_the_release_stops_before_the_purge(tmp_path, shape):
    rig = _Rig(tmp_path)

    def revoked(_op_id: str, _attempt_id: str) -> None:
        raise SagaOwnershipRevoked("revoked")

    rig.fences.release_attempt = revoked

    with pytest.raises(SagaOwnershipRevoked):
        rig.erase(shape)

    assert rig.row()["state"] == "PREPARED" and _purged_count(rig) == 0


@pytest.mark.parametrize("shape", SHAPES)
def test_a_row_taken_before_the_purge_is_neither_purged_nor_written(tmp_path, monkeypatch, shape):
    rig = _Rig(tmp_path)
    real = ErasureCoordinator._read_graph_step_record
    written: list[str] = []
    record_attempt = GraphOperationsJournal.record_attempt

    def take_then_read(self, op_id):
        rig.sql("UPDATE graph_operations SET owner_token = 'other', last_error = 'theirs'")
        return real(self, op_id)

    def spy(self, op_id, **kwargs):
        written.append(op_id)
        return record_attempt(self, op_id, **kwargs)

    monkeypatch.setattr(ErasureCoordinator, "_read_graph_step_record", take_then_read)
    monkeypatch.setattr(GraphOperationsJournal, "record_attempt", spy)

    with pytest.raises(ErasureAttemptLostError):
        rig.erase(shape)

    row = rig.row()
    assert (row["state"], row["last_error"]) == ("PREPARED", "theirs")
    assert written == [] and _purged_count(rig) == 0


@pytest.mark.parametrize(
    ("error", "stored"),
    [
        (RuntimeError("receipt SECRET-DETAIL"), "RuntimeError"),
        (ErasureAttemptLostError("lost"), None),
        (SagaOwnershipLost("lost"), None),
        (SagaOwnershipRevoked("revoked"), None),
    ],
    ids=lambda value: type(value).__name__,
)
def test_a_failed_receipt_checkpoint_at_the_release_is_recorded_by_type(
    tmp_path, monkeypatch, error, stored
):
    rig = _Rig(tmp_path)
    real = GraphOperationsJournal.record_graph_step_finished

    def fail_receipt(_op_id: str) -> None:
        raise error

    def arm_after_the_record(self, op_id, **kwargs):
        done = real(self, op_id, **kwargs)
        # The seal reads receipts too; only the read before the release is under test.
        rig.fences.read_purge_receipt_nodes = fail_receipt
        return done

    monkeypatch.setattr(
        GraphOperationsJournal, "record_graph_step_finished", arm_after_the_record
    )

    with pytest.raises(type(error)):
        rig.erase("memory")

    assert (rig.row()["last_error"] or None) == stored
    assert rig.row()["state"] == "PREPARED" and rig.fences.released == []


# ---------------------------------------------------------------------------------------------
# The view rebuild runs after the release, and never changes the erase
# ---------------------------------------------------------------------------------------------
def _record_repairs(rig: _Rig) -> list[tuple]:
    calls: list[tuple] = []

    def repair(*, op_id=None):
        calls.append((op_id, rig.fences.entry(), _purged_count(rig), list(rig.graph.events)))
        return {"repaired": 0, "failed": 0}

    rig.graph.repair_erased_projections = repair
    return calls


@pytest.mark.parametrize("shape", SHAPES)
def test_views_are_rebuilt_once_after_the_release_and_before_the_purge(tmp_path, shape):
    rig = _Rig(tmp_path)
    calls = _record_repairs(rig)

    out = rig.erase(shape)

    assert out["reason"] == "erased"
    written = ["delete", "scrub"] if shape == "memory" else ["delete", "turns"]
    # The fence is already open and nothing in the sidecar is purged yet.
    assert calls == [(out["op_id"], ([], []), 0, written)]
    assert _purged_count(rig) > 0


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("outcome", ["raises", "reports_failures"])
def test_a_failed_view_rebuild_leaves_the_erase_as_it_was(tmp_path, caplog, shape, outcome):
    baseline = _Rig(tmp_path / "a").erase(shape)
    rig = _Rig(tmp_path / "b")

    def repair(*, op_id=None):
        if outcome == "raises":
            raise RuntimeError("could not rebuild SECRET-DETAIL")
        return {"repaired": 0, "failed": 2}

    rig.graph.repair_erased_projections = repair

    out = rig.erase(shape)

    assert {k: v for k, v in out.items() if k != "op_id"} == {
        k: v for k, v in baseline.items() if k != "op_id"
    }
    assert rig.row()["state"] == "COMMITTED"
    assert "SECRET-DETAIL" not in caplog.text
    if outcome == "raises":
        assert f"erasure {out['op_id']}: view rebuild failed: RuntimeError" in caplog.text


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("error", [SagaOwnershipRevoked, SagaOwnershipLost])
def test_a_lost_owner_during_the_rebuild_stops_before_the_purge(tmp_path, shape, error):
    rig = _Rig(tmp_path)

    def repair(*, op_id=None):
        raise error("revoked")

    rig.graph.repair_erased_projections = repair

    with pytest.raises(error):
        rig.erase(shape)

    assert rig.row()["state"] == "PREPARED" and _purged_count(rig) == 0
    assert rig.fences.entry() == ([], [])


@pytest.mark.parametrize("shape", SHAPES)
def test_a_failed_release_leaves_the_rebuild_to_the_sweep(tmp_path, monkeypatch, shape):
    rig = _Rig(tmp_path)
    calls = _record_repairs(rig)
    rig.fences.release_error = True

    out = rig.erase(shape)

    assert "fence_release_failed" in out["incomplete_reasons"]
    assert calls == []

    def release_orphans(_journal):
        rig.fences.release(out["op_id"])
        return [out["op_id"]]

    rig.fences.release_orphans = release_orphans
    monkeypatch.setattr(
        "menhir.services.erasure_coordinator.ErasureCoordinator", lambda **_: rig.coord
    )
    swept = asyncio.run(erasure_fence_orphans(rig.graph))

    assert swept["released"] == [out["op_id"]]
    assert [(op_id, entry) for op_id, entry, _, _ in calls] == [(None, ([], []))]


@pytest.mark.parametrize("shape", SHAPES)
def test_a_replay_of_a_recorded_delete_rebuilds_under_the_same_op_id(
    tmp_path, monkeypatch, shape
):
    """Stopped between the release and the rebuild: the replay must still ask for this op."""
    from tests.test_erasure_attempt_replay import _ReplayRig

    rig = _ReplayRig(tmp_path)
    asked: list[str | None] = []

    def stop(*, op_id=None):
        raise SagaOwnershipLost("stopped before the rebuild")

    rig.graph.repair_erased_projections = stop
    with pytest.raises(SagaOwnershipLost):
        rig.erase(shape)
    op_id = rig.row()["op_id"]
    rig.graph.events.clear()

    def repair(*, op_id=None):
        asked.append(op_id)
        return {"repaired": 1, "failed": 0}

    rig.graph.repair_erased_projections = repair

    assert rig.outcome() == "REPLAYED"

    assert "delete" not in rig.graph.events
    assert asked == [op_id]
