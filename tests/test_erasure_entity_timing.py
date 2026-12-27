"""A previewed derived entity/fact that survives the delete must not stay denylisted."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from menhir.infrastructure.erasure_fence_attempts import ErasureAttemptLostError
from menhir.infrastructure.erasure_subjects import (
    release_flagged_survivors,
    suppressed_node_uuids,
)
from menhir.infrastructure.graph_operations_graph_step import parse_graph_step_record
from menhir.infrastructure.telemetry.lifecycle_store import _subject_rows_refuse
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import ERASED
from menhir.services.erasure_request import EraseName
from menhir.services.saga_reconcile_outcomes import REPLAYED
from tests.erasure_retry_claim import claim_for_retry
from tests.test_erasure_attempt_wiring import _Fences, _Graph, _Rig, _fail

pytestmark = [pytest.mark.unit]

ENTITY = "entity-kept-by-another-source"
FACT = "fact-kept-by-another-source"


class _PreviewGraph(_Graph):
    """Preview says both derived ids will be deleted; the delete reports them flagged."""

    def __init__(self, fences, *, entity: str, fact: str) -> None:
        super().__init__(fences)
        self.entity = entity
        self.fact = fact
        self.deleted_targets: list[str] = []

    def erasure_derived_preview(self, targets, *, twin_found=False):
        return {"entities_delete": [self.entity], "edges_delete": [self.fact]}

    def delete_memory_detailed(
        self, target, *, erased_uuids=None, deletable_entity_uuids=None,
        receipt_op=None, attempt=None, **kwargs,
    ):
        self._write("delete", attempt)
        self.deleted_targets.append(target)
        return {
            "touched": True,
            "derived_entities_deleted_uuids": [],
            "derived_edges_deleted_uuids": [],
            "derived_entities_flagged_uuids": [self.entity],
            "derived_edges_flagged_uuids": [self.fact],
        }


class _PreviewRig(_Rig):
    def __init__(self, tmp_path) -> None:
        super().__init__(tmp_path)
        self.graph = _PreviewGraph(self.fences, entity=ENTITY, fact=FACT)
        self.coord.graph_adapter = self.graph

    def denylisted(self, subject: str) -> bool:
        return bool(
            self.sql(
                "SELECT 1 FROM erased_subject_denylist WHERE subject_value = ?", subject
            )
        )

    def sealed_epoch(self) -> int:
        record = parse_graph_step_record(self.row()["erasure_graph_step"])
        assert record is not None
        return int(record["bounds"]["sealed_epoch"])

    def refuses(self, subject: str, read_epoch: int) -> bool:
        with closing(sqlite3.connect(self.db)) as conn:
            tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name IN ('erasure_subjects', 'erased_subject_denylist', "
                    "'erased_subject_release')"
                )
            }
            return _subject_rows_refuse(conn, tables, subject, read_epoch)


def _assert_history_reopens(tmp_path, subject: str) -> None:
    rig = _PreviewRig(tmp_path)
    out = rig.erase("memory")
    assert out["reason"] == ERASED
    epoch = rig.sealed_epoch()
    assert epoch >= 1
    assert not rig.denylisted(subject)
    assert rig.refuses(subject, epoch) is False
    assert rig.refuses(subject, epoch - 1) is True


def test_preview_entity_that_survives_is_not_denylisted(tmp_path):
    _assert_history_reopens(tmp_path, ENTITY)


def test_preview_fact_that_survives_is_not_denylisted(tmp_path):
    _assert_history_reopens(tmp_path, FACT)


REPAIR = "repair-keyed-by-deleted-derived"
BAD_REQUEST = "{not json"


class _TimingFences(_Fences):
    """Adds seal markers, repair lookups and the attempt take a replay uses."""

    def __init__(self) -> None:
        super().__init__()
        self.markers: set[str] = set()
        self.rederive_calls: list[set[str]] = []
        self.rederive_result: set[str] = set()

    def sealed_closure_uuids(self, op_id):
        return set(self.markers)

    def rederive_flagged_uuids(self, erased):
        self.rederive_calls.append(set(erased))
        return set(self.rederive_result)

    def _take(self, op_id, attempt_id, owns):
        if not owns():
            raise ErasureAttemptLostError("not owned")
        if op_id not in self.entry()[0]:
            return 0
        self.replace(op_id, attempt_id)
        return 1

    def take_attempt_for_memory_replay(self, op_id, attempt_id, owns):
        return self._take(op_id, attempt_id, owns)

    def take_attempt_for_namespace_replay(self, op_id, attempt_id, owns):
        return self._take(op_id, attempt_id, owns)


class _ReceiptCrashGraph(_Graph):
    """The first delete records a purge receipt, then crashes before the checkpoint."""

    def __init__(self, fences, *, deleted_entity, survivor, deleted_fact) -> None:
        super().__init__(fences)
        self.deleted_entity = deleted_entity
        self.survivor = survivor
        self.deleted_fact = deleted_fact
        self.crashed = False

    def erasure_derived_preview(self, targets, *, twin_found=False):
        return {
            "entities_delete": [self.deleted_entity, self.survivor],
            "edges_delete": [self.deleted_fact],
        }

    def delete_memory_detailed(
        self, target, *, erased_uuids=None, deletable_entity_uuids=None,
        receipt_op=None, attempt=None, **kwargs,
    ):
        self._write("delete", attempt)
        if not self.crashed:
            self.crashed = True
            self.fences.receipts.append(
                (target, [self.deleted_entity, self.deleted_fact], [self.survivor], 0)
            )
            raise RuntimeError("crash before cascade checkpoint")
        return {
            "touched": True,
            "derived_entities_deleted_uuids": [],
            "derived_edges_deleted_uuids": [],
            "derived_entities_flagged_uuids": [self.survivor],
            "derived_edges_flagged_uuids": [],
        }


class _TargetGraph(_Graph):
    """Records the uuids passed to the memory delete."""

    def __init__(self, fences) -> None:
        super().__init__(fences)
        self.deleted_targets: list[str] = []

    def delete_memory_detailed(
        self, target, *, erased_uuids=None, deletable_entity_uuids=None,
        receipt_op=None, attempt=None, **kwargs,
    ):
        self.deleted_targets.append(target)
        return super().delete_memory_detailed(
            target, erased_uuids=erased_uuids,
            deletable_entity_uuids=deletable_entity_uuids,
            receipt_op=receipt_op, attempt=attempt,
        )


class _TimingRig(_PreviewRig):
    def __init__(self, tmp_path, graph=None) -> None:
        super().__init__(tmp_path)
        self.fences = _TimingFences()
        self.graph = graph(self.fences) if graph is not None else _PreviewGraph(
            self.fences, entity=ENTITY, fact=FACT
        )
        self.coord.graph_adapter = self.graph


def _replay(rig: _TimingRig, *, named=None) -> str:
    claim_for_retry(rig.coord.journal)
    row = rig.row()
    return rig.coord.replay_prepared_row(
        row, owner_token=row["owner_token"], named=named
    )[0]


def test_replay_after_uncheckpointed_delete_denylists_only_deleted_derived(tmp_path):
    deleted_entity = "entity-deleted-derived"
    survivor = "entity-surviving-derived"
    deleted_fact = "fact-deleted-derived"
    rig = _TimingRig(
        tmp_path,
        graph=lambda fences: _ReceiptCrashGraph(
            fences,
            deleted_entity=deleted_entity,
            survivor=survivor,
            deleted_fact=deleted_fact,
        ),
    )
    rig.fences.rederive_result = {REPAIR}
    with pytest.raises(RuntimeError):
        rig.erase("memory")
    assert rig.row()["state"] == "PREPARED"
    assert len(rig.fences.receipts) == 1

    assert _replay(rig) == REPLAYED
    assert rig.row()["state"] == "COMMITTED"
    assert rig.fences.rederive_calls
    assert {deleted_entity, deleted_fact} <= rig.fences.rederive_calls[-1]
    assert REPAIR in rig.subjects("FLAGGED_UUID")
    denylisted = {value for (value,) in rig.sql(
        "SELECT subject_value FROM erased_subject_denylist"
    )}
    assert denylisted == {"root", deleted_entity, deleted_fact}
    assert survivor not in denylisted


def test_seal_marker_equal_to_preview_entity_is_never_node_uuid_on_replay(tmp_path):
    rig = _TimingRig(tmp_path)
    rig.graph.hooks["before_delete"] = _fail
    with pytest.raises(RuntimeError):
        rig.erase("memory")
    rig.graph.hooks.clear()
    rig.fences.markers = {ENTITY}
    assert ENTITY in rig.subjects("FLAGGED_UUID")
    assert ENTITY not in rig.subjects("NODE_UUID")

    assert _replay(rig) == REPLAYED
    assert rig.row()["state"] == "COMMITTED"
    assert ENTITY not in rig.subjects("NODE_UUID")
    assert not rig.denylisted(ENTITY)


def test_restored_inventory_records_seal_marker_twin_as_node_uuid(tmp_path):
    twin = "root-twin"
    rig = _TimingRig(tmp_path, graph=_TargetGraph)
    rig.graph.hooks["before_delete"] = _fail
    with pytest.raises(RuntimeError):
        rig.erase("memory")
    rig.graph.hooks.clear()
    op_id = rig.row()["op_id"]
    rig.sql("DELETE FROM erasure_subjects WHERE op_id = ?", op_id)
    rig.sql(
        "UPDATE graph_operations SET request_json = ? WHERE op_id = ?",
        BAD_REQUEST, op_id,
    )
    rig.fences.markers = {twin}
    assert _replay(rig, named=EraseName(memory="root")) == REPLAYED
    assert rig.row()["state"] == "COMMITTED"
    assert twin in rig.subjects("NODE_UUID")
    assert twin in rig.graph.deleted_targets
    assert "root" in rig.graph.deleted_targets


# ---------------------------------------------------------------------------------------------
# A refused seal erased nothing: the previewed survivors must not stay suppressed
# ---------------------------------------------------------------------------------------------
class _RefusingFences(_TimingFences):
    """The memory seal refuses this caller before it writes any fence entry."""

    def seal_memory(self, op_id, targets, *, caller_namespace, attempt_id=None, owns=None):
        raise PermissionError("seal refused")


class _RefusingRig(_TimingRig):
    def __init__(self, tmp_path) -> None:
        super().__init__(tmp_path)
        self.fences = _RefusingFences()
        self.graph = _PreviewGraph(self.fences, entity=ENTITY, fact=FACT)
        self.coord.graph_adapter = self.graph


def test_a_refused_seal_forgets_the_previewed_flagged_subjects(tmp_path):
    rig = _RefusingRig(tmp_path)
    with pytest.raises(PermissionError):
        rig.erase("memory")

    assert rig.subjects("FLAGGED_UUID") == set()
    assert rig.subjects("NODE_UUID") == {"root"}
    assert suppressed_node_uuids(rig.db, [ENTITY, FACT]) == frozenset()
    assert not rig.denylisted(ENTITY)
    assert not rig.denylisted(FACT)


def test_old_derived_preview_rows_still_replay_and_stay_denylisted(tmp_path):
    rig = _TimingRig(tmp_path)
    rig.graph.hooks["before_delete"] = _fail
    with pytest.raises(RuntimeError):
        rig.erase("memory")
    rig.graph.hooks.clear()
    op_id = rig.row()["op_id"]
    # The old PREPARE stored the preview as DERIVED_UUID and denylisted it.
    rig.sql(
        "UPDATE erasure_subjects SET subject_type = 'DERIVED_UUID' "
        "WHERE op_id = ? AND subject_type = 'FLAGGED_UUID'",
        op_id,
    )
    rig.sql(
        "INSERT OR IGNORE INTO erased_subject_denylist (subject_value, op_id) "
        "SELECT subject_value, op_id FROM erasure_subjects "
        "WHERE op_id = ? AND subject_type = 'DERIVED_UUID'",
        op_id,
    )

    assert _replay(rig) == REPLAYED
    assert rig.row()["state"] == "COMMITTED"
    assert rig.denylisted(ENTITY) and rig.denylisted(FACT)
    assert not {ENTITY, FACT} & rig.subjects("NODE_UUID")
    assert not {ENTITY, FACT} & set(rig.graph.deleted_targets)


class _DeletedDerivedGraph(_Graph):
    """Preview names one derived entity; the cascade reports it deleted."""

    def __init__(self, fences, *, entity: str) -> None:
        super().__init__(fences)
        self.entity = entity

    def erasure_derived_preview(self, targets, *, twin_found=False):
        return {"entities_delete": [self.entity], "edges_delete": []}

    def delete_memory_detailed(
        self, target, *, erased_uuids=None, deletable_entity_uuids=None,
        receipt_op=None, attempt=None, **kwargs,
    ):
        self._write("delete", attempt)
        return {
            "touched": True,
            "derived_entities_deleted_uuids": [self.entity],
            "derived_edges_deleted_uuids": [],
            "derived_entities_flagged_uuids": [],
            "derived_edges_flagged_uuids": [],
        }


def test_a_cascade_deleted_entity_is_denylisted_at_every_epoch(tmp_path):
    entity = "entity-deleted-by-cascade"
    rig = _TimingRig(
        tmp_path, graph=lambda fences: _DeletedDerivedGraph(fences, entity=entity)
    )
    assert rig.erase("memory")["reason"] == ERASED
    assert rig.denylisted(entity)
    epoch = rig.sealed_epoch()
    assert rig.refuses(entity, epoch) is True
    assert rig.refuses(entity, epoch + 1) is True
    assert rig.refuses(entity, 10**9) is True


def test_surviving_preview_entity_history_writes_at_sealed_epoch(tmp_path):
    rig = _PreviewRig(tmp_path)
    assert rig.erase("memory")["reason"] == ERASED
    epoch = rig.sealed_epoch()
    assert epoch >= 1
    store = McpTelemetryStore(db_path=rig.db)
    assert store.record_memory_revision_unless_erased(
        node_uuid=ENTITY,
        field="content",
        old_value="early",
        new_value="early",
        changed_by="ingest",
        read_epoch=epoch - 1,
    ) is False
    assert store.record_memory_revision_unless_erased(
        node_uuid=ENTITY,
        field="content",
        old_value="before",
        new_value="after",
        changed_by="ingest",
        read_epoch=epoch,
    ) is True
    assert rig.sql(
        "SELECT old_value, new_value FROM memory_revisions WHERE node_uuid = ?", ENTITY
    ) == [("before", "after")]


def test_flagged_survivor_release_skips_closure_rows_and_denylist(tmp_path):
    rig = _PreviewRig(tmp_path)
    rig.coord.subjects.ensure_ready()
    rig.sql(
        "INSERT INTO erasure_subjects "
        "(op_id, subject_type, subject_value, recorded_at) VALUES "
        "('op-flag', 'FLAGGED_UUID', 'node-blocked', 'now'), "
        "('op-flag', 'FLAGGED_UUID', 'derived-blocked', 'now'), "
        "('op-flag', 'FLAGGED_UUID', 'denied', 'now')"
    )
    rig.sql(
        "INSERT INTO erasure_subjects "
        "(op_id, subject_type, subject_value, recorded_at) VALUES "
        "('other-op', 'NODE_UUID', 'node-blocked', 'now'), "
        "('other-op', 'DERIVED_UUID', 'derived-blocked', 'now')"
    )
    rig.sql(
        "INSERT INTO erased_subject_denylist (subject_value, op_id) "
        "VALUES ('denied', 'other-op')"
    )
    with closing(sqlite3.connect(rig.db)) as conn:
        assert release_flagged_survivors(conn, op_id="op-flag", epoch=5) == 0
        conn.commit()
    assert rig.sql("SELECT subject_value FROM erased_subject_release") == []
    assert rig.sql(
        "SELECT subject_value, op_id FROM erased_subject_denylist"
    ) == [("denied", "other-op")]


def test_flagged_survivor_release_with_epoch_zero_writes_nothing(tmp_path):
    rig = _PreviewRig(tmp_path)
    rig.coord.subjects.ensure_ready()
    rig.sql(
        "INSERT INTO erasure_subjects "
        "(op_id, subject_type, subject_value, recorded_at) "
        "VALUES ('op-flag', 'FLAGGED_UUID', 'survivor', 'now')"
    )
    with closing(sqlite3.connect(rig.db)) as conn:
        assert release_flagged_survivors(conn, op_id="op-flag", epoch=0) == 0
        conn.commit()
    assert rig.sql("SELECT subject_value FROM erased_subject_release") == []


def test_flagged_survivor_release_subject_epochs_override_epoch(tmp_path):
    rig = _PreviewRig(tmp_path)
    rig.coord.subjects.ensure_ready()
    rig.sql(
        "INSERT INTO erasure_subjects "
        "(op_id, subject_type, subject_value, recorded_at) VALUES "
        "('op-flag', 'FLAGGED_UUID', 'early', 'now'), "
        "('op-flag', 'FLAGGED_UUID', 'late', 'now')"
    )
    with closing(sqlite3.connect(rig.db)) as conn:
        released = release_flagged_survivors(
            conn, op_id="op-flag", epoch=5, subject_epochs={"late": 9}
        )
        conn.commit()
    assert released == 2
    assert rig.sql(
        "SELECT subject_value, epoch FROM erased_subject_release ORDER BY subject_value"
    ) == [("early", 5), ("late", 9)]


def test_history_written_for_a_cascade_deleted_entity_is_purged(tmp_path):
    entity = "entity-written-then-deleted"
    rig = _TimingRig(
        tmp_path, graph=lambda fences: _DeletedDerivedGraph(fences, entity=entity)
    )
    written: list[int] = []

    def write_history() -> None:
        McpTelemetryStore(db_path=rig.db).record_memory_revision(
            node_uuid=entity,
            field="content",
            old_value="before",
            new_value="after",
            changed_by="ingest",
        )
        written.append(1)

    rig.graph.hooks["during_delete"] = write_history
    assert rig.erase("memory")["reason"] == ERASED
    assert written == [1]
    assert rig.sql(
        "SELECT COUNT(*) FROM memory_revisions WHERE node_uuid = ? "
        "AND (old_value IS NOT NULL OR new_value IS NOT NULL)",
        entity,
    ) == [(0,)]
    assert rig.refuses(entity, rig.sealed_epoch()) is True
    assert rig.sql(
        "SELECT epoch FROM erased_subject_release WHERE subject_value = ?", entity
    ) == []


def test_replayed_erase_releases_survivors(tmp_path):
    rig = _TimingRig(tmp_path)
    rig.graph.hooks["before_delete"] = _fail
    with pytest.raises(RuntimeError):
        rig.erase("memory")
    rig.graph.hooks.clear()
    rig.fences.markers = {ENTITY}
    assert _replay(rig) == REPLAYED
    assert rig.row()["state"] == "COMMITTED"
    sealed_epoch = rig.sealed_epoch()
    assert sealed_epoch >= 1
    assert rig.refuses(ENTITY, sealed_epoch) is False


# ---------------------------------------------------------------------------------------------
# A derived entity the delete finds only after PREPARE: locked, deleted, held or refused
# ---------------------------------------------------------------------------------------------
from collections.abc import Callable

from menhir.infrastructure.erasure_late_locks import LateEntityLockedError
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.services.erasure_coordinator import ERASED_INCOMPLETE

LATE = "entity-found-late-at-delete"
OTHER_OP = "op-other-holder"


class _LateEntityGraph(_Graph):
    """PREPARE's preview is empty; every later preview names LATE.

    The delete reports LATE deleted only while it is in ``deletable_entity_uuids`` (and the
    cascade chooses to delete it); otherwise it reports LATE flagged.
    """

    def __init__(self, fences, *, late: str) -> None:
        super().__init__(fences)
        self.late = late
        self.preview_calls = 0
        self.preview_late = True
        self.raise_deletes = 0
        self.flag_only = False
        self.delete_targets: list[str] = []
        self.deletable_seen: list[list[str]] = []
        self.lock_probe: Callable[[], list[tuple]] | None = None
        self.locks_during_delete: list[list[tuple]] = []

    def erasure_derived_preview(self, targets, *, twin_found=False):
        self.preview_calls += 1
        if self.preview_calls == 1 or not self.preview_late:
            return {"entities_delete": [], "edges_delete": []}
        return {"entities_delete": [self.late], "edges_delete": []}

    def delete_memory_detailed(
        self, target, *, erased_uuids=None, deletable_entity_uuids=None,
        receipt_op=None, attempt=None, **kwargs,
    ):
        deletable = list(deletable_entity_uuids or ())
        self.delete_targets.append(target)
        self.deletable_seen.append(deletable)
        if self.raise_deletes:
            self.raise_deletes -= 1
            raise RuntimeError("injected delete crash")
        self._write("delete", attempt)
        if self.lock_probe is not None:
            self.locks_during_delete.append(self.lock_probe())
        if self.late in deletable and not self.flag_only:
            return {
                "touched": True,
                "derived_entities_deleted_uuids": [self.late],
                "derived_edges_deleted_uuids": [],
                "derived_entities_flagged_uuids": [],
                "derived_edges_flagged_uuids": [],
            }
        return {
            "touched": True,
            "derived_entities_deleted_uuids": [],
            "derived_edges_deleted_uuids": [],
            "derived_entities_flagged_uuids": [self.late],
            "derived_edges_flagged_uuids": [],
        }


class _LateRig(_TimingRig):
    graph: _LateEntityGraph

    def __init__(self, tmp_path) -> None:
        super().__init__(
            tmp_path, graph=lambda fences: _LateEntityGraph(fences, late=LATE)
        )

    def row(self):
        """The erase's own row; the tests add another operation's beside it."""
        [(op_id,)] = self.sql(
            "SELECT op_id FROM graph_operations WHERE operation_kind = 'EXPLICIT_ERASURE'"
        )
        return self.coord.journal.get(op_id)


def _other_op_locks(rig: _LateRig, *, op_id: str, state: str) -> None:
    """Insert another operation's journal row and its lock on LATE."""
    rig.sql(
        "INSERT INTO graph_operations "
        "(op_id, operation_kind, request_json, state, created_at, updated_at) "
        "VALUES (?, 'MERGE', '{}', ?, 't0', 't0')",
        op_id, state,
    )
    rig.sql(
        "INSERT INTO graph_operation_locks "
        "(entity_uuid, op_id, operation_kind, created_at) VALUES (?, ?, 'MERGE', 't0')",
        LATE, op_id,
    )


def _lock_rows(rig: _LateRig) -> list[tuple]:
    return rig.sql(
        "SELECT entity_uuid, op_id, operation_kind FROM graph_operation_locks "
        "ORDER BY entity_uuid"
    )


def _replay_details(
    rig: _LateRig,
) -> tuple[str, dict[str, object], dict[str, object]]:
    claim_for_retry(rig.coord.journal)
    row = rig.row()
    report: dict[str, object] = {}
    outcome, diag = rig.coord.replay_prepared_row(
        row, owner_token=row["owner_token"], report=report
    )
    return outcome, report, diag


def test_a_late_entity_with_a_free_lock_is_deleted_and_denylisted(tmp_path):
    rig = _LateRig(tmp_path)
    rig.graph.lock_probe = lambda: rig.sql(
        "SELECT entity_uuid, op_id, operation_kind FROM graph_operation_locks "
        "WHERE entity_uuid = ?",
        LATE,
    )
    out = rig.erase("memory")

    assert out["reason"] == ERASED
    assert "incomplete_reasons" not in out
    assert out["graph_deleted"] == 1
    assert out["derived"]["entities_deleted"] == 1
    assert out["derived"]["entities_flagged"] == 0
    assert rig.row()["state"] == "COMMITTED"
    assert rig.denylisted(LATE) is True
    assert rig.subjects("NODE_UUID") == {"root"}
    assert rig.graph.delete_targets == ["root"]
    assert rig.graph.deletable_seen == [[LATE]]
    assert rig.graph.locks_during_delete == [
        [(LATE, out["op_id"], "EXPLICIT_ERASURE")]
    ]


def test_a_late_entity_claimed_before_a_delete_crash_is_deleted_on_replay(tmp_path):
    rig = _LateRig(tmp_path)
    rig.graph.raise_deletes = 1
    with pytest.raises(RuntimeError, match="injected delete crash"):
        rig.erase("memory")

    assert rig.row()["state"] == "PREPARED"
    assert rig.graph.delete_targets == ["root"]
    assert rig.graph.deletable_seen == [[LATE]]
    assert rig.denylisted(LATE) is False

    assert _replay(rig) == REPLAYED
    assert rig.row()["state"] == "COMMITTED"
    assert rig.subjects("DERIVED_UUID") == {LATE}
    assert rig.denylisted(LATE) is True
    assert rig.subjects("NODE_UUID") == {"root"}
    assert rig.graph.deletable_seen == [[LATE], [LATE]]
    assert rig.graph.delete_targets == ["root", "root"]


def test_a_late_entity_locked_by_a_prepared_merge_refuses_until_that_op_fails(tmp_path):
    rig = _LateRig(tmp_path)
    _other_op_locks(rig, op_id=OTHER_OP, state="PREPARED")

    with pytest.raises(LateEntityLockedError):
        rig.erase("memory")

    our_op = rig.row()["op_id"]
    assert our_op != OTHER_OP
    assert rig.row()["state"] == "PREPARED"
    assert rig.row()["last_error"] == "LateEntityLockedError"
    assert rig.graph.delete_targets == []
    assert rig.graph.deletable_seen == []
    assert rig.graph.events == []
    assert rig.subjects("FLAGGED_UUID") == set()
    assert rig.subjects("HELD_ENTITY") == set()
    assert [r for r in _lock_rows(rig) if r[0] == LATE] == [(LATE, OTHER_OP, "MERGE")]

    rig.sql(
        "DELETE FROM graph_operation_locks WHERE entity_uuid = ? AND op_id = ?",
        LATE, OTHER_OP,
    )
    rig.sql("UPDATE graph_operations SET state = 'FAILED' WHERE op_id = ?", OTHER_OP)

    assert _replay(rig) == REPLAYED
    assert rig.row()["state"] == "COMMITTED"
    assert rig.subjects("DERIVED_UUID") == {LATE}
    assert rig.denylisted(LATE) is True
    assert rig.subjects("NODE_UUID") == {"root"}
    assert rig.graph.delete_targets == ["root"]
    assert rig.graph.deletable_seen == [[LATE]]


def test_a_late_entity_locked_by_a_needs_review_op_is_held_incomplete(tmp_path):
    rig = _LateRig(tmp_path)
    _other_op_locks(rig, op_id=OTHER_OP, state="NEEDS_REVIEW")
    out = rig.erase("memory")

    assert out["reason"] == ERASED_INCOMPLETE
    assert out["incomplete_reasons"] == ["entity_held_by_other_operation"]
    assert out["graph_deleted"] == 1
    assert out["derived"]["entities_deleted"] == 0
    assert out["derived"]["entities_flagged"] == 1
    assert rig.graph.delete_targets == ["root"]
    assert rig.graph.deletable_seen == [[]]
    assert rig.denylisted(LATE) is False
    assert rig.subjects("HELD_ENTITY") == {LATE}
    assert rig.subjects("FLAGGED_UUID") == {LATE}
    assert rig.subjects("NODE_UUID") == {"root"}
    assert _lock_rows(rig) == [(LATE, OTHER_OP, "MERGE")]
    assert rig.refuses(LATE, rig.sealed_epoch()) is False


def test_a_held_late_entity_survives_a_delete_crash_on_replay(tmp_path):
    rig = _LateRig(tmp_path)
    _other_op_locks(rig, op_id=OTHER_OP, state="NEEDS_REVIEW")
    rig.graph.raise_deletes = 1
    with pytest.raises(RuntimeError, match="injected delete crash"):
        rig.erase("memory")

    assert rig.row()["state"] == "PREPARED"
    assert rig.subjects("HELD_ENTITY") == {LATE}
    assert rig.graph.delete_targets == ["root"]
    assert rig.graph.deletable_seen == [[]]
    rig.graph.preview_late = False

    outcome, report, diag = _replay_details(rig)
    assert outcome == REPLAYED
    assert report["reason"] == ERASED_INCOMPLETE
    assert report["incomplete_reasons"] == ["entity_held_by_other_operation"]
    assert diag["reason"] == ERASED_INCOMPLETE
    assert diag["incomplete_reasons"] == ["entity_held_by_other_operation"]
    assert rig.row()["state"] == "COMMITTED"
    assert rig.denylisted(LATE) is False
    assert rig.subjects("NODE_UUID") == {"root"}
    assert _lock_rows(rig) == [(LATE, OTHER_OP, "MERGE")]
    assert rig.refuses(LATE, rig.sealed_epoch()) is False


def test_a_held_late_entity_survives_a_graph_step_record_crash_on_replay(
    tmp_path, monkeypatch
):
    rig = _LateRig(tmp_path)
    _other_op_locks(rig, op_id=OTHER_OP, state="NEEDS_REVIEW")
    real = GraphOperationsJournal.record_graph_step_finished
    failures: list[str] = []

    def fail_once(self, op_id, **kwargs):
        if not failures:
            failures.append(op_id)
            raise RuntimeError("injected graph-step crash")
        return real(self, op_id, **kwargs)

    monkeypatch.setattr(GraphOperationsJournal, "record_graph_step_finished", fail_once)
    with pytest.raises(RuntimeError, match="injected graph-step crash"):
        rig.erase("memory")

    assert failures == [rig.row()["op_id"]]
    assert rig.row()["state"] == "PREPARED"
    assert rig.graph.delete_targets == ["root"]
    assert rig.graph.deletable_seen == [[]]
    assert rig.subjects("HELD_ENTITY") == {LATE}
    rig.graph.preview_late = False

    outcome, report, diag = _replay_details(rig)
    assert outcome == REPLAYED
    assert report["reason"] == ERASED_INCOMPLETE
    assert report["incomplete_reasons"] == ["entity_held_by_other_operation"]
    assert diag["reason"] == ERASED_INCOMPLETE
    assert diag["incomplete_reasons"] == ["entity_held_by_other_operation"]
    assert rig.row()["state"] == "COMMITTED"
    assert rig.denylisted(LATE) is False
    assert _lock_rows(rig) == [(LATE, OTHER_OP, "MERGE")]
    assert rig.refuses(LATE, rig.sealed_epoch()) is False


def test_a_late_entity_the_cascade_only_flags_is_released_after_the_erase(tmp_path):
    rig = _LateRig(tmp_path)
    rig.graph.flag_only = True
    out = rig.erase("memory")

    assert out["reason"] == ERASED
    assert "incomplete_reasons" not in out
    assert out["derived"]["entities_deleted"] == 0
    assert out["derived"]["entities_flagged"] == 1
    assert rig.graph.delete_targets == ["root"]
    assert rig.graph.deletable_seen == [[LATE]]
    assert rig.denylisted(LATE) is False
    assert rig.subjects("FLAGGED_UUID") == {LATE}
    assert rig.subjects("DERIVED_UUID") == set()
    assert rig.refuses(LATE, rig.sealed_epoch()) is False


# ---------------------------------------------------------------------------------------------
# Hardening around earlier releases, lock lifetime, stored reasons and open sidecar transactions
# ---------------------------------------------------------------------------------------------
from menhir.services import erasure_coordinator


class _SidecarProbeGraph(_LateEntityGraph):
    """Probes the sidecar around the second preview and the delete with no wait allowed."""

    def __init__(self, fences, *, late: str, probe: Callable[[str], None]) -> None:
        super().__init__(fences, late=late)
        self.probe = probe

    def erasure_derived_preview(self, targets, *, twin_found=False):
        preview = super().erasure_derived_preview(targets, twin_found=twin_found)
        if self.preview_calls >= 2:
            self.probe("preview")
        return preview

    def delete_memory_detailed(self, target, **kwargs):
        self.probe("delete")
        return super().delete_memory_detailed(target, **kwargs)


class _SidecarProbeRig(_LateRig):
    def __init__(self, tmp_path, probe: Callable[[str], None]) -> None:
        super().__init__(tmp_path)
        self.graph = _SidecarProbeGraph(self.fences, late=LATE, probe=probe)
        self.coord.graph_adapter = self.graph


def test_release_from_an_earlier_erase_does_not_reopen_a_later_deleted_entity(tmp_path):
    entity = "entity-deleted-after-an-earlier-release"
    rig = _TimingRig(
        tmp_path, graph=lambda fences: _DeletedDerivedGraph(fences, entity=entity)
    )
    rig.coord.subjects.ensure_ready()
    rig.sql(
        "INSERT INTO erased_subject_release (subject_value, epoch) VALUES (?, 1)",
        entity,
    )
    assert rig.erase("memory")["reason"] == ERASED
    for read_epoch in (1, 2, 10**9):
        assert rig.refuses(entity, read_epoch) is True
    store = McpTelemetryStore(db_path=rig.db)
    assert store.record_memory_revision_unless_erased(
        node_uuid=entity,
        field="content",
        old_value="a",
        new_value="b",
        changed_by="ingest",
        read_epoch=10**9,
    ) is False
    store.record_memory_revision(
        node_uuid=entity,
        field="content",
        old_value="a",
        new_value="b",
        changed_by="ingest",
    )
    assert rig.sql(
        "SELECT COUNT(*) FROM memory_revisions WHERE node_uuid = ? "
        "AND (old_value IS NOT NULL OR new_value IS NOT NULL)",
        entity,
    ) == [(0,)]


def test_late_entity_lock_is_released_at_commit(tmp_path):
    rig = _LateRig(tmp_path)
    out = rig.erase("memory")
    assert out["reason"] == ERASED
    assert rig.row()["state"] == "COMMITTED"
    assert _lock_rows(rig) == []


def test_held_reason_comes_from_the_stored_graph_step_record(tmp_path, monkeypatch):
    rig = _LateRig(tmp_path)
    _other_op_locks(rig, op_id=OTHER_OP, state="NEEDS_REVIEW")
    real_purge = erasure_coordinator.purge_content
    failures: list[str] = []

    def fail_once(conn, subjects, **kwargs):
        if not failures:
            failures.append("purge")
            raise RuntimeError("injected purge crash")
        return real_purge(conn, subjects, **kwargs)

    monkeypatch.setattr(erasure_coordinator, "purge_content", fail_once)
    with pytest.raises(RuntimeError, match="injected purge crash"):
        rig.erase("memory")

    assert failures == ["purge"]
    assert rig.row()["state"] == "PREPARED"
    assert rig.row()["erasure_graph_step"] is not None
    rig.graph.preview_late = False
    rig.sql("DELETE FROM erasure_subjects WHERE subject_type = 'HELD_ENTITY'")
    assert rig.sql(
        "SELECT COUNT(*) FROM erasure_subjects WHERE subject_type = 'HELD_ENTITY'"
    ) == [(0,)]

    outcome, report, diag = _replay_details(rig)
    assert outcome == REPLAYED
    assert report["reason"] == ERASED_INCOMPLETE
    assert report["incomplete_reasons"] == ["entity_held_by_other_operation"]
    assert diag["reason"] == ERASED_INCOMPLETE
    assert diag["incomplete_reasons"] == ["entity_held_by_other_operation"]
    assert rig.row()["state"] == "COMMITTED"


def test_no_sidecar_transaction_is_open_during_graph_calls(tmp_path):
    db_path = tmp_path / "t.db"
    probed: list[str] = []

    def probe(name: str) -> None:
        with closing(sqlite3.connect(db_path, timeout=0)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()
        probed.append(name)

    rig = _SidecarProbeRig(tmp_path, probe)
    out = rig.erase("memory")
    assert out["reason"] == ERASED
    assert rig.row()["state"] == "COMMITTED"
    assert probed == ["preview", "delete"]


def test_survivor_history_is_suppressed_during_the_delete_and_old_text_is_gone(tmp_path):
    rig = _PreviewRig(tmp_path)
    store = McpTelemetryStore(db_path=rig.db)
    for subject in (ENTITY, FACT):
        store.record_memory_revision(
            node_uuid=subject,
            field="content",
            old_value="old text",
            new_value="new text",
            changed_by="ingest",
        )
    assert rig.sql(
        "SELECT COUNT(*) FROM memory_revisions WHERE node_uuid IN (?, ?)",
        ENTITY, FACT,
    ) == [(2,)]
    suppressed_during_delete: list[frozenset[str]] = []
    rig.graph.hooks["during_delete"] = lambda: suppressed_during_delete.append(
        suppressed_node_uuids(rig.db, [ENTITY, FACT])
    )
    assert rig.erase("memory")["reason"] == ERASED
    assert suppressed_during_delete == [frozenset({ENTITY, FACT})]
    for subject in (ENTITY, FACT):
        assert rig.sql(
            "SELECT COUNT(*) FROM memory_revisions WHERE node_uuid = ? "
            "AND (old_value IS NOT NULL OR new_value IS NOT NULL)",
            subject,
        ) == [(0,)]


def test_late_entity_marked_by_the_seal_is_never_a_node_uuid_on_replay(tmp_path):
    rig = _LateRig(tmp_path)
    rig.graph.raise_deletes = 1
    with pytest.raises(RuntimeError, match="injected delete crash"):
        rig.erase("memory")

    assert rig.row()["state"] == "PREPARED"
    assert [row for row in _lock_rows(rig) if row[0] == LATE] == [
        (LATE, rig.row()["op_id"], "EXPLICIT_ERASURE")
    ]
    rig.fences.markers = {LATE}
    assert _replay(rig) == REPLAYED
    assert rig.row()["state"] == "COMMITTED"
    assert LATE not in rig.subjects("NODE_UUID")
    assert LATE not in rig.graph.delete_targets
    assert rig.subjects("DERIVED_UUID") == {LATE}
    assert rig.denylisted(LATE) is True
