"""Damaged stored erase requests quarantine, and older intact shapes still replay.

Real SQLite sidecars under temp paths and a fake graph only. Fakes and small helpers are reused
from the existing erasure tests.
"""

from __future__ import annotations

import sqlite3
from unittest.mock import patch

import pytest

from menhir.infrastructure import erasure_fence as ef
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.services.erasure_request import DAMAGED_REQUEST
from menhir.services.saga_reconcile_outcomes import (
    DRIFTED,
    REPLAYED,
    WOULD_NEEDS_REVIEW,
)
from tests.test_erasure_coordinator import FakeAdapter, _coordinator
from tests.test_erasure_graph_step_record import _fence, _record
from tests.test_erasure_orphan_sweep import _FakeStore

pytestmark = [pytest.mark.unit]

_DAMAGE_CASES = [
    ("memory", "bad_json", "{not json"),
    ("namespace", "bad_json", "{not json"),
    ("memory", "not_object", "[1, 2]"),
    ("namespace", "not_object", "[1, 2]"),
    ("memory", "targets_not_list", '{"targets": "m-1"}'),
    ("namespace", "targets_not_list", '{"namespace": "ns-1", "targets": "m-1"}'),
    ("memory", "fence_uuids_not_list", '{"targets": ["m-1"], "fence_uuids": "f-1"}'),
    (
        "namespace",
        "fence_uuids_not_list",
        '{"namespace": "ns-1", "targets": [], "fence_uuids": "f-1"}',
    ),
    ("memory", "namespace_number", '{"targets": ["m-1"], "namespace": 7}'),
    ("namespace", "namespace_number", '{"namespace": 7, "targets": []}'),
    ("memory", "twin_missing_not_bool", '{"targets": ["m-1"], "twin_missing": "yes"}'),
    (
        "namespace",
        "twin_missing_not_bool",
        '{"namespace": "ns-1", "targets": [], "twin_missing": "yes"}',
    ),
    ("memory", "no_targets", '{"namespace": null}'),
    ("memory", "empty_targets", '{"targets": []}'),
    ("memory", "targets_lack_target_uuid", '{"targets": ["other"]}'),
    ("memory", "names_a_namespace", '{"targets": ["m-1"], "namespace": "ns-1"}'),
    ("namespace", "inventory_disagrees", '{"namespace": "other", "targets": []}'),
    ("namespace", "unreadable_mode", '{"namespace": "ns-1", "targets": [], "mode": "bogus"}'),
]

_LEGACY_SHAPES = [
    ("memory", "memory-no-fence", '{"targets": ["m-1"], "namespace": null}'),
    (
        "memory",
        "memory-empty-fence",
        '{"targets": ["m-1"], "fence_uuids": [], "namespace": null, "caller_namespace": null}',
    ),
    (
        "namespace",
        "namespace-no-mode",
        '{"targets": [], "namespace": "g-1", "scoped_namespace": "g-1", "member_count": 1}',
    ),
]


@pytest.fixture(scope="module")
def erasure_rig(tmp_path_factory):
    adapter = FakeAdapter(members=["m-1"])
    fence = _fence(adapter)
    coord = _coordinator(tmp_path_factory.mktemp("erasure-damaged"), adapter)
    return coord, adapter, fence


def _prepare_row(coord, kind: str, raw: str, *, token: str, ns: str, op_id: str, recorded: bool):
    """Insert a PREPARED row with its subject inventory, then set the stored request text."""
    if kind == "memory":
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json='{"targets": []}',
            target_uuid=token,
            op_id=op_id,
        )
        subjects = [("NODE_UUID", token)]
    else:
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json='{"targets": []}',
            target_key=f"erasure:namespace:{ns}",
            op_id=op_id,
        )
        subjects = [("NAMESPACE", ns), ("NODE_UUID", token)]
    stored = (
        raw.replace('"m-1"', f'"{token}"')
        .replace('"ns-1"', f'"{ns}"')
        .replace('"g-1"', f'"{ns}"')
    )
    with sqlite3.connect(coord.journal.db_path) as conn:
        conn.execute(
            "UPDATE graph_operations SET request_json = ? WHERE op_id = ?", (stored, op_id)
        )
        conn.commit()
    coord.subjects.record_subjects(op_id, subjects)
    if recorded:
        _record(coord.journal, op_id)
    return subjects


@pytest.mark.parametrize(
    ("kind", "name", "raw"),
    _DAMAGE_CASES,
    ids=[f"{kind}-{name}" for kind, name, _raw in _DAMAGE_CASES],
)
def test_damaged_request_is_quarantined_without_graph_seal_or_purge(
    erasure_rig, kind, name, raw
):
    coord, adapter, fence = erasure_rig
    for recorded in (False, True):
        fence.reset_mock()
        adapter.deleted_nodes.clear()
        adapter.deleted_namespaces.clear()
        suffix = f"{kind}-{name}-{int(recorded)}"
        token, ns = f"m-{suffix}", f"ns-{suffix}"
        op_id = suffix
        subjects = _prepare_row(
            coord, kind, raw, token=token, ns=ns, op_id=op_id, recorded=recorded
        )

        classified, diagnostics = coord.classify_prepared_row(coord.journal.get(op_id))
        assert classified == WOULD_NEEDS_REVIEW, suffix
        assert diagnostics["observed_error"] == DAMAGED_REQUEST, suffix

        outcome, replay_diag = coord.replay_prepared_row(
            coord.journal.get(op_id), owner_token=oo.process_owner_token()
        )

        assert outcome == DRIFTED, suffix
        assert replay_diag["observed_error"] == DAMAGED_REQUEST, suffix
        row = coord.journal.get(op_id)
        assert row["state"] == "NEEDS_REVIEW", suffix
        assert row["last_error"] == DAMAGED_REQUEST, suffix
        assert adapter.deleted_nodes == [], suffix
        assert adapter.deleted_namespaces == [], suffix
        fence.seal_memory.assert_not_called()
        fence.seal_namespace.assert_not_called()
        fence.release.assert_not_called()
        fence.release_attempt.assert_not_called()
        assert coord.subjects.count_unpurged(op_id) == len(subjects), suffix
        unpurged = {
            (r["subject_type"], r["subject_value"])
            for r in coord.subjects.fetch_subjects(op_id, unpurged_only=True)
        }
        assert unpurged == set(subjects), suffix


def test_quarantine_leaves_a_closed_or_open_fence_as_it_was(tmp_path):
    adapter = FakeAdapter(members=["m-1"])
    fence = _fence(adapter)
    coord = _coordinator(tmp_path, adapter)
    for kind in ("memory", "namespace"):
        for held in (True, False):
            fence.reset_mock()
            suffix = f"{kind}-{int(held)}"
            token, ns = f"m-{suffix}", f"ns-{suffix}"
            op_id = suffix
            _prepare_row(
                coord, kind, "{not json", token=token, ns=ns, op_id=op_id, recorded=True
            )
            state = {"held": held}
            fence.lists_op.side_effect = lambda _op, s=state: s["held"]
            fence.release.side_effect = lambda _op, s=state: s.__setitem__("held", False)
            fence.release_attempt.side_effect = (
                lambda *_args, s=state: s.__setitem__("held", False)
            )

            outcome, _ = coord.replay_prepared_row(
                coord.journal.get(op_id), owner_token=oo.process_owner_token()
            )

            assert outcome == DRIFTED, suffix
            assert state["held"] is held, suffix
            fence.release.assert_not_called()
            fence.release_attempt.assert_not_called()


def test_orphan_sweep_does_not_open_the_fence_of_a_needs_review_row(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    op_id = journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json='{"targets": ["m-1"]}',
        target_uuid="m-1",
    )
    journal.mark_needs_review(
        op_id, observed_error=DAMAGED_REQUEST, owner_token=oo.process_owner_token()
    )

    with patch.object(ef, "release_memory", return_value=["ns-1"]) as release:
        released = ef.release_orphaned_erasing_ops(
            _FakeStore(op_id), journal, absent_grace_s=0
        )

    assert released == []
    release.assert_not_called()
    assert journal.get(op_id)["state"] == "NEEDS_REVIEW"


@pytest.mark.parametrize(
    ("kind", "name", "raw"),
    _LEGACY_SHAPES,
    ids=[f"{kind}-{name}" for kind, name, _raw in _LEGACY_SHAPES],
)
def test_older_intact_request_shapes_still_replay(erasure_rig, kind, name, raw):
    coord, _adapter, fence = erasure_rig
    fence.reset_mock()
    if kind == "memory":
        fence.lists_op.return_value = True
    suffix = f"legacy-{kind}-{name}"
    token, ns = f"m-{suffix}", f"g-{suffix}"
    op_id = suffix
    _prepare_row(coord, kind, raw, token=token, ns=ns, op_id=op_id, recorded=False)

    outcome, _ = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token()
    )

    assert outcome == REPLAYED
