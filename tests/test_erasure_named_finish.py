"""Finishing a damaged EXPLICIT_ERASURE row by naming its target.

Real SQLite sidecars under temp paths and a fake graph only. Fakes are reused from the
existing erasure tests.
"""

from __future__ import annotations

import json
import sqlite3
from unittest.mock import Mock

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_fence import SealResult
from menhir.infrastructure.graph_operations_graph_step import parse_graph_step_record
from menhir.services.erasure_coordinator import STORED_REQUEST_DAMAGED
from menhir.services.erasure_request import DAMAGED_REQUEST, EraseName
from menhir.services.saga_reconcile_outcomes import (
    DRIFTED,
    REPLAYED,
    WOULD_NEEDS_REVIEW,
    WOULD_REPLAY,
)
from tests.test_erasure_coordinator import FakeAdapter, _coordinator
from tests.test_erasure_graph_step_record import _fence, _record

pytestmark = [pytest.mark.unit]

BAD_REQUEST = "{not json"


def _rig(tmp_path, *, members=(), sealed_keys=()):
    adapter = FakeAdapter(members=list(members))
    fence = _fence(adapter)
    fence.sealed_namespace_keys.return_value = set(sealed_keys)
    fence.seal_memory.return_value = SealResult()
    coord = _coordinator(tmp_path, adapter)
    return coord, adapter, fence


def _prepare_damaged(coord, kind, *, token="m-1", ns="ns-1", op_id="op", locks=()):
    if kind == "memory":
        request = json.dumps({"targets": [token, *locks]})
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json=request,
            target_uuid=token,
            op_id=op_id,
        )
        subjects = [("NODE_UUID", token)]
    else:
        request = json.dumps({"namespace": ns, "member_count": 1, "targets": []})
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json=request,
            target_key=f"erasure:namespace:{ns}",
            op_id=op_id,
        )
        subjects = [("NAMESPACE", ns), ("NODE_UUID", token)]
    with sqlite3.connect(coord.journal.db_path) as conn:
        conn.execute(
            "UPDATE graph_operations SET request_json = ? WHERE op_id = ?",
            (BAD_REQUEST, op_id),
        )
        conn.commit()
    coord.subjects.record_subjects(op_id, subjects)
    return subjects


def _unpurged(coord, op_id):
    return {
        (r["subject_type"], r["subject_value"])
        for r in coord.subjects.fetch_subjects(op_id, unpurged_only=True)
    }


def test_damaged_memory_row_with_right_name_replays_and_commits(tmp_path):
    coord, adapter, _fence_mock = _rig(tmp_path)
    op_id = "damaged-memory"
    _prepare_damaged(coord, "memory", token="m-1", op_id=op_id)
    name = EraseName(memory="m-1")

    assert coord.classify_prepared_row(coord.journal.get(op_id))[0] == WOULD_NEEDS_REVIEW
    assert coord.classify_prepared_row(coord.journal.get(op_id), named=name)[0] == WOULD_REPLAY

    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token(), named=name
    )

    assert outcome == REPLAYED
    assert adapter.deleted_nodes == ["m-1"]
    assert coord.journal.get(op_id)["state"] == "COMMITTED"
    assert coord.journal.get(op_id)["request_json"] == BAD_REQUEST
    assert diag["incomplete_reasons"].count(STORED_REQUEST_DAMAGED) == 1
    assert coord.subjects.count_unpurged(op_id) == 0


def test_damaged_namespace_row_with_right_name_replays_and_commits(tmp_path):
    coord, adapter, _fence_mock = _rig(tmp_path, members=["m-1"])
    op_id = "damaged-namespace"
    _prepare_damaged(coord, "namespace", token="m-1", ns="ns-1", op_id=op_id)
    name = EraseName(namespace="ns-1")

    assert coord.classify_prepared_row(coord.journal.get(op_id))[0] == WOULD_NEEDS_REVIEW
    assert coord.classify_prepared_row(coord.journal.get(op_id), named=name)[0] == WOULD_REPLAY

    outcome, _diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token(), named=name
    )

    assert outcome == REPLAYED
    assert adapter.deleted_namespaces == ["ns-1"]
    assert adapter.deleted_nodes == []
    assert coord.journal.get(op_id)["state"] == "COMMITTED"
    assert coord.journal.get(op_id)["request_json"] == BAD_REQUEST
    assert coord.subjects.count_unpurged(op_id) == 0


@pytest.mark.parametrize(
    ("kind", "named"),
    [
        ("memory", EraseName(memory="wrong-memory")),
        ("namespace", EraseName(namespace="wrong-namespace")),
        ("namespace", EraseName(memory="m-1")),
        ("memory", EraseName(namespace="ns-1")),
        ("memory", None),
        ("namespace", None),
    ],
    ids=[
        "wrong-memory",
        "wrong-namespace",
        "memory-name-on-namespace-row",
        "namespace-name-on-memory-row",
        "memory-no-name",
        "namespace-no-name",
    ],
)
def test_damaged_row_without_matching_name_is_quarantined(tmp_path, kind, named):
    coord, adapter, fence = _rig(tmp_path, members=["m-1"])
    op_id = f"{kind}-op"
    subjects = _prepare_damaged(coord, kind, token="m-1", ns="ns-1", op_id=op_id)
    adapter.delete_memory = Mock(side_effect=AssertionError("graph delete"))
    adapter.delete_namespace = Mock(side_effect=AssertionError("graph delete"))
    adapter.capture_namespace_uuids = Mock(side_effect=AssertionError("graph read"))
    adapter.capture_namespace_members = Mock(side_effect=AssertionError("graph read"))

    classified, diag = coord.classify_prepared_row(coord.journal.get(op_id), named=named)
    assert classified == WOULD_NEEDS_REVIEW
    assert diag["observed_error"] == DAMAGED_REQUEST

    outcome, replay_diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token(), named=named
    )

    assert outcome == DRIFTED
    assert replay_diag["observed_error"] == DAMAGED_REQUEST
    row = coord.journal.get(op_id)
    assert row["state"] == "NEEDS_REVIEW"
    assert row["last_error"] == DAMAGED_REQUEST
    assert adapter.delete_memory.call_count == 0
    assert adapter.delete_namespace.call_count == 0
    assert adapter.capture_namespace_uuids.call_count == 0
    assert adapter.capture_namespace_members.call_count == 0
    fence.seal_memory.assert_not_called()
    fence.seal_namespace.assert_not_called()
    fence.release.assert_not_called()
    fence.release_attempt.assert_not_called()
    assert coord.subjects.count_unpurged(op_id) == len(subjects)
    assert _unpurged(coord, op_id) == set(subjects)


@pytest.mark.parametrize(
    ("sealed_keys", "target_keys", "expected"),
    [
        ({"ns-key"}, {}, "ns-key"),
        ({"ns-a", "ns-b"}, {}, None),
        (set(), {"m-1": ["fallback-ns"]}, "fallback-ns"),
        (set(), {"m-1": ["ns-a", "ns-b"]}, None),
        (set(), {}, None),
    ],
    ids=[
        "one-sealed-key",
        "two-sealed-keys",
        "no-markers-one-target-key",
        "no-markers-two-target-keys",
        "no-markers-no-key",
    ],
)
def test_damaged_memory_derives_caller_namespace_and_fence_uuids(
    tmp_path, sealed_keys, target_keys, expected
):
    coord, adapter, fence = _rig(tmp_path, sealed_keys=sealed_keys)
    adapter.erase_target_namespace_keys = lambda uuid: list(target_keys.get(uuid, []))
    adapter.delete_memory_detailed = Mock(return_value={"touched": True})
    op_id = "damaged-memory-derived"
    _prepare_damaged(
        coord, "memory", token="m-1", op_id=op_id, locks=("fence-1", "fence-2")
    )

    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id),
        owner_token=oo.process_owner_token(),
        named=EraseName(memory="m-1"),
    )

    assert outcome == REPLAYED
    assert coord.journal.get(op_id)["state"] == "COMMITTED"
    assert diag["incomplete_reasons"].count(STORED_REQUEST_DAMAGED) == 1
    kwargs = adapter.delete_memory_detailed.call_args.kwargs
    assert kwargs["deletable_entity_uuids"] == ["fence-1", "fence-2"]
    assert kwargs.get("scope_namespace") == expected
    assert fence.seal_memory.call_args.kwargs["caller_namespace"] == expected


def test_recorded_stored_request_damaged_reason_is_not_duplicated(tmp_path):
    coord, _adapter, _fence_mock = _rig(tmp_path)
    op_id = "damaged-memory-recorded"
    _prepare_damaged(coord, "memory", token="m-1", op_id=op_id)
    _record(coord.journal, op_id, reasons=[STORED_REQUEST_DAMAGED])

    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id),
        owner_token=oo.process_owner_token(),
        named=EraseName(memory="m-1"),
    )

    assert outcome == REPLAYED
    assert diag["incomplete_reasons"].count(STORED_REQUEST_DAMAGED) == 1
    record = parse_graph_step_record(coord.journal.get(op_id)["erasure_graph_step"])
    assert record["incomplete_reasons"].count(STORED_REQUEST_DAMAGED) == 1


@pytest.mark.parametrize("kind", ["memory", "namespace"])
def test_failed_named_finish_is_repeatable(tmp_path, kind):
    coord, adapter, _fence_mock = _rig(tmp_path, members=["m-1"])
    op_id = f"{kind}-retry"
    _prepare_damaged(coord, kind, token="m-1", ns="ns-1", op_id=op_id)
    named = (
        EraseName(memory="m-1") if kind == "memory" else EraseName(namespace="ns-1")
    )
    calls = {"n": 0}

    if kind == "memory":
        real_delete = adapter.delete_memory

        def delete_once_then_fail(uuid):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("graph delete failed")
            return real_delete(uuid)

        adapter.delete_memory = delete_once_then_fail
    else:
        real_delete_ns = adapter.delete_namespace

        def delete_ns_once_then_fail(group_id, *, namespace=None, attempt=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("graph delete failed")
            return real_delete_ns(group_id, namespace=namespace, attempt=attempt)

        adapter.delete_namespace = delete_ns_once_then_fail

    with pytest.raises(RuntimeError):
        coord.replay_prepared_row(
            coord.journal.get(op_id), owner_token=oo.process_owner_token(), named=named
        )
    assert calls["n"] == 1
    assert _unpurged(coord, op_id)

    row = coord.journal.get(op_id)
    owner = oo.process_owner_token()
    if row["state"] == "NEEDS_REVIEW":
        owner = oo.new_claim_token()
        assert coord.journal.reopen_quarantined_erasure(
            op_id, owner_token=owner, operator="alice"
        )
        row = coord.journal.get(op_id)

    outcome, _diag = coord.replay_prepared_row(row, owner_token=owner, named=named)

    assert outcome == REPLAYED
    assert calls["n"] == 2
    assert coord.journal.get(op_id)["state"] == "COMMITTED"
    if kind == "memory":
        assert adapter.deleted_nodes == ["m-1"]
    else:
        assert adapter.deleted_namespaces == ["ns-1"]


@pytest.mark.parametrize("kind", ["memory", "namespace"])
def test_undamaged_row_ignores_a_wrong_name(tmp_path, kind):
    coord, adapter, _fence_mock = _rig(tmp_path, members=["m-1"])
    op_id = f"{kind}-undamaged"
    if kind == "memory":
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json=json.dumps({"targets": ["m-1"], "namespace": None}),
            target_uuid="m-1",
            op_id=op_id,
        )
        coord.subjects.record_subjects(op_id, [("NODE_UUID", "m-1")])
        wrong = EraseName(memory="not-the-target")
    else:
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json=json.dumps(
                {"namespace": "ns-1", "member_count": 1, "targets": []}
            ),
            target_key="erasure:namespace:ns-1",
            op_id=op_id,
        )
        coord.subjects.record_subjects(
            op_id, [("NAMESPACE", "ns-1"), ("NODE_UUID", "m-1")]
        )
        wrong = EraseName(namespace="not-the-target")

    assert (
        coord.classify_prepared_row(coord.journal.get(op_id), named=wrong)[0]
        == WOULD_REPLAY
    )

    outcome, _diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token(), named=wrong
    )

    assert outcome == REPLAYED
    assert coord.journal.get(op_id)["state"] == "COMMITTED"
    if kind == "memory":
        assert adapter.deleted_nodes == ["m-1"]
    else:
        assert adapter.deleted_namespaces == ["ns-1"]
