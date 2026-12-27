"""Finishing a damaged EXPLICIT_ERASURE through ``complete_erasure`` by target name.

Reuses the temp SQLite sidecars and fake graph of the existing erasure tests. Never touches the
real telemetry database or a live graph.
"""

from __future__ import annotations

import json

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.services import saga_operator as ops
from menhir.services.erasure_request import DAMAGED_REQUEST, EraseName
from tests.test_erasure_named_finish import _prepare_damaged, _rig

pytestmark = [pytest.mark.unit]

def _handlers(coord):
    return {"EXPLICIT_ERASURE": coord}


_HANDLERS = _handlers

def _quarantined(coord, kind: str, op_id: str):
    subjects = _prepare_damaged(coord, kind, token="m-1", ns="ns-1", op_id=op_id)
    coord.journal.mark_needs_review(
        op_id, owner_token=oo.process_owner_token(), observed_error=DAMAGED_REQUEST
    )
    assert coord.journal.get(op_id)["state"] == "NEEDS_REVIEW"
    return subjects


def _subjects(coord, op_id: str) -> list[dict]:
    return [dict(r) for r in coord.subjects.fetch_subjects(op_id)]


@pytest.mark.parametrize("kind", ["memory", "namespace"])
def test_damaged_no_name_dry_run_warns_and_apply_refuses(tmp_path, kind):
    coord, adapter, _fence = _rig(tmp_path, members=["m-1"])
    op_id = f"{kind}-no-name"
    _quarantined(coord, kind, op_id)
    before = coord.journal.get(op_id)
    needed = "--namespace NAME" if kind == "namespace" else "--memory UUID"

    dry = ops.complete_erasure(coord.journal, _HANDLERS(coord), op_id, by="alice")
    assert dry["ok"] and dry["applied"] is False
    assert needed in dry["warning"]

    applied = ops.complete_erasure(
        coord.journal, _HANDLERS(coord), op_id, by="alice", apply=True
    )
    assert applied["refused"] and needed in applied["reason"]
    assert coord.journal.get(op_id) == before
    assert adapter.deleted_nodes == [] and adapter.deleted_namespaces == []


@pytest.mark.parametrize(
    ("kind", "wrong"),
    [
        ("memory", EraseName(memory="wrong-memory")),
        ("namespace", EraseName(namespace="wrong-namespace")),
        ("memory", EraseName(namespace="ns-1")),
        ("namespace", EraseName(memory="m-1")),
    ],
    ids=["wrong-memory", "wrong-namespace", "namespace-on-memory", "memory-on-namespace"],
)
def test_damaged_wrong_name_is_refused_and_changes_nothing(tmp_path, kind, wrong):
    coord, adapter, _fence = _rig(tmp_path, members=["m-1"])
    op_id = f"{kind}-wrong-name"
    _quarantined(coord, kind, op_id)
    before_row = coord.journal.get(op_id)
    before_subjects = _subjects(coord, op_id)
    extra = {"memory": wrong.memory, "namespace": wrong.namespace}

    dry = ops.complete_erasure(coord.journal, _HANDLERS(coord), op_id, by="alice", **extra)
    applied = ops.complete_erasure(
        coord.journal, _HANDLERS(coord), op_id, by="alice", apply=True, **extra
    )

    assert dry["refused"] and applied["refused"]
    assert "does not match" in dry["reason"]
    assert coord.journal.get(op_id) == before_row
    assert _subjects(coord, op_id) == before_subjects
    assert adapter.deleted_nodes == [] and adapter.deleted_namespaces == []


@pytest.mark.parametrize("kind", ["memory", "namespace"])
def test_damaged_right_name_apply_commits(tmp_path, kind):
    coord, adapter, _fence = _rig(tmp_path, members=["m-1"])
    op_id = f"{kind}-right-name"
    _quarantined(coord, kind, op_id)
    name = {"memory": "m-1"} if kind == "memory" else {"namespace": "ns-1"}

    res = ops.complete_erasure(
        coord.journal,
        _HANDLERS(coord),
        op_id,
        by="alice",
        apply=True,
        include_newer=True,
        **name,
    )

    assert coord.journal.get(op_id)["state"] == "COMMITTED"
    if kind == "memory":
        # Closed, and the damaged request is still reported as a gap.
        assert res["row_closed"] and res["incomplete_reasons"] == ["stored_request_damaged"]
        assert adapter.deleted_nodes == ["m-1"]
    else:
        assert res["ok"] and res["complete"]
        assert adapter.deleted_namespaces == ["ns-1"]


def test_damaged_namespace_right_name_still_needs_include_newer(tmp_path):
    coord, adapter, _fence = _rig(tmp_path, members=["m-1"])
    op_id = "namespace-needs-include-newer"
    _quarantined(coord, "namespace", op_id)

    res = ops.complete_erasure(
        coord.journal, _HANDLERS(coord), op_id, by="alice", apply=True, namespace="ns-1"
    )

    assert res["refused"] and "--include-newer" in res["reason"]
    assert coord.journal.get(op_id)["state"] == "NEEDS_REVIEW"
    assert adapter.deleted_namespaces == []


def test_damaged_memory_unscoped_name_warns_in_dry_run(tmp_path):
    coord, adapter, fence = _rig(tmp_path)
    fence.sealed_namespace_keys.return_value = set()
    adapter.erase_target_namespace_keys = lambda _uuid: []
    op_id = "memory-unscoped"
    _quarantined(coord, "memory", op_id)

    res = ops.complete_erasure(
        coord.journal, _HANDLERS(coord), op_id, by="alice", memory="m-1"
    )

    assert res["ok"] and res["applied"] is False
    assert "not limited to one namespace" in res["warning"]


def test_failed_named_finish_leaves_needs_review_and_repeat_succeeds(tmp_path):
    coord, adapter, _fence = _rig(tmp_path)
    op_id = "memory-fails-once"
    _quarantined(coord, "memory", op_id)
    real_delete = adapter.delete_memory
    calls = {"n": 0}

    def delete_once(uuid):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("graph delete failed")
        return real_delete(uuid)

    adapter.delete_memory = delete_once

    first = ops.complete_erasure(
        coord.journal, _HANDLERS(coord), op_id, by="alice", apply=True, memory="m-1"
    )
    assert first["refused"] and first["quarantined"] is True
    assert coord.journal.get(op_id)["state"] == "NEEDS_REVIEW"

    second = ops.complete_erasure(
        coord.journal, _HANDLERS(coord), op_id, by="alice", apply=True, memory="m-1"
    )
    assert second["row_closed"] and second["incomplete_reasons"] == ["stored_request_damaged"]
    assert coord.journal.get(op_id)["state"] == "COMMITTED"
    assert adapter.deleted_nodes == ["m-1"]


def test_undamaged_row_with_wrong_name_is_refused(tmp_path):
    coord, adapter, _fence = _rig(tmp_path)
    op_id = "undamaged-memory"
    coord.journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": ["m-1"]}),
        target_uuid="m-1",
        op_id=op_id,
    )
    coord.subjects.record_subjects(op_id, [("NODE_UUID", "m-1")])
    coord.journal.mark_needs_review(
        op_id, owner_token=oo.process_owner_token(), observed_error="residual content"
    )
    before = coord.journal.get(op_id)

    dry = ops.complete_erasure(
        coord.journal, _HANDLERS(coord), op_id, by="alice", memory="wrong"
    )
    applied = ops.complete_erasure(
        coord.journal, _HANDLERS(coord), op_id, by="alice", apply=True, memory="wrong"
    )

    assert dry["refused"] and applied["refused"]
    assert coord.journal.get(op_id) == before
    assert adapter.deleted_nodes == []


@pytest.mark.parametrize(
    "extra", [{"memory": ""}, {"namespace": "  "}], ids=["blank-memory", "blank-namespace"]
)
@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
def test_blank_name_option_is_refused_and_changes_nothing(tmp_path, extra, apply):
    coord, adapter, _fence = _rig(tmp_path, members=["m-1"])
    kind = "memory" if "memory" in extra else "namespace"
    op_id = f"{kind}-blank-name"
    _quarantined(coord, kind, op_id)
    before_row = coord.journal.get(op_id)
    before_subjects = _subjects(coord, op_id)

    res = ops.complete_erasure(
        coord.journal, _HANDLERS(coord), op_id, by="alice", apply=apply, **extra
    )

    assert res["refused"]
    assert "--memory and --namespace must not be blank" in res["reason"]
    assert coord.journal.get(op_id) == before_row
    assert _subjects(coord, op_id) == before_subjects
    assert adapter.deleted_nodes == [] and adapter.deleted_namespaces == []


@pytest.mark.parametrize(
    "target_key",
    ["erasure:namespace:", "erasure:namespace: ns-1 "],
    ids=["blank-group", "spaced-group"],
)
def test_missing_namespace_subject_with_unusable_target_key_refuses_name(tmp_path, target_key):
    coord, adapter, _fence = _rig(tmp_path, members=["m-1"])
    op_id = "namespace-unusable-key"
    coord.journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json="{not json",
        target_key=target_key,
        op_id=op_id,
    )
    coord.subjects.record_subjects(op_id, [("NODE_UUID", "m-1")])
    coord.journal.mark_needs_review(
        op_id, owner_token=oo.process_owner_token(), observed_error=DAMAGED_REQUEST
    )
    before_row = coord.journal.get(op_id)
    before_subjects = _subjects(coord, op_id)

    dry = ops.complete_erasure(
        coord.journal, _HANDLERS(coord), op_id, by="alice", namespace="ns-1"
    )
    applied = ops.complete_erasure(
        coord.journal, _HANDLERS(coord), op_id, by="alice", apply=True, namespace="ns-1"
    )

    assert dry["refused"] and applied["refused"]
    assert coord.journal.get(op_id) == before_row
    assert _subjects(coord, op_id) == before_subjects
    assert adapter.deleted_nodes == [] and adapter.deleted_namespaces == []
