"""An erase reports every reason it is incomplete and keeps no exception text (ADR 0028 decision 6).

Real journal and subject store under ``tmp_path`` with the real coordinator over a fake graph.
Exception text is checked with a marker string: it must reach no log record, journal column or
returned value. The propagated exception itself keeps it.
"""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_fence import SealResult
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_graph_step import RECORD_INVALID_REASON
from menhir.infrastructure.graph_operations_model import GraphOperationError
from menhir.infrastructure.graph_operations_transitions import StaleTransitionError
from menhir.services.erasure_coordinator import (
    ERASED,
    ERASED_INCOMPLETE,
    NOTHING_TO_ERASE,
    PREPARE_FAILED,
    _clear_own_error,
)
from menhir.services.saga_reconcile_dispatcher import SagaReconcileDispatcher
from menhir.services.saga_reconcile_dispatcher_run import ReconcileRun
from menhir.services.saga_reconcile_outcomes import (
    FAILED,
    REPLAYED,
    SKIPPED,
    STALE,
    WOULD_NEEDS_REVIEW,
)
from tests.test_erasure_graph_step_record import (
    DAMAGED,
    _complete,
    _damaged_namespace_erase,
    _fence,
    _graph_step,
    _killed_after_purge,
)
from tests.test_erasure_journal_snapshots import FakeAdapter as MemoryAdapter
from tests.test_erasure_journal_snapshots import _coordinator
from tests.test_namespace_isolation import _backend_with_adapter
from tests.test_saga_complete_erasure import (
    FakeAdapter,
    _memory_erasure_prepared,
    _real_coordinator,
    _row,
    _set_graph_step,
)

pytestmark = [pytest.mark.unit]

MARKER = "MARKER-ERASED-CONTENT"
_MODULE = "menhir.services.erasure_coordinator"
_DROP = "menhir.infrastructure.graphiti_observation_store.drop_purged"


def _boom(*_a, **_k):
    raise RuntimeError(MARKER)


def _journal_dump(db) -> str:
    with sqlite3.connect(db) as conn:
        return repr(conn.execute("SELECT * FROM graph_operations").fetchall())


def _assert_no_marker(caplog, db, *returned) -> None:
    assert MARKER not in caplog.text  # includes formatted tracebacks
    assert not [r for r in caplog.records if MARKER in r.getMessage()]
    assert MARKER not in _journal_dump(db)
    assert MARKER not in repr(returned)


def _only_op(db) -> str:
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT op_id FROM graph_operations").fetchone()[0]


# ------------------------------------------------------------------ reasons on a first attempt


def _twin_missing(adapter):
    adapter.erasure_derived_preview = lambda *_a, **_k: {"twin_missing": True}


def _unknown_provenance(adapter):
    adapter.delete_memory_detailed = lambda *_a, **_k: {
        "touched": False,
        "derived_unknown_provenance": 1,
    }


def _unscrubbed(adapter):
    adapter.scrub_merge_audit_for_episodes = lambda *_a, **_k: {"merge_audits_unscrubbed": 1}


@pytest.mark.parametrize(
    ("arrange", "reason"),
    [
        (_twin_missing, "twin_missing"),
        (_unknown_provenance, "unknown_provenance"),
        (_unscrubbed, "merge_audits_unscrubbed"),
    ],
)
def test_graph_work_reasons_are_reported_when_nothing_was_deleted(tmp_path, arrange, reason):
    adapter = MemoryAdapter(present=False)
    arrange(adapter)

    out = _coordinator(tmp_path, adapter).erase_memory("n-1")

    assert out["graph_deleted"] == 0 and not sum(out["purged"].values())
    assert out["reason"] == ERASED_INCOMPLETE
    assert out["incomplete_reasons"] == [reason]


@pytest.mark.parametrize("present", [True, False], ids=["erased", "no-op"])
@pytest.mark.parametrize(
    ("target", "reason"),
    [
        (f"{_MODULE}.count_unaddressable_content", "unaddressable_census_failed"),
        (_DROP, "observation_drop_failed"),
    ],
)
def test_sidecar_wide_checks_do_not_make_a_true_noop_incomplete(
    tmp_path, present, target, reason
):
    coord = _coordinator(tmp_path, MemoryAdapter(present=present))

    with patch(target, side_effect=_boom):
        out = coord.erase_memory("n-1")

    if present:
        assert out["reason"] == ERASED_INCOMPLETE and reason in out["incomplete_reasons"]
    else:
        assert out["reason"] == NOTHING_TO_ERASE and "incomplete_reasons" not in out


def test_a_replay_that_skips_the_purge_reports_a_failed_observation_drop(tmp_path):
    coord, op_id = _killed_after_purge(tmp_path)

    with patch(_DROP, side_effect=_boom):
        outcome, diag = coord.replay_prepared_row(
            coord.journal.get(op_id), owner_token=oo.process_owner_token()
        )

    assert outcome == SKIPPED
    assert "observation_drop_failed" in diag["incomplete_reasons"]


def test_a_replay_that_finds_nothing_reports_a_failed_observation_drop(tmp_path):
    """No graph or recorded reason exists here, so only ``release_fence`` opens the gate."""
    coord = _coordinator(tmp_path, MemoryAdapter(present=False))
    op_id = _memory_erasure_prepared(coord.journal.db_path, coord.subjects)

    with patch(_DROP, side_effect=_boom):
        outcome, diag = coord.replay_prepared_row(
            coord.journal.get(op_id), owner_token=oo.process_owner_token()
        )

    assert outcome == REPLAYED and diag["reason"] == ERASED_INCOMPLETE
    assert diag["incomplete_reasons"] == ["observation_drop_failed"]


def test_an_incomplete_noop_lists_failed_sidecar_checks_too(tmp_path):
    adapter = MemoryAdapter(present=False)
    _unscrubbed(adapter)

    with patch(_DROP, side_effect=_boom):
        out = _coordinator(tmp_path, adapter).erase_memory("n-1")

    assert out["graph_deleted"] == 0 and not sum(out["purged"].values())
    assert out["incomplete_reasons"] == ["merge_audits_unscrubbed", "observation_drop_failed"]


def test_damaged_record_after_a_finished_purge_still_closes_with_its_reason(tmp_path):
    """The checks after the purge must not let the damaged record escape as an exception."""
    coord, op_id = _killed_after_purge(tmp_path, by_operator=True)
    _set_graph_step(coord.journal, op_id, DAMAGED["bad_json"])

    res = _complete(coord, op_id, apply=True, include_newer=True)

    assert res["outcome"] == SKIPPED and res["complete"] is False
    assert RECORD_INVALID_REASON in res["incomplete_reasons"]
    assert _row(coord.journal, op_id)["state"] == "COMMITTED"


# ------------------------------------------------------------------ no exception text


def test_prepare_failure_keeps_only_the_type(tmp_path, caplog):
    coord = _coordinator(tmp_path)

    with patch.object(coord.journal, "prepare", side_effect=_boom):
        out = coord.erase_memory("n-1")

    assert out["reason"] == PREPARE_FAILED
    assert out["diagnostics"] == {"error": "RuntimeError"}
    _assert_no_marker(caplog, coord.journal.db_path, out)


def test_purge_failure_stores_only_the_type_and_still_raises_the_original(tmp_path, caplog):
    coord = _coordinator(tmp_path)
    error = RuntimeError(MARKER)

    with patch(f"{_MODULE}.purge_content", side_effect=error), pytest.raises(RuntimeError) as got:
        coord.erase_memory("n-1")

    assert got.value is error and str(got.value) == MARKER
    db = coord.journal.db_path
    assert _row(coord.journal, _only_op(db))["last_error"] == "RuntimeError"
    _assert_no_marker(caplog, db)


@pytest.mark.parametrize("target", [f"{_MODULE}.count_unaddressable_content", _DROP])
def test_checks_after_the_purge_log_only_the_type(tmp_path, caplog, target):
    coord = _coordinator(tmp_path)

    with patch(target, side_effect=_boom):
        out = coord.erase_memory("n-1")

    assert "RuntimeError" in caplog.text
    _assert_no_marker(caplog, coord.journal.db_path, out)


def test_wal_checkpoint_failure_logs_only_the_type(tmp_path, caplog):
    coord = _coordinator(tmp_path)

    with patch.object(coord, "_connect", side_effect=_boom):
        assert coord._checkpoint_wal("op-1") is False

    assert "RuntimeError" in caplog.text
    _assert_no_marker(caplog, coord.journal.db_path)


def test_fence_release_failure_logs_only_the_type(tmp_path, caplog):
    db = tmp_path / "t.db"
    adapter = FakeAdapter()
    fence = _fence(adapter)
    fence.seal_memory.return_value = SealResult(closure_uuids=[])
    fence.read_purge_receipt_nodes.return_value = []
    fence.release_attempt.side_effect = _boom
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))

    out = coord.erase_memory("m-1")

    assert "fence_release_failed" in out["incomplete_reasons"]
    assert "RuntimeError" in caplog.text
    _assert_no_marker(caplog, db, out)


def test_orphan_release_failure_logs_only_the_type(tmp_path, caplog):
    db = tmp_path / "t.db"
    adapter = FakeAdapter()
    _fence(adapter).seal_memory.return_value = SealResult(closure_uuids=[])
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _memory_erasure_prepared(db, coord.subjects)

    with patch.object(coord, "release_orphaned_erasing_ops", side_effect=_boom):
        result = coord.replay_prepared_row(
            coord.journal.get(op_id), owner_token=oo.process_owner_token()
        )

    assert result[0] == REPLAYED
    assert "orphaned erasing-op release failed: RuntimeError" in caplog.text
    _assert_no_marker(caplog, db, result)


# ------------------------------------------------------------------ dispatcher


def _dispatcher(kind: str, error: Exception) -> SagaReconcileDispatcher:
    handler = Mock()
    handler.replay_prepared_row.side_effect = error
    handler.classify_prepared_row.side_effect = error
    return SagaReconcileDispatcher(journal=Mock(), handlers={kind: handler})


def _replay_and_classify(kind: str, error: Exception):
    dispatcher = _dispatcher(kind, error)
    with patch.object(oo, "classify_ownership", return_value=oo.ABANDONED):
        replayed = dispatcher._replay_one({}, op_id="op-1", kind=kind)
        classified = dispatcher._classify({}, kind)
    return replayed, classified


@pytest.mark.parametrize(
    ("error", "outcome"),
    [(RuntimeError(MARKER), FAILED), (StaleTransitionError(MARKER), STALE)],
)
def test_dispatcher_keeps_only_the_type_for_an_erase(caplog, error, outcome):
    replayed, classified = _replay_and_classify("EXPLICIT_ERASURE", error)

    assert replayed[0] == outcome and type(error).__name__ in replayed[1]["observed_error"]
    assert classified[0] == WOULD_NEEDS_REVIEW
    assert type(error).__name__ in classified[1]["observed_error"]
    assert MARKER not in caplog.text
    assert MARKER not in repr((replayed, classified))


@pytest.mark.parametrize(
    "error", [RuntimeError(MARKER), StaleTransitionError(MARKER)], ids=["raised", "stale"]
)
def test_dispatcher_keeps_the_text_for_other_kinds(caplog, error):
    replayed, classified = _replay_and_classify("ENTITY_MERGE", error)

    assert MARKER in replayed[1]["observed_error"]
    assert MARKER in classified[1]["observed_error"]
    assert MARKER in caplog.text


def test_run_report_shows_incomplete_reasons_without_changing_readiness():
    run = ReconcileRun(run_id="r", dry_run=False)
    SagaReconcileDispatcher._record(
        run,
        op_id="op-1",
        kind="EXPLICIT_ERASURE",
        outcome=REPLAYED,
        diagnostics={"incomplete_reasons": ["twin_missing"]},
    )
    run.counts = {REPLAYED: 1}
    SagaReconcileDispatcher(journal=Mock(), handlers={})._assess_live_readiness(run)

    assert run.as_dict()["outcomes"][0]["incomplete_reasons"] == ["twin_missing"]
    assert run.write_ready is True and run.blocking_reasons == []


# ------------------------------------------------------------------ delete_namespace response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "codes"), [(ERASED, []), (ERASED_INCOMPLETE, ["bounds_incomplete"])]
)
async def test_delete_namespace_returns_the_reason_codes(reason, codes):
    backend, _adapter = _backend_with_adapter(delete_count=3, node_count=3)
    outcome = {"reason": reason, "graph_deleted": 3, "purged": {}}
    if codes:
        outcome["incomplete_reasons"] = codes
    erasure = SimpleNamespace(erase_namespace=MagicMock(return_value=outcome))

    with patch.object(backend, "_erasure", return_value=erasure):
        result = await backend.delete_namespace("alpha")

    assert result["incomplete_reasons"] == codes
    assert result["complete"] is (not codes)


@pytest.mark.asyncio
async def test_delete_namespace_tool_passes_the_reason_codes_through():
    from menhir.mcp.tools.ops.delete_namespace import DeleteNamespaceTool

    async def delete_namespace(*_a, **_k):
        return {"incomplete_reasons": ["bounds_incomplete"]}

    tool = DeleteNamespaceTool()
    with patch.object(
        tool, "get_backend", return_value=SimpleNamespace(delete_namespace=delete_namespace)
    ):
        rendered = await tool.endpoint("alpha")

    assert json.loads(rendered)["incomplete_reasons"] == ["bounds_incomplete"]


# ------------------------------------------------------------------ reopen


def test_reopen_refuses_an_unreadable_quarantining_token_without_quoting_it(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    journal._ensure_ready()
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": []}),
        target_key="erase|op-1",
        op_id="op-1",
        owner_token="inst:other-host:1:nonce",
    )
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "UPDATE graph_operations SET state = 'NEEDS_REVIEW', "
            "resolved_by_token = CAST(? AS TEXT)",
            (MARKER.encode() + b"\xff",),
        )

    def _snapshot():
        with sqlite3.connect(journal.db_path) as conn:
            conn.text_factory = bytes
            return conn.execute("SELECT * FROM graph_operations").fetchall()

    before = _snapshot()
    with pytest.raises(GraphOperationError) as got:
        journal.reopen_quarantined_erasure("op-1", owner_token="inst:h:2:new", operator="op")

    assert MARKER not in str(got.value)
    assert _snapshot() == before


@pytest.mark.parametrize("column", ["request_json", "owner_token"])
def test_reopen_refuses_other_unreadable_columns_without_quoting_them(tmp_path, column):
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    journal._ensure_ready()
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": []}),
        target_key="erase|op-1",
        op_id="op-1",
        owner_token="inst:other-host:1:nonce",
    )
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            f"UPDATE graph_operations SET state = 'NEEDS_REVIEW', {column} = CAST(? AS TEXT)",
            (MARKER.encode() + b"\xff",),
        )

    with pytest.raises(GraphOperationError) as got:
        journal.reopen_quarantined_erasure("op-1", owner_token="inst:h:2:new", operator="op")

    assert f"column '{column}'" in str(got.value) and MARKER not in str(got.value)
    with sqlite3.connect(journal.db_path) as conn:
        assert conn.execute("SELECT state FROM graph_operations").fetchone() == ("NEEDS_REVIEW",)


# ------------------------------------------------------------------ clearing the row's own error


@pytest.mark.parametrize(
    ("state", "token"),
    [("NEEDS_REVIEW", "inst:h:1:mine"), ("PREPARED", "inst:h:2:other")],
    ids=["not-prepared", "another-owner"],
)
def test_clear_own_error_leaves_the_text(tmp_path, state, token):
    db = tmp_path / "t.db"
    adapter = FakeAdapter()
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _memory_erasure_prepared(db, coord.subjects)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE graph_operations SET state = ?, owner_token = 'inst:h:1:mine', "
            "last_error = 'kept'",
            (state,),
        )
        _clear_own_error(conn, op_id, token)

    assert _row(coord.journal, op_id)["last_error"] == "kept"


@pytest.mark.parametrize("stop", ["seal", "after-delete", "after-record", "after-purge"])
def test_interrupted_operator_finish_of_a_damaged_record_commits_clean(tmp_path, stop):
    coord, _adapter, fence, op_id = _damaged_namespace_erase(tmp_path, DAMAGED["bad_json"])
    coord.replay_prepared_row(coord.journal.get(op_id), owner_token=oo.process_owner_token())
    locked = sqlite3.OperationalError("database is locked")
    interruption = {
        "seal": patch.object(fence, "seal_namespace", side_effect=locked),
        "after-delete": patch.object(
            coord.journal, "record_graph_step_finished", side_effect=locked
        ),
        "after-record": patch(f"{_MODULE}.purge_content", side_effect=locked),
        "after-purge": patch.object(coord.journal, "mark_committed", side_effect=locked),
    }[stop]

    with interruption:
        try:
            assert _complete(coord, op_id, apply=True, include_newer=True)["ok"] is False
        except sqlite3.OperationalError:
            pass
    assert _row(coord.journal, op_id)["state"] != "COMMITTED"

    _complete(coord, op_id, apply=True, include_newer=True)

    row = _row(coord.journal, op_id)
    assert row["state"] == "COMMITTED" and row["last_error"] is None
    if stop in ("after-record", "after-purge"):
        assert RECORD_INVALID_REASON in _graph_step(coord.journal, op_id)["incomplete_reasons"]
