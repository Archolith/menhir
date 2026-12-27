"""A single-memory erase reports the saved-query gap it cannot check.

Unit tests over the fake graph adapter and a temp SQLite sidecar reused from
``tests/test_erasure_coordinator.py``; no live graph and no real telemetry database.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.erasure import SAVED_QUERIES_UNCHECKED
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.telemetry.erasure_purge import saved_queries_left
from menhir.mcp.tools.ingest.delete_memory import describe_erase
from menhir.services.candidate_service import CandidateService
from menhir.services.erasure_compensation import sweep_erased_twin_compensations
from menhir.services.erasure_coordinator import (
    ERASED,
    ERASED_INCOMPLETE,
    NOTHING_TO_ERASE,
    ErasureCoordinator,
)
from menhir.services.saga_reconcile_outcomes import SKIPPED
from tests._candidate_mention_fakes import (
    CANDIDATE,
    EPISODE,
    MentionAdapter,
    approval_state,
)
from tests.test_erasure_attempt_wiring import _Fences
from tests.test_erasure_coordinator import (
    FakeAdapter,
    _coordinator,
    _seed_mcp_event,
    _seed_revision,
)

pytestmark = [pytest.mark.unit]

_SAVED_QUERY_SENTENCE = (
    "Saved search queries (the opt-in query log) could not be checked for this memory's text. "
    "They go when the namespace they were saved in is erased, or when their retention period ends."
)
_BEGIN_REJECT = {
    "approval_episode_uuid": EPISODE,
    "approval_state": "rejecting",
    "approval_reject_token": "tok-reject-1",
}


def _db(tmp_path: Path) -> Path:
    return tmp_path / "t.db"


def _seed_saved_query(
    db: Path,
    *,
    query: str | None = "saved query text",
    namespace: str = "ns-saved",
    operation: str = "recall_memories",
) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO recall_query_log (operation, query, namespace) VALUES (?, ?, ?)",
            (operation, query, namespace),
        )
        conn.commit()


def _query_values(db: Path) -> list[str | None]:
    with sqlite3.connect(db) as conn:
        return [row[0] for row in conn.execute("SELECT query FROM recall_query_log ORDER BY id")]


def _journal_state(db: Path, op_id: str) -> str:
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT state FROM graph_operations WHERE op_id = ?", (op_id,)
        ).fetchone()
    assert row is not None
    return str(row[0])


def _seed_recall_lab_run(db: Path, *, namespace: str = "ns-lab") -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO recall_lab_runs "
            "(recorded_at, query, preset, namespace, judge_enabled, tied_ids_json, "
            "arms_json, request_json, result_json) "
            "VALUES ('t', ?, 'p', ?, 0, '[]', '[]', '{}', '{}')",
            ("a lab query", namespace),
        )
        conn.commit()


def _prepare_purged_row(
    coord: ErasureCoordinator,
    db: Path,
    op_id: str,
    *,
    request_json: str,
    subjects: list[tuple[str, str]],
    target_uuid: str | None = None,
    target_key: str | None = None,
) -> None:
    with sqlite3.connect(db) as conn:
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json=request_json,
            target_uuid=target_uuid,
            target_key=target_key,
            op_id=op_id,
            conn=conn,
        )
        coord.subjects.record_subjects(op_id, subjects, conn=conn)
        conn.commit()
    coord.subjects.mark_purged(op_id)


class _LateTwinAdapter(FakeAdapter):
    """A fake whose compensation flag is pending once, like a racing enrichment's tombstone."""

    def __init__(self, *, present: bool = True) -> None:
        super().__init__(present=present)
        self.pending = True
        self.cleared: list[str] = []
        self.on_pending: Callable[[], None] | None = None

    def erasure_compensation_pending(self, node_uuid: str) -> bool:
        if not self.pending:
            return False
        self.pending = False
        if self.on_pending is not None:
            self.on_pending()
        return True

    def clear_erasure_compensation(self, node_uuid: str) -> None:
        self.cleared.append(node_uuid)


class _SweepAdapter(FakeAdapter):
    """A fake with one pending compensation row for the sweep's retry list."""

    def __init__(self, *, pending: list[str]) -> None:
        super().__init__(present=True)
        self._pending = pending
        self.cleared: list[str] = []

    def list_erased_twin_compensations(self, limit: int = 50) -> list[dict[str, str]]:
        return [{"uuid": uuid} for uuid in self._pending]

    def list_erasure_leftovers(self, limit: int = 50) -> list[dict[str, str]]:
        return []

    def list_unlinked_erased_queue_nodes(self, limit: int = 50) -> list[str]:
        return []

    def mark_old_erasure_copies(self, limit: int = 50) -> int:
        return 0

    def clear_erasure_compensation(self, node_uuid: str) -> None:
        self.cleared.append(node_uuid)


class _LifecycleStub:
    """The tiny lifecycle stub ``CandidateService`` needs; the structured path never calls it."""

    graphiti_client = None


def _candidate_service(adapter: MentionAdapter, coordinator: ErasureCoordinator) -> CandidateService:
    return CandidateService(
        graph_adapter=adapter,
        lifecycle_service=_LifecycleStub(),
        erasure_coordinator=coordinator,
    )


def _failed_approval() -> dict[str, Any]:
    return approval_state(approval_state="failed", approval_episode_uuid=EPISODE)


# --------------------------------------------------------------------------- single memory erase


def test_a_saved_query_makes_a_memory_erase_incomplete_and_releases_the_fence(tmp_path):
    fences = _Fences()
    adapter = FakeAdapter(present=True)
    adapter.backend = SimpleNamespace(erasure_fence=lambda: fences)
    coord = _coordinator(tmp_path, adapter)
    db = _db(tmp_path)
    _seed_revision(db, "n-1")
    _seed_saved_query(db)

    out = coord.erase_memory("n-1")

    assert out["reason"] == ERASED_INCOMPLETE
    assert out["incomplete_reasons"] == [SAVED_QUERIES_UNCHECKED]
    assert out["purged"]["memory_revisions.old_value"] == 1
    assert _journal_state(db, out["op_id"]) == "COMMITTED"
    assert fences.lists_op(out["op_id"]) is False
    assert fences.entry() == ([], [])
    assert fences.attempts
    assert fences.released == [(out["op_id"], fences.attempts[0])]
    assert _query_values(db) == ["saved query text"]


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param([], id="empty-log"),
        pytest.param(
            [
                ("recall_memories", None, "ns-saved"),
                ("recall_history", None, "ns-saved"),
            ],
            id="null-queries",
        ),
    ],
)
def test_an_empty_log_or_null_queries_leave_the_erase_plain_erased(tmp_path, rows):
    adapter = FakeAdapter(present=True)
    coord = _coordinator(tmp_path, adapter)
    db = _db(tmp_path)
    with sqlite3.connect(db) as conn:
        for operation, query, namespace in rows:
            conn.execute(
                "INSERT INTO recall_query_log (operation, query, namespace) VALUES (?, ?, ?)",
                (operation, query, namespace),
            )
        conn.commit()

    out = coord.erase_memory("n-1")

    assert out["reason"] == ERASED
    assert "incomplete_reasons" not in out


def test_a_second_erase_of_an_already_absent_memory_reports_the_saved_query_gap(tmp_path):
    adapter = FakeAdapter(present=True)
    coord = _coordinator(tmp_path, adapter)
    db = _db(tmp_path)
    _seed_revision(db, "n-1")
    _seed_saved_query(db)

    coord.erase_memory("n-1")
    adapter.present = False

    second = coord.erase_memory("n-1")

    assert second["reason"] == ERASED_INCOMPLETE
    assert second["incomplete_reasons"] == [SAVED_QUERIES_UNCHECKED]


def test_nothing_to_erase_stays_nothing_to_erase_with_saved_queries(tmp_path):
    coord = _coordinator(tmp_path, FakeAdapter(present=False))
    _seed_saved_query(_db(tmp_path))
    out = coord.erase_memory("n-absent")
    assert out["reason"] == NOTHING_TO_ERASE
    assert "incomplete_reasons" not in out
    assert _query_values(_db(tmp_path)) == ["saved query text"]


def test_recall_lab_runs_text_alone_still_reports_erased(tmp_path):
    adapter = FakeAdapter(present=True)
    coord = _coordinator(tmp_path, adapter)
    db = _db(tmp_path)
    _seed_recall_lab_run(db)

    out = coord.erase_memory("n-1")

    assert out["reason"] == ERASED
    assert "incomplete_reasons" not in out


def test_a_namespace_erase_clears_its_saved_queries_without_the_code(tmp_path):
    adapter = FakeAdapter(present=True, members=["m-1"])
    coord = _coordinator(tmp_path, adapter)
    db = _db(tmp_path)
    _seed_saved_query(db, namespace="ns-erased")

    out = coord.erase_namespace("ns-erased")

    assert out["reason"] == ERASED
    assert SAVED_QUERIES_UNCHECKED not in (out.get("incomplete_reasons") or [])
    assert _query_values(db) == [None]


# --------------------------------------------------------------------------- replay's SKIP path


def test_a_skip_replay_of_memory_purge_reports_saved_queries_unchecked(tmp_path):
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    db = _db(tmp_path)
    _seed_saved_query(db)
    op_id = "skip-memory"
    _prepare_purged_row(
        coord,
        db,
        op_id,
        request_json='{"targets":["n-9"]}',
        subjects=[("NODE_UUID", "n-9")],
        target_uuid="n-9",
    )

    outcome, diagnostics = coord.replay_prepared_row(
        {"op_id": op_id}, owner_token=oo.process_owner_token()
    )

    assert outcome == SKIPPED
    assert diagnostics["incomplete_reasons"] == [SAVED_QUERIES_UNCHECKED]
    assert _journal_state(db, op_id) == "COMMITTED"


def test_a_skip_replay_of_a_namespace_purge_does_not_report_the_code(tmp_path):
    coord = _coordinator(tmp_path, FakeAdapter(present=True, members=["m-1"]))
    db = _db(tmp_path)
    _seed_saved_query(db, namespace="ns-other")
    op_id = "skip-namespace"
    _prepare_purged_row(
        coord,
        db,
        op_id,
        request_json='{"namespace":"ns-erased","member_count":1,"targets":[]}',
        subjects=[("NAMESPACE", "ns-erased"), ("NODE_UUID", "m-1")],
        target_key="erasure:namespace:ns-erased",
    )

    outcome, diagnostics = coord.replay_prepared_row(
        {"op_id": op_id}, owner_token=oo.process_owner_token()
    )

    assert outcome == SKIPPED
    assert SAVED_QUERIES_UNCHECKED not in (diagnostics.get("incomplete_reasons") or [])


def test_saved_queries_left_is_false_when_the_log_table_is_missing(tmp_path):
    _coordinator(tmp_path, FakeAdapter())
    db = _db(tmp_path)
    _seed_saved_query(db)
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE recall_query_log")
        conn.commit()
        assert saved_queries_left(conn, "op-without-log") is False


# --------------------------------------------------------------------------- late twin follow-up


def test_a_late_twin_follow_up_that_only_hits_saved_queries_clears_the_flag(tmp_path):
    adapter = _LateTwinAdapter()
    coord = _coordinator(tmp_path, adapter)
    db = _db(tmp_path)
    _seed_saved_query(db)

    out = coord.erase_memory("q-1")

    assert out["reason"] == ERASED_INCOMPLETE
    assert out["incomplete_reasons"] == [SAVED_QUERIES_UNCHECKED]
    assert "late_twin_erase_failed" not in out["incomplete_reasons"]
    assert out["late_twin_erased"] == ERASED_INCOMPLETE
    assert adapter.cleared == ["q-1"]


def test_a_late_twin_follow_up_with_another_reason_keeps_the_flag(tmp_path):
    adapter = _LateTwinAdapter()
    coord = _coordinator(tmp_path, adapter)
    db = _db(tmp_path)
    _seed_saved_query(db)
    adapter.on_pending = lambda: _seed_mcp_event(db, node_uuid=None)

    out = coord.erase_memory("q-1")

    assert out["reason"] == ERASED_INCOMPLETE
    assert "late_twin_erase_failed" in out["incomplete_reasons"]
    assert SAVED_QUERIES_UNCHECKED in out["incomplete_reasons"]
    assert "unaddressable_content" in out["incomplete_reasons"]
    assert out["late_twin_erased"] == ERASED_INCOMPLETE
    assert adapter.cleared == []


def test_a_code_from_the_late_twin_follow_up_alone_reaches_the_outer_reply(tmp_path):
    adapter = _LateTwinAdapter()
    coord = _coordinator(tmp_path, adapter)
    adapter.on_pending = lambda: _seed_saved_query(_db(tmp_path))

    out = coord.erase_memory("q-1")

    assert out["reason"] == ERASED_INCOMPLETE
    assert out["incomplete_reasons"] == [SAVED_QUERIES_UNCHECKED]
    assert out["late_twin_erased"] == ERASED_INCOMPLETE
    assert adapter.cleared == ["q-1"]


# --------------------------------------------------------------------------- compensation sweep


def test_the_compensation_sweep_clears_a_saved_query_only_flag(tmp_path):
    adapter = _SweepAdapter(pending=["queue-1"])
    coord = _coordinator(tmp_path, adapter)
    _seed_saved_query(_db(tmp_path))

    counts = sweep_erased_twin_compensations(
        adapter, coordinator_factory=lambda _adapter: coord
    )

    assert counts["retried"] == 1 and counts["errors"] == 0
    assert adapter.cleared == ["queue-1"]


def test_the_compensation_sweep_keeps_the_flag_with_another_gap(tmp_path):
    adapter = _SweepAdapter(pending=["queue-2"])
    coord = _coordinator(tmp_path, adapter)
    db = _db(tmp_path)
    _seed_saved_query(db)
    _seed_mcp_event(db, node_uuid=None)

    counts = sweep_erased_twin_compensations(
        adapter, coordinator_factory=lambda _adapter: coord
    )

    assert counts["errors"] == 1 and counts["retried"] == 0
    assert adapter.cleared == []


# --------------------------------------------------------------------------- candidate reject


def test_a_candidate_reject_completes_when_only_saved_queries_remain(tmp_path):
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    _seed_saved_query(_db(tmp_path))
    adapter = MentionAdapter(approval=_failed_approval(), begin_result=dict(_BEGIN_REJECT))

    outcome = asyncio.run(_candidate_service(adapter, coord).reject(CANDIDATE, namespace="ns-b"))

    assert outcome["status"] == "rejected"
    assert outcome["uuid"] == CANDIDATE
    assert "reject_candidate" in adapter.calls
    assert "abort_candidate_reject" not in adapter.calls


def test_a_candidate_reject_aborts_when_another_gap_joins_the_saved_query(tmp_path):
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    db = _db(tmp_path)
    _seed_saved_query(db)
    _seed_mcp_event(db, node_uuid=None)
    adapter = MentionAdapter(approval=_failed_approval(), begin_result=dict(_BEGIN_REJECT))

    outcome = asyncio.run(_candidate_service(adapter, coord).reject(CANDIDATE, namespace="ns-b"))

    assert outcome["status"] == "failed"
    assert outcome["reason"] == f"reject_erase_failed:{ERASED_INCOMPLETE}"
    assert "reject_candidate" not in adapter.calls
    assert (
        adapter.kw["abort_candidate_reject"][0]["code"]
        == f"reject_erase_failed:{ERASED_INCOMPLETE}"
    )


# --------------------------------------------------------------------------- honest description


def test_describe_erase_explains_the_saved_query_gap_without_a_reasons_line(tmp_path):
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    _seed_saved_query(_db(tmp_path))

    out = coord.erase_memory("n-1")

    assert out["reason"] == ERASED_INCOMPLETE
    assert out["incomplete_reasons"] == [SAVED_QUERIES_UNCHECKED]
    text = describe_erase("n-1", out)
    assert _SAVED_QUERY_SENTENCE in text
    assert "Reasons:" not in text
