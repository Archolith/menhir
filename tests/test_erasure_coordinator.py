"""Unit tests for the explicit-erasure saga (CF-165 Phase G).

Uses a fake graph adapter and a real SQLite sidecar under ``tmp_path``. Never touches the real
telemetry database or a live graph.
"""

from __future__ import annotations

import sqlite3
import uuid
from unittest.mock import Mock

import pytest

from menhir.infrastructure.erasure_fence import ErasureFenceRepository, SealResult
from menhir.infrastructure.namespace_erase_members import NamespaceMembers

from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import (
    ERASED,
    GRAPH_ALREADY_ABSENT,
    NOTHING_TO_ERASE,
    RESIDUAL_CONTENT,
    ErasureCoordinator,
)

pytestmark = [pytest.mark.unit]


class FakeAdapter:
    """Minimal graph stand-in. Records what erasure asked it to destroy."""

    def __init__(self, *, present: bool = True, members: list[str] | None = None) -> None:
        self.present = present
        self.members = members or []
        self.deleted_nodes: list[str] = []
        self.deleted_namespaces: list[str] = []

    def node_exists(self, node_uuid: str) -> bool:
        return self.present

    def delete_memory(self, node_uuid: str) -> bool:
        self.deleted_nodes.append(node_uuid)
        return self.present

    def capture_namespace_uuids(self, group_id: str, *, namespace: str | None = None):
        return list(self.members)

    def live_node_uuids(self, uuids):
        return set()

    def namespace_reserved_episode_uuids(self, group_id: str, *, namespace: str | None = None):
        return []

    def capture_namespace_members(self, group_id: str, *, namespace: str | None = None):
        return NamespaceMembers(frozenset(self.members), frozenset(), 0)

    def delete_namespace(self, group_id: str, *, namespace: str | None = None, attempt=None) -> int:
        self.deleted_namespaces.append(group_id)
        return len(self.members)


_LEGACY_SEED_GUARDS = (
    "trg_cf165_mcp_missing_lineage",
    "trg_cf165_merge_infer_lineage",
    "trg_cf165_merge_drop_unowned",
    "trg_cf165_recall_reason_insert",
    "trg_cf165_recall_reason_update",
)


def _coordinator(tmp_path, adapter: FakeAdapter) -> ErasureCoordinator:
    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    coord = ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    # This module deliberately manufactures historical residue with raw SQL after creating the
    # current schema. Coordinator construction re-runs telemetry readiness, so disable the
    # forward guards only after it completes; otherwise __post_init__ recreates the triggers.
    # Persistence-boundary tests separately prove current writes are minimized.
    with sqlite3.connect(db) as conn:
        for trigger in _LEGACY_SEED_GUARDS:
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        conn.commit()
    return coord


def _seed_revision(db, node_uuid: str, content: str = "secret") -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO memory_revisions "
            "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
            "VALUES (?,?,?,?,?,?)",
            ("t", node_uuid, "content", content, content, "test"),
        )
        conn.commit()


def _revision_values(db, node_uuid: str) -> list[tuple]:
    with sqlite3.connect(db) as conn:
        return conn.execute(
            "SELECT old_value, new_value FROM memory_revisions WHERE node_uuid = ?",
            (node_uuid,),
        ).fetchall()


def test_erase_memory_purges_sidecar_content(tmp_path):
    adapter = FakeAdapter(present=True)
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    _seed_revision(db, "n-1")

    out = coord.erase_memory("n-1")

    assert out["reason"] == ERASED
    assert adapter.deleted_nodes == ["n-1"]
    assert _revision_values(db, "n-1") == [(None, None)]


def test_residual_content_keeps_the_archive_read_veto(tmp_path):
    coord = _coordinator(tmp_path, FakeAdapter())
    db = tmp_path / "t.db"
    _seed_revision(db, "n-residual")
    store = McpTelemetryStore(db_path=db)
    assert store.get_original_content("n-residual") == "secret"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TRIGGER skip_revision_purge BEFORE UPDATE ON memory_revisions "
            "BEGIN SELECT RAISE(IGNORE); END"
        )

    out = coord.erase_memory("n-residual")

    assert out["reason"] == RESIDUAL_CONTENT
    assert _revision_values(db, "n-residual") == [("secret", "secret")]
    assert store.get_original_content("n-residual") is None
    reopened = ErasureSubjectStore(db_path=db)
    assert reopened.count_unpurged(out["op_id"]) > 0


def test_erasure_proceeds_when_graph_node_already_absent(tmp_path):
    """The gap this closes: the old delete path journaled nothing when the node was gone.

    A merge intentionally removes the absorbed node while keeping its recovery snapshot, so
    "already absent from the graph" is exactly the state in which sidecar content most needs
    erasing. The outcome must say which case it was.
    """
    adapter = FakeAdapter(present=False)
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    _seed_revision(db, "n-gone")

    out = coord.erase_memory("n-gone")

    assert out["reason"] == GRAPH_ALREADY_ABSENT
    # The delete IS attempted and reports it touched nothing. Skipping it on a prior probe was
    # the earlier design and it did not survive a live graph: the real adapter has no
    # node_exists, so the probe's fallback claimed "present" every time and this outcome could
    # never be reported outside tests.
    assert adapter.deleted_nodes == ["n-gone"]
    assert _revision_values(db, "n-gone") == [(None, None)]


def test_erase_memory_leaves_other_subjects_untouched(tmp_path):
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    db = tmp_path / "t.db"
    _seed_revision(db, "n-1", "erase-me")
    _seed_revision(db, "n-2", "keep-me")

    coord.erase_memory("n-1")

    assert _revision_values(db, "n-2") == [("keep-me", "keep-me")]


def test_prepare_records_subjects_and_commits_the_operation(tmp_path):
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    db = tmp_path / "t.db"
    _seed_revision(db, "n-1")

    out = coord.erase_memory("n-1")
    op_id = out["op_id"]

    rows = coord.subjects.fetch_subjects(op_id)
    assert [(r["subject_type"], r["subject_value"]) for r in rows] == [("NODE_UUID", "n-1")]
    # Subjects are stamped purged, so the read veto stops suppressing them once the content
    # is actually gone.
    assert coord.subjects.count_unpurged(op_id) == 0
    with sqlite3.connect(db) as conn:
        state = conn.execute(
            "SELECT state FROM graph_operations WHERE op_id = ?", (op_id,)
        ).fetchone()
    assert state[0] == "COMMITTED"


def test_namespace_erasure_captures_members_before_deleting(tmp_path):
    adapter = FakeAdapter(present=True, members=["m-1", "m-2"])
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    _seed_revision(db, "m-1")
    _seed_revision(db, "m-2")

    out = coord.erase_namespace("ns-1")

    assert out["reason"] == ERASED
    assert adapter.deleted_namespaces == ["ns-1"]
    # uuid-keyed rows for members are reachable only because membership was captured while the
    # graph could still be asked.
    assert _revision_values(db, "m-1") == [(None, None)]
    assert _revision_values(db, "m-2") == [(None, None)]

    subjects = {
        (r["subject_type"], r["subject_value"])
        for r in coord.subjects.fetch_subjects(out["op_id"])
    }
    assert ("NAMESPACE", "ns-1") in subjects
    assert ("NODE_UUID", "m-1") in subjects


def test_namespace_request_json_does_not_enumerate_members(tmp_path):
    """Membership belongs in the inventory table, not in request_json.

    A namespace erase must stay bounded, so the journal row records a count while the
    normalized subject rows carry the identities.
    """
    adapter = FakeAdapter(present=True, members=[f"m-{i}" for i in range(25)])
    coord = _coordinator(tmp_path, adapter)

    out = coord.erase_namespace("ns-big")

    with sqlite3.connect(tmp_path / "t.db") as conn:
        request_json = conn.execute(
            "SELECT request_json FROM graph_operations WHERE op_id = ?", (out["op_id"],)
        ).fetchone()[0]
    assert "m-7" not in request_json
    assert '"member_count":25' in request_json.replace(" ", "")


def test_dry_run_reports_without_mutating(tmp_path):
    adapter = FakeAdapter(present=True)
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    _seed_revision(db, "n-1")

    out = coord.erase_memory("n-1", dry_run=True)

    assert out["dry_run"] is True
    assert out["would_purge"]["memory_revisions.old_value"] == 1
    assert adapter.deleted_nodes == []
    assert _revision_values(db, "n-1") == [("secret", "secret")]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM graph_operations").fetchone()[0] == 0


def test_blank_subject_is_a_noop(tmp_path):
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    assert coord.erase_memory("  ")["reason"] == NOTHING_TO_ERASE
    assert coord.erase_namespace("")["reason"] == NOTHING_TO_ERASE


def test_erasure_is_idempotent(tmp_path):
    """Re-erasing the same subject must not fail; the second pass simply finds nothing."""
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    db = tmp_path / "t.db"
    _seed_revision(db, "n-1")

    first = coord.erase_memory("n-1")
    second = coord.erase_memory("n-1")

    assert first["reason"] == ERASED
    assert second["reason"] in (ERASED, GRAPH_ALREADY_ABSENT)
    assert _revision_values(db, "n-1") == [(None, None)]


def test_two_party_merge_recovery_is_erased_for_either_side(tmp_path):
    """A merge snapshot must not survive erasure of either participant.

    merge_audit.snapshot_json is NOT NULL, so the purge redacts it to an empty string; the
    content is gone either way while the audit row keeps its shape.
    """
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    db = tmp_path / "t.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO merge_audit "
            "(recorded_at, survivor_uuid, absorbed_uuid, similarity, snapshot_json) "
            "VALUES (?,?,?,?,?)",
            ("t", "surv-1", "abs-1", 0.9, '{"content":"secret"}'),
        )
        conn.commit()

    coord.erase_memory("abs-1")

    with sqlite3.connect(db) as conn:
        snapshot = conn.execute(
            "SELECT snapshot_json FROM merge_audit WHERE absorbed_uuid = ?", ("abs-1",)
        ).fetchone()[0]
    assert "secret" not in (snapshot or "")


def test_crashed_erasure_is_resumed_from_the_inventory(tmp_path):
    """The reason the inventory exists: resume without asking the graph anything.

    Simulates a crash after PREPARE by journaling the intent and subjects, then leaving the row
    PREPARED. Replay must purge the recorded subjects and commit, using only the inventory --
    the namespace members are deliberately absent from request_json.
    """
    adapter = FakeAdapter(present=True, members=["m-1"])
    adapter.backend = Mock()
    fence = adapter.backend.erasure_fence.return_value
    fence.sealed_closure_uuids.return_value = set()
    fence.rederive_flagged_uuids.return_value = set()
    fence.seal_namespace.return_value = SealResult(namespace_keys=["ns-1"], sealed_epoch=5)
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    _seed_revision(db, "m-1", "survived-the-crash")

    op_id = "crashed-op"
    with sqlite3.connect(db) as conn:
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json='{"namespace":"ns-1","member_count":1,"targets":[]}',
            target_key="erasure:namespace:ns-1",
            op_id=op_id,
            conn=conn,
        )
        coord.subjects.record_subjects(
            op_id, [("NAMESPACE", "ns-1"), ("NODE_UUID", "m-1")], conn=conn
        )
        conn.commit()

    outcome, diagnostics = coord.replay_prepared_row({"op_id": op_id}, owner_token=oo.process_owner_token())

    assert outcome == "REPLAYED"
    assert _revision_values(db, "m-1") == [(None, None)]
    fence.seal_namespace.assert_called_once_with(op_id, "ns-1")
    assert adapter.deleted_namespaces == ["ns-1"]
    assert adapter.deleted_nodes == []
    with sqlite3.connect(db) as conn:
        state = conn.execute(
            "SELECT state FROM graph_operations WHERE op_id = ?", (op_id,)
        ).fetchone()[0]
    assert state == "COMMITTED"
    assert coord.subjects.count_unpurged(op_id) == 0


def test_discovered_subjects_are_durable_before_release(tmp_path):
    adapter = FakeAdapter()
    adapter.backend = Mock()
    fence = adapter.backend.erasure_fence.return_value
    fence.seal_memory.return_value = SealResult()
    adapter.delete_memory_detailed = Mock(return_value={
        "touched": True,
        "derived_edges_deleted_uuids": ["deleted"],
        "derived_entities_flagged_uuids": ["flagged"],
    })
    adapter.scrub_merge_audit_for_episodes = Mock(return_value={"merge_absorbed_uuids": ["absorbed"]})
    coord = _coordinator(tmp_path, adapter)
    seen = set()

    def on_release(op):
        seen.update(
            (row["subject_type"], row["subject_value"])
            for row in coord.subjects.fetch_subjects(op, unpurged_only=True)
        )

    fence.release.side_effect = on_release
    coord.erase_memory("root")
    assert {("DERIVED_UUID", "deleted"), ("DERIVED_UUID", "absorbed"), ("FLAGGED_UUID", "flagged")} <= seen


def test_restart_imports_graph_only_receipt_before_purge(tmp_path):
    """A crash has committed graph deletion but no derived IDs reached SQLite."""
    adapter = FakeAdapter()
    adapter.backend = Mock()
    fence = Mock(spec=ErasureFenceRepository)
    adapter.backend.erasure_fence.return_value = fence
    fence.sealed_closure_uuids.return_value = {"root"}
    fence.rederive_flagged_uuids.return_value = set()
    fence.read_purge_receipt.side_effect = [({"edge", "absorbed"}, {"live"}), (set(), set())]
    from tests.test_erasure_graph_step_record import _attempt_surface

    _attempt_surface(fence)
    receipt = [("n1", ["edge", "absorbed"], ["live"])]
    # Seal-time checkpoint, the count read after the delete, then the release.
    fence.read_purge_receipt_nodes.side_effect = [receipt, [], []]
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    for item in ("edge", "absorbed", "live", "unrelated"):
        _seed_revision(db, item)
    with sqlite3.connect(db) as conn:
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE", request_json='{"targets":["root"]}',
            target_uuid="root", op_id="restart", conn=conn,
        )
        coord.subjects.record_subjects("restart", [("NODE_UUID", "root")], conn=conn)

    def validate_handoff(op):
        durable = ErasureSubjectStore(db_path=db).fetch_subjects(op, unpurged_only=True)
        assert {(row["subject_type"], row["subject_value"]) for row in durable} == {
            ("NODE_UUID", "root"), ("DERIVED_UUID", "edge"),
            ("DERIVED_UUID", "absorbed"), ("FLAGGED_UUID", "live"),
        }

    fence.clear_purge_receipt_nodes.side_effect = lambda a, _n: validate_handoff(a.op_id)
    result, _ = coord.replay_prepared_row({"op_id": "restart"}, owner_token=oo.process_owner_token())
    assert result == "REPLAYED"
    fence.clear_purge_receipt_nodes.assert_called_once()
    attempt, cleared = fence.clear_purge_receipt_nodes.call_args[0]
    assert (attempt.op_id, cleared) == ("restart", receipt)
    assert adapter.deleted_nodes == ["root"]
    for item in ("edge", "absorbed", "live"):
        assert _revision_values(db, item) == [(None, None)]
    assert _revision_values(db, "unrelated") == [("secret", "secret")]


def test_partial_seal_stays_closed_without_deletion(tmp_path):
    adapter = FakeAdapter()
    adapter.backend = Mock()
    fence = adapter.backend.erasure_fence.return_value
    fence.seal_memory.side_effect = RuntimeError("seal interrupted")
    coord = _coordinator(tmp_path, adapter)
    with pytest.raises(RuntimeError, match="seal interrupted"):
        coord.erase_memory("root")
    fence.release.assert_not_called()  # only the retry or an operator opens it (ADR 0028)
    assert adapter.deleted_nodes == []


def test_namespace_replay_uses_logical_scope_for_evidence_only(tmp_path):
    adapter = FakeAdapter()
    adapter.purge_turn_evidence = Mock(return_value=1)
    coord = _coordinator(tmp_path, adapter)
    request = '{"namespace":"partition","scoped_namespace":"logical","targets":[]}'
    with sqlite3.connect(tmp_path / "t.db") as conn:
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE", request_json=request,
            target_key="erasure:namespace:partition", op_id="bulk", conn=conn,
        )
        coord.subjects.record_subjects(
            "bulk", [("NAMESPACE", "partition"), ("NAMESPACE", "logical"), ("NODE_UUID", "member")],
            conn=conn,
        )
    outcome, _ = coord.replay_prepared_row(
        {"op_id": "bulk", "request_json": request}, owner_token=oo.process_owner_token()
    )
    assert outcome == "REPLAYED"
    assert adapter.deleted_namespaces == ["partition"]
    adapter.purge_turn_evidence.assert_called_once_with("logical")
    assert adapter.deleted_nodes == []


@pytest.mark.parametrize("markers", [set(), {"n"}, {"n", "late"}])
def test_replay_seals_only_before_first_memory_seal(tmp_path, markers):
    adapter = FakeAdapter()
    adapter.backend = Mock()
    fence = adapter.backend.erasure_fence.return_value
    fence.sealed_closure_uuids.return_value = markers
    fence.rederive_flagged_uuids.return_value = set()
    fence.seal_memory.return_value = SealResult(closure_uuids=["n", "late"])
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    _seed_revision(db, "late")
    request = '{"targets":["n"],"caller_namespace":"tenant"}'
    with sqlite3.connect(db) as conn:
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE", request_json=request,
            target_uuid="n", op_id="op", conn=conn,
        )
        coord.subjects.record_subjects(
            "op", [("NODE_UUID", "n"), ("DERIVED_UUID", "derived")], conn=conn
        )
    outcome, _ = coord.replay_prepared_row(
        {"op_id": "op", "request_json": request}, owner_token=oo.process_owner_token()
    )
    assert outcome == "REPLAYED"
    if markers:
        fence.seal_memory.assert_not_called()
    else:
        fence.seal_memory.assert_called_once_with("op", ["n"], caller_namespace="tenant")
    fence.release.assert_called_once_with("op")
    assert adapter.deleted_nodes == sorted(markers or {"n", "late"})
    if "late" in adapter.deleted_nodes:
        assert _revision_values(db, "late") == [(None, None)]


def test_replay_of_an_already_purged_row_just_commits(tmp_path):
    """Purge finished but the commit did not land: nothing to erase, only a state to settle."""
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    db = tmp_path / "t.db"
    op_id = "done-but-uncommitted"
    with sqlite3.connect(db) as conn:
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json='{"targets":["n-9"]}',
            target_uuid="n-9",
            op_id=op_id,
            conn=conn,
        )
        coord.subjects.record_subjects(op_id, [("NODE_UUID", "n-9")], conn=conn)
        conn.commit()
    coord.subjects.mark_purged(op_id)

    outcome, _ = coord.replay_prepared_row({"op_id": op_id}, owner_token=oo.process_owner_token())

    assert outcome == "SKIPPED"
    with sqlite3.connect(db) as conn:
        state = conn.execute(
            "SELECT state FROM graph_operations WHERE op_id = ?", (op_id,)
        ).fetchone()[0]
    assert state == "COMMITTED"


def test_erasure_kind_is_registered_so_recovery_never_blocks_boot(tmp_path):
    """An unmapped kind reports UNKNOWN_KIND and blocks write-readiness.

    With live recovery armed that means refusing to start, so the erasure handler must be
    registered by the same default wiring startup uses.
    """
    from menhir.services.saga_reconcile_dispatcher import build_handlers

    handlers = build_handlers(erasure=_coordinator(tmp_path, FakeAdapter()))
    assert "EXPLICIT_ERASURE" in handlers


def test_in_flight_erasure_suppresses_the_archive_read(tmp_path):
    """The window CF-165 named: content readable after the graph node is gone.

    get_original_content is keyed on node_uuid alone with no graph-existence check, so it
    answers for a deleted node. Between a committed erasure intent and a finished purge the
    row still holds the text, so the veto -- not the purge -- is what closes that window.
    """
    from menhir.infrastructure.telemetry.recall_store import TelemetryRecallStoreMixin  # noqa: F401

    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    db = tmp_path / "t.db"
    _seed_revision(db, "n-live", "still-here")
    store = McpTelemetryStore(db_path=db)

    # Readable before any erasure exists.
    assert store.get_original_content("n-live") == "still-here"

    # Intent committed, purge deliberately NOT run: this is the in-flight window.
    coord.subjects.record_subjects("op-x", [("NODE_UUID", "n-live")])

    assert store.get_original_content("n-live") is None
    # The row is genuinely still there -- suppression is doing the work, not deletion.
    assert _revision_values(db, "n-live") == [("still-here", "still-here")]

    # Once the purge completes the subject stops being suppressed, and the content is gone
    # for real rather than merely hidden.
    coord.subjects.mark_purged("op-x")
    assert store.get_original_content("n-live") == "still-here"


def test_completed_erasure_leaves_nothing_for_the_archive_read(tmp_path):
    """End to end: after a real erasure the archive read returns nothing because the content
    is gone, not because it is being hidden."""
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    db = tmp_path / "t.db"
    _seed_revision(db, "n-erased", "secret")
    store = McpTelemetryStore(db_path=db)

    coord.erase_memory("n-erased")

    assert store.get_original_content("n-erased") is None
    assert _revision_values(db, "n-erased") == [(None, None)]


def test_every_sidecar_content_reader_honours_the_veto(tmp_path):
    """All four readers that can return memory text must suppress an in-flight erasure.

    Each is keyed on a uuid with no graph-existence check, so each answers for a node that is
    already deleted. Installing the veto on one of them would only narrow the window.
    """
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    db = tmp_path / "t.db"
    store = McpTelemetryStore(db_path=db)
    _seed_revision(db, "n-hot", "still-readable")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO merge_audit "
            "(recorded_at, survivor_uuid, absorbed_uuid, similarity, snapshot_json) "
            "VALUES (?,?,?,?,?)",
            ("t", "surv-hot", "n-hot", 0.9, '{"content":"absorbed secret"}'),
        )
        conn.commit()

    # Visible before any erasure intent exists.
    assert store.get_original_content("n-hot") == "still-readable"
    assert any(r["node_uuid"] == "n-hot" for r in store.fold_revisions_by_field(min_count=1))
    assert store.fold_revisions_bounded()["groups"]
    assert store.fetch_merge_audit(absorbed_uuid="n-hot")

    # Intent committed, purge deliberately not run.
    coord.subjects.record_subjects("op-hot", [("NODE_UUID", "n-hot")])

    assert store.get_original_content("n-hot") is None
    assert not [r for r in store.fold_revisions_by_field(min_count=1) if r["node_uuid"] == "n-hot"]
    assert not [
        g for g in store.fold_revisions_bounded()["groups"] if g["node_uuid"] == "n-hot"
    ]
    # Two-party: erasing the ABSORBED side must hide the row the survivor also points at.
    assert store.fetch_merge_audit(absorbed_uuid="n-hot") == []
    assert store.fetch_merge_audit(survivor_uuid="surv-hot") == []

    # The rows are all still present -- suppression, not deletion, is doing the work.
    assert _revision_values(db, "n-hot") == [("still-readable", "still-readable")]


def test_erased_merge_snapshot_reads_as_erased_not_corrupt(tmp_path):
    """The plan's requirement: erasure must be distinguishable from corruption.

    An empty string made the parser fail exactly as it does on a malformed row, sending an
    operator after a data-integrity bug that does not exist.
    """
    from menhir.domain.legacy_snapshot import LegacySnapshotError, SnapshotErasedError, parse

    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    db = tmp_path / "t.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO merge_audit "
            "(recorded_at, survivor_uuid, absorbed_uuid, similarity, snapshot_json) "
            "VALUES (?,?,?,?,?)",
            ("t", "surv-p", "abs-p", 0.9, '{"content":"secret"}'),
        )
        conn.commit()

    coord.erase_memory("abs-p")

    with sqlite3.connect(db) as conn:
        snapshot = conn.execute(
            "SELECT snapshot_json FROM merge_audit WHERE absorbed_uuid = ?", ("abs-p",)
        ).fetchone()[0]

    assert "secret" not in snapshot
    with pytest.raises(SnapshotErasedError):
        parse(snapshot)
    # A genuinely corrupt row still reports as malformed, so the two stay separable.
    with pytest.raises(LegacySnapshotError) as corrupt:
        parse("{not json")
    assert not isinstance(corrupt.value, SnapshotErasedError)


def test_backend_reports_which_erasure_outcome_occurred(tmp_path, monkeypatch):
    """The distinction a bool cannot carry, end to end through the backend.

    graph_already_absent means the node was gone but content WAS erased. Collapsing that into
    "not found" tells the caller nothing happened, when in fact their content was destroyed.
    """
    import asyncio

    from menhir.core.backend_runtime_data_ops import RuntimeProviderDataOpsMixin

    class Provider(RuntimeProviderDataOpsMixin):
        def __init__(self, coord):
            self._erasure_coordinator = coord

        async def _off_loop(self, fn, *args, **kwargs):
            return fn(*args, **kwargs)

    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    coord = ErasureCoordinator(
        graph_adapter=FakeAdapter(present=False),
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    provider = Provider(coord)
    # Canonical uuids: the backend refuses any other target as invalid_target before erasing.
    absent = "5d0c2f7a-1b3e-4c8d-9a6f-0e2b4d6c8a10"
    never = "7e1a3c5b-2d4f-4a6b-8c0d-1f3e5a7c9b20"
    _seed_revision(db, absent, "residue")

    outcome = asyncio.run(provider.erase_memory(absent))
    assert outcome["reason"] == GRAPH_ALREADY_ABSENT
    assert outcome["purged"]["memory_revisions.old_value"] == 1

    # delete_memory still answers True: something WAS erased, so "not found" would be a lie.
    assert asyncio.run(provider.delete_memory(absent)) is True

    # And a subject with nothing anywhere is the genuine negative.
    assert asyncio.run(provider.delete_memory(never)) is False
    assert asyncio.run(provider.erase_memory(never))["reason"] == NOTHING_TO_ERASE


# --------------------------------------------------------------------------- CF-165 closure
#
# Counterexamples for the two holes the closure review found: an erasure that reports success
# after failing to learn who its subjects were, and an erasure that reports success while
# content sits in rows no subject key can reach.


class UnenumerableAdapter(FakeAdapter):
    """Graph that cannot answer "who is in this namespace?" but would happily delete it."""

    def capture_namespace_uuids(self, group_id: str, *, namespace: str | None = None):
        raise ConnectionError("neo4j unreachable")


def _seed_mcp_event(db, *, node_uuid, preview="secret preview text"):
    """One mcp_events row. ``node_uuid=None`` mimics a pre-lineage-migration row."""
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO mcp_events "
            "(started_at, completed_at, duration_ms, operation, kind, success, "
            "payload_preview, node_uuid) VALUES (?,?,?,?,?,?,?,?)",
            ("t", "t", 1, "add_memory", "tool", 1, preview, node_uuid),
        )
        conn.commit()


def test_membership_capture_failure_abstains_and_deletes_nothing(tmp_path):
    """A failed enumeration must not be read as an empty partition.

    The old behaviour returned [], deleted the graph partition, purged only namespace-keyed
    rows and reported ``erased`` -- after which the member uuids were unknowable forever,
    because the graph that could name them had just been destroyed.
    """
    from menhir.services.erasure_coordinator import MEMBERSHIP_CAPTURE_FAILED

    adapter = UnenumerableAdapter(members=["m-1", "m-2"])
    coord = _coordinator(tmp_path, adapter)

    out = coord.erase_namespace("group-x", namespace="ns-x")

    assert out["reason"] == MEMBERSHIP_CAPTURE_FAILED
    # The point of failing closed: nothing was destroyed, so a retry is safe.
    assert adapter.deleted_namespaces == []
    # And no durable intent was left behind for a reconciler to resume.
    with sqlite3.connect(tmp_path / "t.db") as conn:
        rows = conn.execute(
            "SELECT COUNT(*) FROM graph_operations WHERE operation_kind = 'EXPLICIT_ERASURE'"
        ).fetchone()
    assert rows[0] == 0


def test_unaddressable_rows_refuse_a_plain_erased_verdict(tmp_path):
    """Content in a keyed column whose key is NULL is unreachable, and must be reported."""
    from menhir.services.erasure_coordinator import ERASED_INCOMPLETE

    db = tmp_path / "t.db"
    adapter = FakeAdapter(present=True)
    coord = _coordinator(tmp_path, adapter)
    _seed_revision(db, "n-1")
    # A pre-migration row: carries memory text, has no lineage, so no subject addresses it.
    _seed_mcp_event(db, node_uuid=None)

    out = coord.erase_memory("n-1")

    assert out["reason"] == ERASED_INCOMPLETE
    assert out["unaddressable_rows"]["mcp_events.payload_preview"] == 1
    assert "mcp_events.payload_preview" in out["unaddressable"]
    # The addressable half still actually happened -- this is not a refusal to erase.
    assert out["purged"]


def test_clean_corpus_still_reports_plain_erased(tmp_path):
    """The incompleteness signal must not be permanently stuck on."""
    db = tmp_path / "t.db"
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    _seed_revision(db, "n-1")
    # Same table, but this row carries lineage, so a subject CAN address it.
    _seed_mcp_event(db, node_uuid="n-2")

    out = coord.erase_memory("n-1")

    assert out["reason"] == ERASED
    assert out["unaddressable_rows"] == {}


def test_unaddressable_census_covers_the_dry_run_too(tmp_path):
    """A preview must predict the verdict the real run will give, not a cleaner one."""
    from menhir.services.erasure_coordinator import ERASED_INCOMPLETE

    db = tmp_path / "t.db"
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    _seed_revision(db, "n-1")
    _seed_mcp_event(db, node_uuid=None)

    out = coord.erase_memory("n-1", dry_run=True)

    assert out["reason"] == ERASED_INCOMPLETE
    assert out["unaddressable_rows"]["mcp_events.payload_preview"] == 1


def test_erased_marker_and_blank_rows_are_not_counted_as_stranded(tmp_path):
    """Already-erased content is not residue; only populated content strands."""
    from menhir.infrastructure.telemetry.erasure_purge import count_unaddressable_content

    db = tmp_path / "t.db"
    _coordinator(tmp_path, FakeAdapter())
    _seed_mcp_event(db, node_uuid=None, preview="")
    with sqlite3.connect(db) as conn:
        assert count_unaddressable_content(conn) == {}


# --------------------------------------------------------------------------- accepted residue
#
# The waiver exists so a decided-upon legacy batch stops reporting. Its whole safety argument is
# that it is BOUNDED: waiving "rows whose key is NULL" as a rule would re-open CF-165 silently.


def test_waiver_silences_the_accepted_batch(tmp_path):
    from menhir.infrastructure.telemetry.erasure_purge import (
        count_unaddressable_content,
        record_residue_waiver,
    )

    db = tmp_path / "t.db"
    _coordinator(tmp_path, FakeAdapter())
    _seed_mcp_event(db, node_uuid=None)
    _seed_mcp_event(db, node_uuid=None)

    with sqlite3.connect(db) as conn:
        assert count_unaddressable_content(conn)["mcp_events.payload_preview"] == 2
        record_residue_waiver(
            conn, note="legacy batch, accepted", columns=["mcp_events.payload_preview"]
        )
        conn.commit()
        assert count_unaddressable_content(conn) == {}


def test_waiver_does_not_cover_rows_stranded_afterwards(tmp_path):
    """The counterexample the whole design exists for.

    A blanket "ignore NULL lineage" rule would swallow this row and hand CF-165 straight back.
    The ceiling is an id, and AUTOINCREMENT guarantees the new row sits above it.
    """
    from menhir.infrastructure.telemetry.erasure_purge import (
        count_unaddressable_content,
        record_residue_waiver,
    )

    db = tmp_path / "t.db"
    _coordinator(tmp_path, FakeAdapter())
    _seed_mcp_event(db, node_uuid=None, preview="legacy row")
    with sqlite3.connect(db) as conn:
        record_residue_waiver(
            conn, note="legacy batch, accepted", columns=["mcp_events.payload_preview"]
        )
        conn.commit()
        assert count_unaddressable_content(conn) == {}

    # A NEW row strands after the waiver: same shape, same NULL key, later id.
    _seed_mcp_event(db, node_uuid=None, preview="stranded after the waiver")
    with sqlite3.connect(db) as conn:
        assert count_unaddressable_content(conn)["mcp_events.payload_preview"] == 1


def test_erasure_reports_erased_again_once_residue_is_accepted(tmp_path):
    from menhir.infrastructure.telemetry.erasure_purge import record_residue_waiver

    db = tmp_path / "t.db"
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    _seed_revision(db, "n-1")
    _seed_mcp_event(db, node_uuid=None)
    with sqlite3.connect(db) as conn:
        record_residue_waiver(
            conn, note="legacy batch, accepted", columns=["mcp_events.payload_preview"]
        )
        conn.commit()

    assert coord.erase_memory("n-1")["reason"] == ERASED


def test_a_new_stranding_reopens_the_incomplete_verdict(tmp_path):
    """Accepting the legacy batch must not make the mechanism permanently blind."""
    from menhir.infrastructure.telemetry.erasure_purge import record_residue_waiver
    from menhir.services.erasure_coordinator import ERASED_INCOMPLETE

    db = tmp_path / "t.db"
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    _seed_mcp_event(db, node_uuid=None, preview="legacy row")
    with sqlite3.connect(db) as conn:
        record_residue_waiver(
            conn, note="legacy batch, accepted", columns=["mcp_events.payload_preview"]
        )
        conn.commit()

    _seed_mcp_event(db, node_uuid=None, preview="new stranding")
    _seed_revision(db, "n-1")
    assert coord.erase_memory("n-1")["reason"] == ERASED_INCOMPLETE


# ------------------------------------------------------- episode-keyed content (closure round 2)
#
# The reviewer's counterexample: a captured uuid went only into node_uuids, so every
# episode_uuid-keyed column was skipped -- by the purge, by the residual check for the same
# reason, and by the unaddressable census, which does not flag them because their key IS set.


def _seed_failure_event(db, *, episode_uuid, details="user content in a diagnostic payload"):
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO failure_events "
            "(recorded_at, operation, episode_uuid, failure_stage, classification, "
            "retryable, error, details_json) VALUES (?,?,?,?,?,?,?,?)",
            ("t", "add_episode", episode_uuid, "extract", "transient", 0, "boom", details),
        )
        conn.commit()


def _failure_details(db, episode_uuid):
    with sqlite3.connect(db) as conn:
        return [
            r[0]
            for r in conn.execute(
                "SELECT details_json FROM failure_events WHERE episode_uuid = ?",
                (episode_uuid,),
            )
        ]


def test_namespace_erasure_reaches_episode_keyed_content(tmp_path):
    """A namespace member that is an Episodic node owns episode_uuid-keyed rows too."""
    db = tmp_path / "t.db"
    episode = "ep-in-namespace"
    adapter = FakeAdapter(members=[episode])
    coord = _coordinator(tmp_path, adapter)
    _seed_failure_event(db, episode_uuid=episode)

    out = coord.erase_namespace("group-x", namespace="ns-x")

    assert out["reason"] in (ERASED, GRAPH_ALREADY_ABSENT)
    assert _failure_details(db, episode) == [None]


def test_single_node_erasure_reaches_its_episode_keyed_content(tmp_path):
    """Same defect one call over: erase_memory on an Episodic node."""
    db = tmp_path / "t.db"
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    _seed_failure_event(db, episode_uuid="ep-1")

    coord.erase_memory("ep-1")

    assert _failure_details(db, "ep-1") == [None]


def test_replayed_erasure_reaches_episode_keyed_content(tmp_path):
    """The recovery path must rebuild the same subjects as the forward path.

    A replay that mapped subjects differently would faithfully resume an erasure that misses
    exactly what the original missed.
    """
    db = tmp_path / "t.db"
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    _seed_failure_event(db, episode_uuid="ep-crashed")

    op_id = uuid.uuid4().hex
    coord.journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json='{"targets":["ep-crashed"],"namespace":null}',
        target_uuid="ep-crashed",
        op_id=op_id,
    )
    coord.subjects.record_subjects(op_id, [("NODE_UUID", "ep-crashed")])

    coord.replay_prepared_row(
        {"op_id": op_id, "operation_kind": "EXPLICIT_ERASURE"}, owner_token=oo.process_owner_token()
    )

    assert _failure_details(db, "ep-crashed") == [None]


def test_session_keyed_content_is_reported_not_silently_skipped(tmp_path):
    """What cannot be derived must at least be visible.

    recall_receipts has session_id and client_id and no namespace, so a namespace erasure has
    nothing to derive its sessions from. Guessing would cross namespace boundaries; staying
    quiet is what let the episode-keyed class hide. So: report it.
    """
    db = tmp_path / "t.db"
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO recall_receipts (token, operation, session_id, created_at, reason) "
            "VALUES (?,?,?,?,?)",
            ("tok", "recall", "sess-1", "t", "operator rating text"),
        )
        conn.commit()
    _seed_revision(db, "n-1")

    out = coord.erase_memory("n-1")

    assert "recall_receipts.reason" in out["not_covered"]


def test_repeat_erase_keeps_its_outcome_and_reports_nothing_cleared(tmp_path):
    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    coord = ErasureCoordinator(
        graph_adapter=FakeAdapter(present=False),
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    absent = "5d0c2f7a-1b3e-4c8d-9a6f-0e2b4d6c8a10"
    _seed_revision(db, absent, "residue")

    first = coord.erase_memory(absent)
    second = coord.erase_memory(absent)

    assert first["reason"] == second["reason"] == GRAPH_ALREADY_ABSENT
    assert sum(first["purged"].values()) > 0
    assert sum(second["purged"].values()) == 0
