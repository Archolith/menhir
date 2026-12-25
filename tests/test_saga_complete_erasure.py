"""`menhir saga complete-erasure`: finishing a quarantined EXPLICIT_ERASURE.

Real journal + real subject store under ``tmp_path`` with fake handlers for the operator surface,
plus the real :class:`ErasureCoordinator` over a fake graph adapter where the recovery behavior
matters. Never touches the real telemetry database or a live graph.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest
from typer.testing import CliRunner

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_fence import ErasureFenceRepository, SealResult
from menhir.infrastructure.namespace_erase_members import NamespaceMembers
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_model import GraphOperationError
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services import saga_operator as ops
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.saga_reconcile_outcomes import DRIFTED, STALE

pytestmark = [pytest.mark.unit]

_REMOTE = "instance-unset:otherhost:4242:0123456789abcdef0123456789abcdef"


# ------------------------------------------------------------------ operator-surface fakes


class FakeHandler:
    """Minimal erasure handler: a subject store plus classify/replay stand-ins."""

    def __init__(
        self,
        subjects,
        *,
        classify=None,
        replay=None,
        graph_step_status=None,
        namespace_without_record=None,
    ):
        self.subjects = subjects
        self._classify = classify
        self._replay = replay
        self._graph_step_status = graph_step_status
        self._namespace_without_record = namespace_without_record
        self.classify_calls = 0
        self.replay_calls = 0

    def classify_prepared_row(self, row):
        self.classify_calls += 1
        if self._classify is not None:
            return self._classify(row)
        return ops.REPLAYED, {}

    def replay_prepared_row(self, row, *, owner_token, include_newer=False):
        self.replay_calls += 1
        return self._replay(row, owner_token) if self._replay is not None else (ops.REPLAYED, {})

    def namespace_graph_step_status(self, op_id):
        if self._graph_step_status is None:
            return False, 0
        return self._graph_step_status(op_id)

    def is_namespace_erase_without_record(self, op_id):
        if self._namespace_without_record is None:
            return False
        return self._namespace_without_record(op_id)


class BareHandler:
    """An erasure handler without the namespace status methods (an older handler)."""

    def __init__(self, subjects, *, replay=None):
        self.subjects = subjects
        self._replay = replay
        self.replay_calls = 0

    def classify_prepared_row(self, row):
        return ops.REPLAYED, {}

    def replay_prepared_row(self, row, *, owner_token, include_newer=False):
        self.replay_calls += 1
        return self._replay(row, owner_token) if self._replay is not None else (ops.REPLAYED, {})


@pytest.fixture
def journal(tmp_path) -> GraphOperationsJournal:
    return GraphOperationsJournal(db_path=tmp_path / "ops.db")


@pytest.fixture
def subjects(tmp_path) -> ErasureSubjectStore:
    return ErasureSubjectStore(db_path=tmp_path / "ops.db")


def _quarantined_erasure(
    journal, *, targets=("a",), op_id=None, observed_error="residual content after purge"
) -> str:
    """A NEEDS_REVIEW EXPLICIT_ERASURE row, exactly how a quarantined erase looks."""
    op_id = op_id or uuid.uuid4().hex
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": list(targets)}),
        target_key=f"erase|{op_id}",
        op_id=op_id,
        owner_token=_REMOTE,
    )
    journal.mark_needs_review(op_id, owner_token=_REMOTE, observed_error=observed_error)
    return op_id


def _row(journal, op_id) -> dict:
    with sqlite3.connect(journal.db_path) as conn:
        conn.row_factory = sqlite3.Row
        return dict(
            conn.execute("SELECT * FROM graph_operations WHERE op_id = ?", (op_id,)).fetchone()
        )


def _claims(journal, op_id) -> list[dict]:
    with sqlite3.connect(journal.db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT claim_token, claim_kind FROM graph_operation_claims WHERE op_id = ?",
            (op_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def _expire(journal, op_id) -> None:
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "UPDATE graph_operations SET owner_lease_expires_at = ? WHERE op_id = ?",
            (past, op_id),
        )


def _handlers(subjects, *, classify=None, replay=None) -> dict:
    return {"EXPLICIT_ERASURE": FakeHandler(subjects, classify=classify, replay=replay)}


# ------------------------------------------------------------------ dry run and refusals


def test_dry_run_writes_nothing(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])
    before = _row(journal, op_id)
    res = ops.complete_erasure(journal, _handlers(subjects), op_id, by="me")
    assert res["ok"] and res["applied"] is False
    assert _row(journal, op_id) == before
    assert _claims(journal, op_id) == [{"claim_token": _REMOTE, "claim_kind": "prepare"}]


def test_missing_by_is_refused(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])
    assert ops.complete_erasure(journal, _handlers(subjects), op_id, by="")["refused"]
    assert ops.complete_erasure(journal, _handlers(subjects), op_id, by="   ")["refused"]
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"


def test_no_such_row_is_refused(journal, subjects):
    res = ops.complete_erasure(journal, _handlers(subjects), "missing", by="me")
    assert res["refused"] and "no such operation" in res["reason"]


def test_wrong_kind_is_refused(journal, subjects):
    op_id = journal.prepare(
        operation_kind="ENTITY_MERGE",
        request_json=json.dumps({"survivor_uuid": "s", "absorbed_uuid": "a"}),
        target_key="s|a",
        owner_token=_REMOTE,
        erasure_watermark=journal.read_erasure_watermark(),
    )
    journal.mark_needs_review(op_id, owner_token=_REMOTE, observed_error="x")
    res = ops.complete_erasure(journal, _handlers(subjects), op_id, by="me")
    assert res["refused"] and res["kind"] == "ENTITY_MERGE"
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"


def test_prepared_state_points_at_live_replay(journal, subjects):
    op_id = journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": ["a"]}),
        target_key="erase|a",
        owner_token=_REMOTE,
    )
    res = ops.complete_erasure(journal, _handlers(subjects), op_id, by="me", apply=True)
    assert res["refused"] and "live replay" in res["reason"]
    assert _row(journal, op_id)["state"] == "PREPARED"
    assert _row(journal, op_id)["owner_token"] == _REMOTE


def test_terminal_state_is_refused(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute("UPDATE graph_operations SET state = 'COMMITTED' WHERE op_id = ?", (op_id,))
    res = ops.complete_erasure(journal, _handlers(subjects), op_id, by="me", apply=True)
    assert res["refused"] and "COMMITTED" in res["reason"]


def test_no_replay_handler_is_refused(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])

    class NotAHandler:
        subjects = None

    res = ops.complete_erasure(journal, {"EXPLICIT_ERASURE": NotAHandler()}, op_id, by="me")
    assert res["refused"] and "replay_prepared_row" in res["reason"]
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"


# ------------------------------------------------------------------ no-inventory refusal


def test_no_recorded_subjects_is_refused_and_row_unchanged(journal, subjects):
    op_id = _quarantined_erasure(journal)
    before = _row(journal, op_id)
    res = ops.complete_erasure(journal, _handlers(subjects), op_id, by="me", apply=True)
    assert res["refused"] and "inventory is missing" in res["reason"]
    assert _row(journal, op_id) == before


def test_all_subjects_already_purged_completes_and_commits(tmp_path):
    """With subjects recorded but every one purged, the replay commits -- that is the point."""
    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    journal = GraphOperationsJournal(db_path=db)
    subjects = ErasureSubjectStore(db_path=db)
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])
    subjects.mark_purged(op_id)

    # A replay stand-in that mirrors the real coordinator: no unpurged subjects -> commit/skip.
    def replay(row, token):
        journal.mark_committed(op_id, owner_token=token, after_graph_work=False)
        return ops.SKIPPED, {"reason": "no unpurged subjects"}

    res = ops.complete_erasure(journal, _handlers(subjects, replay=replay), op_id, by="me", apply=True)
    assert res["ok"] and res["outcome"] == ops.SKIPPED
    assert _row(journal, op_id)["state"] == "COMMITTED"


def test_subject_read_raising_is_a_clean_refusal_without_exception_text(journal):
    op_id = _quarantined_erasure(journal)

    class BoomStore:
        def fetch_subjects(self, op_id, **kwargs):
            raise RuntimeError("database is locked: secret-payload-fragment")

    handler = FakeHandler(BoomStore())
    res = ops.complete_erasure(journal, {"EXPLICIT_ERASURE": handler}, op_id, by="me", apply=True)
    assert res["refused"] and "RuntimeError" in res["reason"]
    assert "secret-payload-fragment" not in json.dumps(res)
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"


def test_classify_raising_is_a_clean_refusal_without_exception_text(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])

    def classify(row):
        raise RuntimeError("graph closed: secret-payload-fragment")

    res = ops.complete_erasure(
        journal, _handlers(subjects, classify=classify), op_id, by="me", apply=False
    )
    assert res["refused"] and "RuntimeError" in res["reason"]
    assert "secret-payload-fragment" not in json.dumps(res)
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"


# ------------------------------------------------------------------ ownership and atomicity


def test_reopen_gives_owner_and_unexpired_lease_and_second_reopen_is_false(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])
    token = oo.new_claim_token()
    assert journal.reopen_quarantined_erasure(op_id, owner_token=token, operator="alice") is True
    row = _row(journal, op_id)
    assert row["state"] == "PREPARED"
    assert row["owner_token"] == token
    assert row["owner_heartbeat_at"]
    assert row["owner_lease_expires_at"] > oo.utc_now_iso()
    assert row["resolved_by_token"] is None
    assert row["owner_death_attested_by"] is None
    # The operator is kept in the claim chain.
    assert {"claim_token": token, "claim_kind": "operator:alice"} in _claims(journal, op_id)
    # The row is no longer NEEDS_REVIEW, so a second re-open changes nothing.
    assert journal.reopen_quarantined_erasure(op_id, owner_token=oo.new_claim_token(), operator="bob") is False


def test_two_operators_run_exactly_one_replay(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])
    ran: list[str] = []

    def replay(row, token):
        ran.append(token)
        journal.mark_committed(op_id, owner_token=token, after_graph_work=False)
        return ops.REPLAYED, {}

    handlers = _handlers(subjects, replay=replay)
    first = ops.complete_erasure(journal, handlers, op_id, by="alice", apply=True)
    second = ops.complete_erasure(journal, handlers, op_id, by="bob", apply=True)
    assert first["ok"] and first["outcome"] == ops.REPLAYED
    # The second sees a COMMITTED row and refuses before replaying.
    assert second["refused"]
    assert ran == [first["claim_token"]]


def test_blank_owner_token_raises(journal):
    op_id = _quarantined_erasure(journal)
    with pytest.raises(GraphOperationError):
        journal.reopen_quarantined_erasure(op_id, owner_token="   ", operator="alice")


def test_blank_operator_raises(journal):
    op_id = _quarantined_erasure(journal)
    with pytest.raises(GraphOperationError):
        journal.reopen_quarantined_erasure(op_id, owner_token=oo.new_claim_token(), operator="  ")


def test_another_op_holding_a_participant_lock_refuses_and_leaves_row_unchanged(journal):
    op_id = _quarantined_erasure(journal)
    before = _row(journal, op_id)
    # A quarantined row keeps its participant locks, so a second op cannot be PREPAREd on "a".
    # Construct the foreign holder directly: the lock row for "a" belongs to another op_id.
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "UPDATE graph_operation_locks SET op_id = ? WHERE entity_uuid = ?", ("other", "a")
        )
        conn.commit()
    assert (
        journal.reopen_quarantined_erasure(op_id, owner_token=oo.new_claim_token(), operator="me")
        is False
    )
    assert _row(journal, op_id) == before


def test_reopen_backfills_missing_participant_locks(journal):
    op_id = _quarantined_erasure(journal, targets=("a", "b"))
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute("DELETE FROM graph_operation_locks WHERE op_id = ?", (op_id,))
    token = oo.new_claim_token()
    assert journal.reopen_quarantined_erasure(op_id, owner_token=token, operator="me") is True
    with sqlite3.connect(journal.db_path) as conn:
        held = {
            r[0]
            for r in conn.execute(
                "SELECT entity_uuid FROM graph_operation_locks WHERE op_id = ?", (op_id,)
            )
        }
    assert held == {"a", "b"}


# ------------------------------------------------------------------ failure and drift


def test_replay_raising_records_type_name_only_and_second_run_succeeds(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])
    secret = "erased-content-that-must-not-be-stored"
    calls = {"n": 0}

    def replay(row, token):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError(f"graph exploded: {secret}")
        journal.mark_committed(op_id, owner_token=token, after_graph_work=False)
        return ops.REPLAYED, {}

    handlers = _handlers(subjects, replay=replay)
    first = ops.complete_erasure(journal, handlers, op_id, by="alice", apply=True)
    assert first["refused"] and first["quarantined"] is True
    assert "RuntimeError" in first["reason"] and secret not in json.dumps(first)
    row = _row(journal, op_id)
    assert row["state"] == "NEEDS_REVIEW"
    assert "RuntimeError" in row["last_error"] and secret not in row["last_error"]
    assert secret not in json.dumps(_claims(journal, op_id))

    second = ops.complete_erasure(journal, handlers, op_id, by="alice", apply=True)
    assert second["ok"] and second["outcome"] == ops.REPLAYED
    assert _row(journal, op_id)["state"] == "COMMITTED"


def test_replay_raising_reports_when_the_row_cannot_be_requarantined(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])

    def replay(row, token):
        raise RuntimeError("boom")

    journal.mark_needs_review = _always_raises  # type: ignore[assignment]
    res = ops.complete_erasure(journal, _handlers(subjects, replay=replay), op_id, by="alice", apply=True)
    assert res["refused"] and res["quarantined"] is False
    assert "menhir saga show" in res["reason"]
    assert _row(journal, op_id)["state"] == "PREPARED"


def _always_raises(*_a, **_k):
    raise RuntimeError("cannot quarantine")


def test_drifted_is_not_ok_and_row_is_needs_review(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])

    def replay(row, token):
        journal.mark_needs_review(op_id, owner_token=token, observed_error="residual content: ['a']")
        return DRIFTED, {"observed_error": "residual content: ['a']"}

    res = ops.complete_erasure(journal, _handlers(subjects, replay=replay), op_id, by="me", apply=True)
    assert res["ok"] is False and res["refused"]
    assert res["outcome"] == DRIFTED
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"


def test_stale_is_not_ok(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])
    res = ops.complete_erasure(
        journal,
        _handlers(subjects, replay=lambda r, t: (STALE, {"observed_error": "moved"})),
        op_id,
        by="me",
        apply=True,
    )
    assert res["ok"] is False and res["outcome"] == STALE


# ------------------------------------------------------------------ clean process death after reopen


def test_clean_process_death_after_reopen_is_live_then_claimable(journal):
    """Reopen, then nothing: the row is LIVE_OWNER while fresh and ABANDONED once expired+attested.

    The re-open stamps the operator's token, which this process minted, so the row is this
    process's own claim: ``claim_abandoned_operation`` refuses it by design (a reconciler that
    finds its own live claim renews rather than re-takes it). The claimable shape is the one a
    DIFFERENT process's re-open leaves behind, so the row is re-stamped with a foreign token.
    """
    op_id = _quarantined_erasure(journal)
    token = oo.new_claim_token()
    assert journal.reopen_quarantined_erasure(op_id, owner_token=token, operator="me") is True
    row = _row(journal, op_id)
    assert oo.classify_ownership(row) == oo.LIVE_OWNER

    _expire(journal, op_id)
    assert journal.attest_owner_death(op_id, attested_by="me", expected_owner_token=token) is True
    assert oo.classify_ownership(_row(journal, op_id)) == oo.ABANDONED
    assert journal.claim_abandoned_operation(op_id, owner_token=oo.new_claim_token()) is False, (
        "a row this process still claims is not abandoned"
    )

    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "UPDATE graph_operations SET owner_token = ?, owner_death_attested_for_token = ? "
            "WHERE op_id = ?",
            (_REMOTE, _REMOTE, op_id),
        )
        conn.commit()
    assert journal.claim_abandoned_operation(op_id, owner_token=oo.new_claim_token()) is True


# ------------------------------------------------------------------ CLI wiring


def test_cli_lists_complete_erasure():
    from menhir.cli import app

    out = CliRunner().invoke(app, ["saga", "--help"]).output
    assert "complete-erasure" in out


# ------------------------------------------------------------------ real coordinator, fake graph


def _attempt_surface(fence) -> None:
    from tests.test_erasure_graph_step_record import _attempt_surface as surface

    surface(fence)


class FakeAdapter:
    """Minimal graph stand-in for the real coordinator. Records what erasure asked it to destroy."""

    def __init__(self, *, members=None) -> None:
        self.members = members or []
        self.deleted_nodes: list[str] = []
        self.deleted_namespaces: list[str] = []
        self.events: list[str] = []

    def node_exists(self, node_uuid: str) -> bool:
        return True

    def delete_memory(self, node_uuid: str) -> bool:
        self.events.append(f"delete_memory:{node_uuid}")
        self.deleted_nodes.append(node_uuid)
        return True

    def capture_namespace_uuids(self, group_id: str, *, namespace: str | None = None):
        return list(self.members)

    def live_node_uuids(self, uuids):
        return set()

    def namespace_reserved_episode_uuids(self, group_id: str, *, namespace: str | None = None):
        return []

    def capture_namespace_members(self, group_id: str, *, namespace: str | None = None):
        return NamespaceMembers(frozenset(self.members), frozenset(), 0)

    def delete_namespace(self, group_id: str, *, namespace: str | None = None, attempt=None) -> int:
        self.events.append(f"delete_namespace:{group_id}")
        self.deleted_namespaces.append(group_id)
        return len(self.members)


class _RaisingOnceStore(ErasureSubjectStore):
    """Raises ``database is locked`` on ONE unpurged read, then delegates."""

    def __init__(self, *, db_path, raise_on_unpurged_call: int) -> None:
        super().__init__(db_path=db_path)
        self._remaining = raise_on_unpurged_call
        self.raised = False

    def fetch_subjects(self, op_id, *, subject_type=None, unpurged_only=False):
        if unpurged_only and not self.raised:
            self._remaining -= 1
            if self._remaining <= 0:
                self.raised = True
                raise sqlite3.OperationalError("database is locked")
        return super().fetch_subjects(
            op_id, subject_type=subject_type, unpurged_only=unpurged_only
        )


def _real_coordinator(db, adapter, subjects) -> ErasureCoordinator:
    McpTelemetryStore(db_path=db)._ensure_ready()
    return ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=subjects,
    )


def _namespace_erasure_prepared(db, namespace="ns-1", op_id="quarantined-ns") -> str:
    """A PREPARED namespace erase with its durable subject inventory recorded."""
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        GraphOperationsJournal(db_path=db).prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json=json.dumps({"namespace": namespace, "member_count": 1, "targets": []}),
            target_key=f"erasure:namespace:{namespace}",
            op_id=op_id,
            conn=conn,
        )
        ErasureSubjectStore(db_path=db).record_subjects(
            op_id, [("NAMESPACE", namespace), ("NODE_UUID", "m-1")], conn=conn
        )
        conn.commit()
    return op_id


def _memory_erasure_prepared(db, subjects, op_id="quarantined-mem") -> str:
    """A PREPARED memory erase with its durable subject inventory recorded."""
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        GraphOperationsJournal(db_path=db).prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json=json.dumps({"targets": ["m-1"]}),
            target_uuid="m-1",
            op_id=op_id,
            conn=conn,
        )
        subjects.record_subjects(op_id, [("NODE_UUID", "m-1")], conn=conn)
        conn.commit()
    return op_id


def test_real_coordinator_namespace_erasure_completes_and_frees_the_fence(tmp_path):
    """A namespace erase quarantined by a transient read seals, deletes, purges and commits.

    The fence must be released only AFTER the graph delete, and a fresh erase of the namespace must
    then be PREPARABLE.
    """
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])
    adapter.backend = Mock()
    fence = Mock(spec=ErasureFenceRepository)
    adapter.backend.erasure_fence.return_value = fence
    _attempt_surface(fence)
    fence.sealed_closure_uuids.return_value = set()
    fence.rederive_flagged_uuids.return_value = set()
    fence.seal_namespace.return_value = SealResult(namespace_keys=["ns-1"], sealed_epoch=5)
    subjects = _RaisingOnceStore(db_path=db, raise_on_unpurged_call=1)
    coord = _real_coordinator(db, adapter, subjects)

    op_id = _namespace_erasure_prepared(db)
    journal = coord.journal
    # The op is quarantined FOR REAL: the first replay read raises, so replay quarantines the row.
    outcome, diag = coord.replay_prepared_row(
        journal.get(op_id), owner_token=oo.process_owner_token()
    )
    assert outcome == DRIFTED and "unreadable" in diag["observed_error"]
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"

    # Record the order of graph delete vs fence release in ONE list.
    events: list[str] = []

    def record_delete(group_id, *, namespace=None, attempt=None):
        events.append(f"delete_namespace:{group_id}")
        adapter.deleted_namespaces.append(group_id)
        return 1

    adapter.delete_namespace = record_delete
    fence.release.side_effect = lambda op: events.append(f"release:{op}")

    handlers = {"EXPLICIT_ERASURE": coord}
    # The graph step was never recorded (crashed before it), so finishing needs --include-newer.
    res = ops.complete_erasure(
        journal, handlers, op_id, by="alice", apply=True, include_newer=True
    )

    assert res["ok"] and res["outcome"] in (ops.REPLAYED, ops.SKIPPED)
    assert adapter.deleted_namespaces == ["ns-1"]
    assert _row(journal, op_id)["state"] == "COMMITTED"
    assert coord.subjects.count_unpurged(op_id) == 0
    # The fence is released only after the graph delete.
    assert events == ["delete_namespace:ns-1", f"release:{op_id}"]

    # A new erase of that namespace can then be prepared (the fence is not wedged).
    new_op = journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"namespace": "ns-1", "member_count": 1, "targets": []}),
        target_key="erasure:namespace:ns-1",
        owner_token=oo.new_claim_token(),
    )
    assert _row(journal, new_op)["state"] == "PREPARED"


def test_real_coordinator_memory_erasure_completes(tmp_path):
    """The same for a memory (uuid) erase: delete the node, purge the sidecar, commit."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter()
    adapter.backend = Mock()
    fence = Mock(spec=ErasureFenceRepository)
    adapter.backend.erasure_fence.return_value = fence
    _attempt_surface(fence)
    fence.sealed_closure_uuids.return_value = set()
    fence.rederive_flagged_uuids.return_value = set()
    fence.read_purge_receipt.return_value = (set(), set())
    fence.seal_memory.return_value = SealResult(closure_uuids=["m-1"])
    subjects = _RaisingOnceStore(db_path=db, raise_on_unpurged_call=1)
    coord = _real_coordinator(db, adapter, subjects)

    op_id = _memory_erasure_prepared(db, subjects)
    # The op is quarantined FOR REAL by the raising replay read.
    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token()
    )
    assert outcome == DRIFTED and "unreadable" in diag["observed_error"]
    assert _row(coord.journal, op_id)["state"] == "NEEDS_REVIEW"

    res = ops.complete_erasure(coord.journal, {"EXPLICIT_ERASURE": coord}, op_id, by="alice", apply=True)
    assert res["ok"] and res["outcome"] in (ops.REPLAYED, ops.SKIPPED)
    assert adapter.deleted_nodes == ["m-1"]
    assert _row(coord.journal, op_id)["state"] == "COMMITTED"
    assert coord.subjects.count_unpurged(op_id) == 0


# ------------------------------------------------------------------ include-newer and the graph step


def _status_handler(subjects, *, status, without_record, **kwargs):
    """A fake handler whose graph-step status and namespace-without-record answers are fixed."""
    return FakeHandler(
        subjects,
        graph_step_status=lambda _op: status,
        namespace_without_record=lambda _op: without_record,
        **kwargs,
    )


def test_dry_run_reports_graph_step_and_unrecorded_members_with_warning(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NAMESPACE", "ns-1")])
    handler = _status_handler(subjects, status=(False, 3), without_record=True)
    res = ops.complete_erasure(journal, {"EXPLICIT_ERASURE": handler}, op_id, by="me")
    assert res["ok"] and res["applied"] is False
    assert res["graph_step_finished"] is False
    assert res["unrecorded_members"] == 3
    assert "3" in res["warning"] and "--include-newer" in res["warning"]
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"


def test_dry_run_warns_on_namespace_without_record_even_when_zero_members(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NAMESPACE", "ns-1")])
    handler = _status_handler(subjects, status=(False, 0), without_record=True)
    res = ops.complete_erasure(journal, {"EXPLICIT_ERASURE": handler}, op_id, by="me")
    assert res["unrecorded_members"] == 0
    assert "graph step is not recorded" in res["warning"]


def test_dry_run_has_no_warning_for_a_recorded_row(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])
    handler = _status_handler(subjects, status=(True, 0), without_record=False)
    res = ops.complete_erasure(journal, {"EXPLICIT_ERASURE": handler}, op_id, by="me")
    assert res["graph_step_finished"] is True
    assert res["unrecorded_members"] == 0
    assert "warning" not in res


def test_handler_without_status_reports_none_and_no_warning(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])
    handler = BareHandler(subjects)
    res = ops.complete_erasure(journal, {"EXPLICIT_ERASURE": handler}, op_id, by="me")
    assert res["ok"] and res["graph_step_finished"] is None and res["unrecorded_members"] is None
    assert "warning" not in res


def test_dry_run_warns_when_membership_is_unreadable(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NAMESPACE", "ns-1")])
    handler = _status_handler(subjects, status=(False, None), without_record=True)
    res = ops.complete_erasure(journal, {"EXPLICIT_ERASURE": handler}, op_id, by="me")
    assert "--apply will refuse" in res["warning"]


def test_status_raising_is_a_clean_refusal_without_exception_text(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NAMESPACE", "ns-1")])
    handler = _status_handler(subjects, status=(False, 0), without_record=True)

    def boom(_op):
        raise ValueError("SECRET TEXT")

    handler.namespace_graph_step_status = boom
    for apply in (False, True):
        res = ops.complete_erasure(
            journal, {"EXPLICIT_ERASURE": handler}, op_id, by="me", apply=apply
        )
        assert res["refused"] and "ValueError" in res["reason"]
        assert "SECRET" not in str(res)
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"


def test_member_warning_agrees_in_number():
    one = ops._member_warning(1, namespace_without_record=False)
    two = ops._member_warning(2, namespace_without_record=False)
    assert "1 memory in the namespace is not in" in one
    assert "2 memories in the namespace are not in" in two

def test_apply_refuses_namespace_without_record_without_the_flag(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NAMESPACE", "ns-1")])
    handler = _status_handler(subjects, status=(False, 2), without_record=True)
    res = ops.complete_erasure(journal, {"EXPLICIT_ERASURE": handler}, op_id, by="me", apply=True)
    assert res["refused"]
    assert "older version or stopped before its delete was recorded" in res["reason"]
    assert "--include-newer" in res["reason"] and "2" in res["reason"]
    # Refused BEFORE the reopen: the row is untouched and no replay ran.
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"
    assert handler.replay_calls == 0


def test_apply_allows_namespace_without_record_with_the_flag(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NAMESPACE", "ns-1")])
    handler = _status_handler(subjects, status=(False, 2), without_record=True)
    res = ops.complete_erasure(
        journal, {"EXPLICIT_ERASURE": handler}, op_id, by="me", apply=True, include_newer=True
    )
    assert res["ok"] and handler.replay_calls == 1


def test_apply_refuses_unreadable_membership_even_with_the_flag(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NAMESPACE", "ns-1")])
    handler = _status_handler(subjects, status=(False, None), without_record=True)
    res = ops.complete_erasure(
        journal, {"EXPLICIT_ERASURE": handler}, op_id, by="me", apply=True, include_newer=True
    )
    assert res["refused"]
    assert "membership could not be read" in res["reason"]
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"
    assert handler.replay_calls == 0


def test_apply_recorded_row_needs_no_flag(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])
    handler = _status_handler(subjects, status=(True, 0), without_record=False)
    res = ops.complete_erasure(journal, {"EXPLICIT_ERASURE": handler}, op_id, by="me", apply=True)
    assert res["ok"] and handler.replay_calls == 1


def test_apply_allows_memory_row_with_zero_members(journal, subjects):
    """A recorded memory row reports (False, 0) and is never refused for membership."""
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])
    handler = _status_handler(subjects, status=(False, 0), without_record=False)
    res = ops.complete_erasure(journal, {"EXPLICIT_ERASURE": handler}, op_id, by="me", apply=True)
    assert res["ok"]


def test_incomplete_replay_is_not_ok_and_row_is_closed(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])

    def replay(row, token):
        journal.mark_committed(op_id, owner_token=token, after_graph_work=False)
        return ops.REPLAYED, {"incomplete_reasons": ["twin_missing"], "reason": "graph_deleted"}

    res = ops.complete_erasure(
        journal, _handlers(subjects, replay=replay), op_id, by="me", apply=True
    )
    assert res["ok"] is False
    assert res["row_closed"] is True and res["complete"] is False
    assert res["incomplete_reasons"] == ["twin_missing"]
    assert res["statement"] == "the row is closed but some text may remain"
    assert _row(journal, op_id)["state"] == "COMMITTED"


def test_erased_incomplete_reason_is_not_ok_even_without_reasons_list(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])

    def replay(row, token):
        return ops.REPLAYED, {"reason": "erased_incomplete"}

    res = ops.complete_erasure(
        journal, _handlers(subjects, replay=replay), op_id, by="me", apply=True
    )
    assert res["ok"] is False and res["row_closed"] is True and res["complete"] is False


def test_complete_replay_is_ok_and_complete(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])
    res = ops.complete_erasure(journal, _handlers(subjects), op_id, by="me", apply=True)
    assert res["ok"] is True and res["complete"] is True


def test_keyboard_interrupt_moves_row_to_needs_review_and_reraises(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])

    def replay(row, token):
        raise KeyboardInterrupt("ctrl-c")

    with pytest.raises(KeyboardInterrupt):
        ops.complete_erasure(journal, _handlers(subjects, replay=replay), op_id, by="me", apply=True)
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"


def test_keyboard_interrupt_still_reraises_when_the_row_cannot_be_requarantined(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])

    def replay(row, token):
        raise KeyboardInterrupt("ctrl-c")

    journal.mark_needs_review = _always_raises  # type: ignore[assignment]
    with pytest.raises(KeyboardInterrupt):
        ops.complete_erasure(journal, _handlers(subjects, replay=replay), op_id, by="me", apply=True)
    assert _row(journal, op_id)["state"] == "PREPARED"

def test_last_error_does_not_name_the_operator(journal, subjects):
    op_id = _quarantined_erasure(journal)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])

    def replay(row, token):
        raise RuntimeError("boom")

    res = ops.complete_erasure(
        journal, _handlers(subjects, replay=replay), op_id, by="secret-operator", apply=True
    )
    assert res["refused"]
    assert "secret-operator" not in res["reason"]
    assert "secret-operator" not in _row(journal, op_id)["last_error"]


# ------------------------------------------------------------------ clear_needs_review tightening for erasures
#
# The operator escape refuses the terminal targets that would drop a quarantined erasure: FAILED
# (already), REVERSED, and COMMITTED unless the row carries a VALID graph-step record. The record
# is judged by parse_graph_step_record -- the same function the replay uses -- and read inside the
# same transaction as the state write.


def _set_graph_step(journal, op_id, raw: str) -> None:
    """Write the raw ``erasure_graph_step`` column directly (a NEEDS_REVIEW row cannot journal it)."""
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "UPDATE graph_operations SET erasure_graph_step = ? WHERE op_id = ?", (raw, op_id)
        )
        conn.commit()


def _valid_record_json() -> str:
    """A record that parse_graph_step_record accepts: all fields present and well-typed."""
    return json.dumps(
        {
            "finished_at": "2026-01-01T00:00:00+00:00",
            "graph_deleted": 3,
            "incomplete_reasons": ["twin_missing"],
            "bounds": {"ids": {"merge_audit": 4}, "sealed_epoch": 7},
        }
    )


def test_clear_needs_review_refuses_committed_for_erasure_without_record(journal):
    op_id = _quarantined_erasure(journal)
    assert _row(journal, op_id)["erasure_graph_step"] is None
    with pytest.raises(GraphOperationError) as exc:
        journal.clear_needs_review(op_id, to_state="COMMITTED", operator="alice")
    assert "menhir saga complete-erasure" in str(exc.value)
    # Refused means unchanged: still quarantined, and never a terminal state that releases the fence.
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"


def test_erasure_without_record_keeps_fence_through_orphan_sweep(journal, caplog):
    """After the refusal, the orphan sweep still keeps the erasing op's fence hold."""
    import logging

    from menhir.infrastructure import erasure_fence as ef

    op_id = _quarantined_erasure(journal)
    with pytest.raises(GraphOperationError):
        journal.clear_needs_review(op_id, to_state="COMMITTED", operator="alice")

    store = _FakeFenceStore(op_id)
    with caplog.at_level(logging.WARNING, logger=ef.logger.name):
        with patch.object(ef, "release_memory", return_value=["ns-1"]) as release:
            released = ef.release_orphaned_erasing_ops(store, journal, absent_grace_s=0)
    assert released == []
    release.assert_not_called()
    assert any("menhir saga complete-erasure" in r.getMessage() for r in caplog.records)


class _FakeFenceStore:
    """One FalkorDB fence holding a single erasing op id, per the sweep's query shape."""

    def __init__(self, op_id):
        self.op_id = op_id

    def execute(self, query, params=None, **kwargs):
        if "erasing_ops" in query and "RETURN DISTINCT op" in query:
            return [{"op": self.op_id}]
        return []


@pytest.mark.parametrize(
    "raw",
    [
        "{not json",
        json.dumps({"finished_at": "2026-01-01T00:00:00+00:00"}),  # no bounds
        json.dumps(
            {
                "finished_at": "2026-01-01T00:00:00+00:00",
                "graph_deleted": 1,
                "incomplete_reasons": [],
                "bounds": {"ids": {"merge_audit": -1}, "sealed_epoch": 0},  # bad bound
            }
        ),
    ],
    ids=["bad_json", "no_bounds", "bad_bound"],
)
def test_clear_needs_review_refuses_committed_for_invalid_record(journal, raw):
    op_id = _quarantined_erasure(journal)
    _set_graph_step(journal, op_id, raw)
    with pytest.raises(GraphOperationError) as exc:
        journal.clear_needs_review(op_id, to_state="COMMITTED", operator="alice")
    assert "menhir saga complete-erasure" in str(exc.value)
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"


def test_clear_needs_review_allows_committed_with_valid_record(journal):
    op_id = _quarantined_erasure(journal)
    _set_graph_step(journal, op_id, _valid_record_json())
    journal.clear_needs_review(op_id, to_state="COMMITTED", operator="alice")
    assert _row(journal, op_id)["state"] == "COMMITTED"


def test_clear_needs_review_refuses_reversed_for_erasure(journal):
    op_id = _quarantined_erasure(journal)
    with pytest.raises(GraphOperationError) as exc:
        journal.clear_needs_review(op_id, to_state="REVERSED", operator="alice")
    assert "menhir saga complete-erasure" in str(exc.value)
    assert _row(journal, op_id)["state"] == "NEEDS_REVIEW"


def test_clear_needs_review_allows_committed_for_non_erasure(journal):
    op_id = journal.prepare(
        operation_kind="ENTITY_MERGE",
        request_json=json.dumps({"survivor_uuid": "s", "absorbed_uuid": "a"}),
        target_key="s|a",
        owner_token=_REMOTE,
        erasure_watermark=journal.read_erasure_watermark(),
    )
    journal.mark_needs_review(op_id, owner_token=_REMOTE, observed_error="x")
    journal.clear_needs_review(op_id, to_state="COMMITTED", operator="alice")
    assert _row(journal, op_id)["state"] == "COMMITTED"


def test_reopen_erasure_refused_when_another_op_holds_second_lock(journal):
    """Two participants, a foreign holder on the second: refuse AND leave no lock row for the first."""
    op_id = _quarantined_erasure(journal, targets=("a", "b"))
    before = _row(journal, op_id)
    # Drop this row's own locks, then let another op hold "b": "a" is free, so the loop inserts
    # a lock for "a" before it reaches "b" and must roll that back.
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute("DELETE FROM graph_operation_locks WHERE op_id = ?", (op_id,))
        conn.execute(
            "INSERT INTO graph_operation_locks (entity_uuid, op_id, operation_kind, created_at) "
            "VALUES (?, ?, ?, ?)",
            ("b", "other-op", "EXPLICIT_ERASURE", oo.utc_now_iso()),
        )
        conn.commit()
    assert (
        journal.reopen_quarantined_erasure(op_id, owner_token=oo.new_claim_token(), operator="me")
        is False
    )
    assert _row(journal, op_id) == before
    with sqlite3.connect(journal.db_path) as conn:
        held = {
            r[0]
            for r in conn.execute(
                "SELECT entity_uuid FROM graph_operation_locks WHERE op_id = ?", (op_id,)
            )
        }
    assert held == set(), "the rollback must not keep the lock inserted for the first participant"


def test_reopen_clears_all_three_death_attestation_columns(journal):
    op_id = _quarantined_erasure(journal)
    # A real death attestation left on the row: the re-open must clear all three columns.
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "UPDATE graph_operations SET owner_death_attested_by = ?, owner_death_attested_at = ?, "
            "owner_death_attested_for_token = ? WHERE op_id = ?",
            ("operator-x", oo.utc_now_iso(), _REMOTE, op_id),
        )
        conn.commit()
    assert journal.reopen_quarantined_erasure(
        op_id, owner_token=oo.new_claim_token(), operator="me"
    ) is True
    row = _row(journal, op_id)
    assert row["owner_death_attested_by"] is None
    assert row["owner_death_attested_at"] is None
    assert row["owner_death_attested_for_token"] is None


def test_two_threads_reopen_yields_exactly_one_true_and_one_claim(journal):
    """Concurrent re-opens of the same NEEDS_REVIEW row: one True, one claim row, one lock set."""
    import threading

    op_id = _quarantined_erasure(journal, targets=("a",))
    results: list[bool] = []
    barrier = threading.Barrier(2)

    def racer(name: str) -> None:
        barrier.wait()
        results.append(
            journal.reopen_quarantined_erasure(op_id, owner_token=oo.new_claim_token(), operator=name)
        )

    threads = [threading.Thread(target=racer, args=(n,)) for n in ("alice", "bob")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results) == [False, True]
    assert _row(journal, op_id)["state"] == "PREPARED"
    operator_claims = [c for c in _claims(journal, op_id) if c["claim_kind"].startswith("operator:")]
    assert len(operator_claims) == 1
