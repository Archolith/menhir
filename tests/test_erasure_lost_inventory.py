"""Lost erase subject inventory: no row closes done when its inventory was never recorded."""

from __future__ import annotations

import json
import sqlite3

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_subjects import INVENTORY_RESTORED
from menhir.infrastructure.graph_operations_namespace_block import NamespaceEraseUnfinishedError
from menhir.services import saga_operator as ops
from menhir.services.erasure_lost_inventory import erasable_subjects, is_erasable
from menhir.services.erasure_request import EraseName
from menhir.services.saga_reconcile_outcomes import DRIFTED, REPLAYED, SKIPPED
from tests.test_erasure_attempt_replay import _ReplayRig
from tests.test_erasure_attempt_wiring import _fail
from tests.test_erasure_named_finish import _rig
from tests.test_erasure_retry_job import _Rig as _JobRig

pytestmark = [pytest.mark.unit]
BAD = "{bad"


def _rows(coord, op_id):
    return [(r["subject_type"], r["subject_value"]) for r in coord.subjects.fetch_subjects(op_id)]


def _quarantine(rig, op_id):
    rig.coord.journal.mark_needs_review(
        op_id, owner_token=rig.coord.journal.get(op_id)["owner_token"], observed_error="x"
    )


def _drop_subjects(rig, op_id, only=None):
    with sqlite3.connect(rig.coord.journal.db_path) as conn:
        if only is None:
            conn.execute("DELETE FROM erasure_subjects WHERE op_id = ?", (op_id,))
        else:
            conn.execute(
                "DELETE FROM erasure_subjects WHERE op_id = ? AND subject_type = ?",
                (op_id, only),
            )
        conn.commit()


def _set_request(rig, op_id, text):
    with sqlite3.connect(rig.coord.journal.db_path) as conn:
        conn.execute("UPDATE graph_operations SET request_json = ? WHERE op_id = ?", (text, op_id))
        conn.commit()


READABLE = json.dumps({"targets": ["root"], "namespace": None, "scoped_namespace": None,
                       "mode": "erase"})
NAMESPACE_READABLE = json.dumps({"targets": [], "namespace": "team", "scoped_namespace": None,
                                "member_count": 1, "mode": "erase"})


@pytest.mark.parametrize("stored_request", [BAD, READABLE], ids=["bad", "readable"])
@pytest.mark.parametrize("members_only", [False, True], ids=["none", "graph-member-only"])
def test_b2_missing_memory_inventory_quarantines_on_replay_and_retry(
    tmp_path, stored_request, members_only
):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("memory")
    _drop_subjects(rig, op_id)
    if members_only:
        rig.coord.subjects.record_subjects(op_id, [("GRAPH_MEMBER", "uuid|" + "a" * 64)])
    _set_request(rig, op_id, stored_request)
    rig.graph.events.clear()

    outcome, diag = rig.coord.replay_prepared_row(
        rig.row(), owner_token=rig.row()["owner_token"]
    )

    assert outcome == DRIFTED and diag["observed_error"] == "subject inventory is missing"
    assert rig.row()["state"] == "NEEDS_REVIEW"
    assert rig.graph.events == [] and rig.fences.entry()[0] == [op_id]
    assert rig.coord.release_orphaned_erasing_ops() == []
    assert rig.fences.entry()[0] == [op_id]

    job = _JobRig(tmp_path / "job")
    job_op = job.crash("memory")
    with sqlite3.connect(job.coord.journal.db_path) as conn:
        conn.execute("DELETE FROM erasure_subjects WHERE op_id = ?", (job_op,))
        conn.execute(
            "UPDATE graph_operations SET request_json = ? WHERE op_id = ?",
            (stored_request, job_op),
        )
        conn.commit()
    job.due()
    out = job.job()
    assert out["needs_review"] == [job_op]
    assert job.stored(job_op)["state"] == "NEEDS_REVIEW"
    assert job.graph.events == [] and job.fences.entry()[0] == [job_op]


def test_all_purged_subjects_still_skip_and_commit(tmp_path):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("memory")
    rig.coord.subjects.mark_purged(op_id)
    outcome = rig.outcome()
    assert outcome == SKIPPED and rig.row()["state"] == "COMMITTED"


@pytest.mark.parametrize("extra", [
    {"memory": "wrong"}, {"namespace": "ns-1"}, {"memory": ""}, {"memory": "m-1", "namespace": "ns-1"},
], ids=["wrong-uuid", "namespace-option", "blank", "both"])
def test_b2_finish_refuses_wrong_name_and_writes_nothing(tmp_path, extra):
    coord, adapter, _fence = _rig(tmp_path)
    op_id = "b2-refuse"
    coord.journal.prepare(operation_kind="EXPLICIT_ERASURE", request_json=json.dumps({"targets": []}),
                          target_uuid="m-1", op_id=op_id)
    coord.journal.mark_needs_review(op_id, owner_token=oo.process_owner_token(), observed_error="x")
    before_row = coord.journal.get(op_id)
    before = _rows(coord, op_id)
    res = ops.complete_erasure(coord.journal, {"EXPLICIT_ERASURE": coord}, op_id, by="a",
                               apply=True, **extra)
    assert res["refused"]
    assert coord.journal.get(op_id) == before_row and _rows(coord, op_id) == before
    assert adapter.deleted_nodes == []


def test_b2_finish_with_right_uuid_restores_deletes_exactly_it(tmp_path):
    coord, adapter, _fence = _rig(tmp_path)
    op_id = "b2-finish"
    coord.journal.prepare(operation_kind="EXPLICIT_ERASURE", request_json=BAD,
                          target_uuid="m-1", op_id=op_id)
    coord.journal.mark_needs_review(op_id, owner_token=oo.process_owner_token(), observed_error="x")
    before = _rows(coord, op_id)
    dry = ops.complete_erasure(coord.journal, {"EXPLICIT_ERASURE": coord}, op_id, by="a")
    assert "--memory UUID" in dry["warning"] and _rows(coord, op_id) == before

    res = ops.complete_erasure(coord.journal, {"EXPLICIT_ERASURE": coord}, op_id, by="a",
                               apply=True, memory="m-1")
    assert res["row_closed"] and res["incomplete_reasons"] == ["stored_request_damaged"]
    assert adapter.deleted_nodes == ["m-1"]
    assert ("NODE_UUID", "m-1") in _rows(coord, op_id)
    assert ("INVENTORY_RESTORED", "memory") in _rows(coord, op_id)
    # A second operator cannot claim or write again.
    count = len(_rows(coord, op_id))
    second = ops.complete_erasure(coord.journal, {"EXPLICIT_ERASURE": coord}, op_id, by="b",
                                  apply=True, memory="m-1")
    assert second["refused"] and len(_rows(coord, op_id)) == count


@pytest.mark.parametrize("readable", [False, True], ids=["bad-request", "readable-request"])
def test_b3_namespace_missing_inventory_requires_name_and_include_newer(tmp_path, readable):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("namespace")
    _drop_subjects(rig, op_id, "NAMESPACE")
    if readable:
        _set_request(rig, op_id, json.dumps(
            {"targets": [], "namespace": "team", "scoped_namespace": None, "mode": "erase"}
        ))
    else:
        _set_request(rig, op_id, BAD)
    _quarantine(rig, op_id)
    handlers = {"EXPLICIT_ERASURE": rig.coord}
    before = rig.sql("SELECT * FROM erasure_subjects ORDER BY id")
    row_before = rig.row()
    assert rig.coord.journal.get(op_id)["state"] == "NEEDS_REVIEW"

    def prepare_unrelated(unrelated_op: str = "unrelated-op") -> str:
        """PREPARE an unrelated memory erase that names the namespace it covers."""
        return rig.coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json=json.dumps({"targets": ["unrelated"], "namespace_keys": ["unrelated"]}),
            target_uuid="unrelated",
            op_id=unrelated_op,
        )
    if not readable:
        # A damaged request with no recorded namespace covers every namespace key; the refused
        # PREPARE writes nothing, so the same op_id is reused below.
        with pytest.raises(NamespaceEraseUnfinishedError):
            prepare_unrelated()
        assert rig.coord.journal.get("unrelated-op") is None

    dry = ops.complete_erasure(rig.coord.journal, handlers, op_id, by="a")
    assert "--namespace NAME" in dry["warning"]
    assert rig.sql("SELECT * FROM erasure_subjects ORDER BY id") == before
    assert ops.complete_erasure(rig.coord.journal, handlers, op_id, by="a", apply=True)["refused"]
    assert rig.coord.journal.get(op_id) == row_before
    for extra in ({"namespace": "wrong"}, {"memory": "n-1"}):
        assert ops.complete_erasure(rig.coord.journal, handlers, op_id, by="a", apply=True,
                                    **extra)["refused"]
    refused = ops.complete_erasure(rig.coord.journal, handlers, op_id, by="a", apply=True,
                                   namespace="team")
    assert refused["refused"] and "--include-newer" in refused["reason"]
    assert rig.coord.journal.get(op_id) == row_before and rig.sql(
        "SELECT * FROM erasure_subjects ORDER BY id") == before
    rig.graph.events.clear()

    res = ops.complete_erasure(rig.coord.journal, handlers, op_id, by="a", apply=True,
                               include_newer=True, namespace="team")
    assert res["row_closed"] and res["incomplete_reasons"] == ["stored_request_damaged"]
    assert rig.graph.events == ["delete", "turns"]
    assert ("NAMESPACE", "team") in _rows(rig.coord, op_id)
    # An unrelated memory erase can still PREPARE after the row finished.
    assert prepare_unrelated() == "unrelated-op"
    assert rig.coord.journal.get("unrelated-op")["state"] == "PREPARED"


@pytest.mark.parametrize(
    "stored_request",
    [json.dumps({"targets": ["m-1"]}), BAD],
    ids=["readable-request", "bad-request"],
)
def test_crash_after_restore_still_reports_marker(tmp_path, stored_request):
    coord, adapter, _fence = _rig(tmp_path)
    op_id = "crash-restore"
    coord.journal.prepare(operation_kind="EXPLICIT_ERASURE", request_json=stored_request,
                          target_uuid="m-1", op_id=op_id)
    real_delete = adapter.delete_memory

    def boom(_uuid):
        raise RuntimeError("injected")

    adapter.delete_memory = boom
    with pytest.raises(RuntimeError):
        coord.replay_prepared_row(coord.journal.get(op_id),
                                  owner_token=oo.process_owner_token(),
                                  named=EraseName(memory="m-1"))
    assert ("INVENTORY_RESTORED", "memory") in _rows(coord, op_id)
    adapter.delete_memory = real_delete
    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token(), named=None
    )
    if stored_request == BAD:
        assert outcome == DRIFTED
        assert coord.journal.get(op_id)["state"] == "NEEDS_REVIEW"
        res = ops.complete_erasure(coord.journal, {"EXPLICIT_ERASURE": coord}, op_id,
                                   by="a", apply=True, memory="m-1")
        assert res["row_closed"] is True and res["ok"] is False and res["complete"] is False
        assert "stored_request_damaged" in res["incomplete_reasons"]
    else:
        assert outcome == REPLAYED
        assert "stored_request_damaged" in diag["incomplete_reasons"]


def test_crash_after_purge_still_reports_marker(tmp_path):
    coord, _adapter, _fence = _rig(tmp_path)
    # Crash after purge, before commit: SKIP path still reports the marker.
    op2 = "crash-purge"
    coord.journal.prepare(operation_kind="EXPLICIT_ERASURE", request_json=BAD,
                          target_uuid="m-2", op_id=op2)
    coord.subjects.record_subjects(op2, [("NODE_UUID", "m-2"),
                                         (INVENTORY_RESTORED, "memory")])
    coord.subjects.mark_purged(op2)
    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op2), owner_token=oo.process_owner_token()
    )
    assert outcome == SKIPPED and diag["incomplete_reasons"] == ["stored_request_damaged"]


def test_b2_memory_resend_with_damaged_request_is_refused_and_writes_nothing(tmp_path):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("memory")
    _drop_subjects(rig, op_id)
    _set_request(rig, op_id, BAD)
    rig.graph.events.clear()
    out = rig.coord.erase_memory("root")
    assert out["reason"] == "prepare_failed"
    assert rig.graph.events == []
    assert rig.row()["state"] != "COMMITTED"


@pytest.mark.parametrize("stored", [BAD, NAMESPACE_READABLE], ids=["bad-request", "readable-request"])
def test_b3_namespace_resend_needs_operator_and_writes_nothing(tmp_path, stored):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("namespace")
    _drop_subjects(rig, op_id)
    _set_request(rig, op_id, stored)
    rig.graph.events.clear()
    out = rig.coord.erase_namespace("team")
    assert out["reason"] == "erase_needs_operator"
    assert rig.graph.events == []
    assert rig.row()["state"] != "COMMITTED"
    if stored == NAMESPACE_READABLE:
        assert rig.row()["state"] == "NEEDS_REVIEW"


@pytest.mark.parametrize("stored", [BAD, NAMESPACE_READABLE], ids=["bad-request", "readable-request"])
def test_b3_namespace_missing_inventory_automatic_replay_needs_review(tmp_path, stored):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("namespace")
    _drop_subjects(rig, op_id, "NAMESPACE")
    _set_request(rig, op_id, stored)
    rig.graph.events.clear()
    assert rig.outcome() == DRIFTED
    assert rig.row()["state"] == "NEEDS_REVIEW"
    assert rig.row()["state"] != "COMMITTED"
    assert rig.graph.events == []


def test_b3_namespace_operator_replay_failure_and_include_newer(tmp_path):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("namespace")
    _drop_subjects(rig, op_id, "NAMESPACE")
    _set_request(rig, op_id, NAMESPACE_READABLE)
    _quarantine(rig, op_id)
    handlers = {"EXPLICIT_ERASURE": rig.coord}
    rig.graph.hooks["before_delete"] = _fail
    failed = ops.complete_erasure(rig.coord.journal, handlers, op_id, by="a",
                                  apply=True, include_newer=True, namespace="team")
    assert failed["refused"]
    assert rig.row()["state"] == "NEEDS_REVIEW"
    rig.graph.hooks.clear()
    rig.graph.events.clear()
    before_row = rig.row()
    before = rig.sql("SELECT * FROM erasure_subjects ORDER BY id")
    assert ops.complete_erasure(rig.coord.journal, handlers, op_id, by="a", apply=True)["refused"]
    assert ops.complete_erasure(rig.coord.journal, handlers, op_id, by="a", apply=True,
                                namespace="team")["refused"]
    assert rig.row() == before_row
    assert rig.sql("SELECT * FROM erasure_subjects ORDER BY id") == before
    assert rig.graph.events == []
    res = ops.complete_erasure(rig.coord.journal, handlers, op_id, by="a", apply=True,
                               include_newer=True)
    assert res["ok"] is False and res["row_closed"] is True and res["complete"] is False
    assert "stored_request_damaged" in res["incomplete_reasons"]


def test_two_operators_second_apply_after_reopen_is_refused(tmp_path):
    coord, _adapter, _fence = _rig(tmp_path)
    op_id = "two-operators"
    coord.journal.prepare(operation_kind="EXPLICIT_ERASURE", request_json=BAD,
                          target_uuid="m-1", op_id=op_id)
    coord.subjects.record_subjects(op_id, [("NODE_UUID", "m-1")])
    coord.journal.mark_needs_review(op_id, owner_token=oo.process_owner_token(), observed_error="x")
    assert coord.journal.reopen_quarantined_erasure(op_id, owner_token="other", operator="b")
    before = _rows(coord, op_id)
    res = ops.complete_erasure(coord.journal, {"EXPLICIT_ERASURE": coord}, op_id, by="a",
                               apply=True, memory="m-1")
    assert res["refused"]
    assert _rows(coord, op_id) == before


@pytest.mark.parametrize("kind,target", [
    ("memory", {"memory": "root"}),
    ("namespace", {"namespace": "team"}),
], ids=["b2-memory", "b3-namespace"])
def test_dry_run_with_right_name_leaves_inventory_and_row_unchanged(tmp_path, kind, target):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash(kind)
    _drop_subjects(rig, op_id, None if kind == "memory" else "NAMESPACE")
    _set_request(rig, op_id, BAD)
    _quarantine(rig, op_id)
    rig.graph.events.clear()
    before_row = rig.row()
    before = rig.sql("SELECT * FROM erasure_subjects ORDER BY id")
    out = ops.complete_erasure(rig.coord.journal, {"EXPLICIT_ERASURE": rig.coord}, op_id,
                               by="a", **target)
    assert out["applied"] is False
    assert rig.row() == before_row
    assert rig.sql("SELECT * FROM erasure_subjects ORDER BY id") == before
    assert rig.graph.events == []


def test_departed_uuid_subject_is_not_erasable():
    departed = {"subject_type": "DEPARTED_UUID", "subject_value": "d"}
    node = {"subject_type": "NODE_UUID", "subject_value": "m-1"}
    assert is_erasable(departed) is False
    assert erasable_subjects([departed]) == []
    assert erasable_subjects([departed, node]) == [node]
