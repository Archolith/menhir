"""The final erasure result stored on the journal row, and what a replay stores instead.

Built on the offline coordinator fixtures of ``tests/test_erasure_coordinator.py`` and the
checking rig of ``tests/test_erasure_resend.py``: a fake graph, a real SQLite sidecar under
``tmp_path``. Never touches a live graph or the real telemetry database.
"""

from __future__ import annotations

import logging
import sqlite3
from types import SimpleNamespace

import pytest

from menhir.domain.erasure import SAVED_QUERIES_UNCHECKED
from menhir.infrastructure.graph_operations_erasure_result import (
    ErasureResult,
    decode_erasure_result,
    encode_erasure_result,
    read_erasure_result,
)
from menhir.infrastructure.graph_operations_graph_step import parse_graph_step_record
from menhir.services import erasure_coordinator, erasure_result_outcome
from menhir.services.erasure_coordinator import (
    ERASED,
    ERASED_INCOMPLETE,
    GRAPH_ALREADY_ABSENT,
    NOTHING_TO_ERASE,
)
from tests.erasure_retry_claim import claim_for_retry
from tests.test_erasure_attempt_wiring import _Fences
from tests.test_erasure_coordinator import (
    FakeAdapter,
    _coordinator,
    _seed_mcp_event,
    _seed_revision,
)
from tests.test_erasure_resend import _Rig

pytestmark = [pytest.mark.unit]

_COMPLETED_ON_RETRY = "completed_on_retry"


class _Crash(RuntimeError):
    """The process stopped where this test patches it to."""


def _die(*_args, **_kwargs):
    raise _Crash("process stopped")


def _stored(coord, op_id):
    row = coord.journal.get(op_id)
    assert row is not None
    return read_erasure_result(row)


def _replay_after_crash(coord, op_id):
    claim_for_retry(coord.journal)
    row = coord.journal.get(op_id)
    assert row is not None
    return coord.replay_prepared_row({"op_id": op_id}, owner_token=row["owner_token"])


def _only_op_id(db) -> str:
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT op_id FROM graph_operations ORDER BY rowid").fetchall()
    assert len(rows) == 1, rows
    return str(rows[0][0])


def _seed_saved_query(db) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO recall_query_log (operation, query, namespace) VALUES (?, ?, ?)",
            ("recall_memories", "saved query text", "ns-saved"),
        )
        conn.commit()


class _PendingOnce(FakeAdapter):
    """A pending late-twin flag that fires once, after the first erase completed."""

    def __init__(self, *, on_pending=None) -> None:
        super().__init__(present=True)
        self.pending = True
        self.cleared: list[str] = []
        self.on_pending = on_pending

    def erasure_compensation_pending(self, node_uuid: str) -> bool:
        if not self.pending:
            return False
        self.pending = False
        if self.on_pending is not None:
            self.on_pending()
        return True

    def clear_erasure_compensation(self, node_uuid: str) -> None:
        self.cleared.append(node_uuid)


class _ZeroDeleteAdapter(FakeAdapter):
    """A graph delete that reports it touched nothing while sidecar rows are purged."""

    def delete_namespace(self, group_id: str, *, namespace=None, attempt=None) -> int:
        self.deleted_namespaces.append(group_id)
        return 0


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("clean", ERASED),
        ("incomplete", ERASED_INCOMPLETE),
        ("graph_already_absent", GRAPH_ALREADY_ABSENT),
        ("nothing_to_erase", NOTHING_TO_ERASE),
    ],
)
def test_memory_stored_result_matches_the_live_reply(tmp_path, case, expected_reason):
    present = case in ("clean", "incomplete")
    coord = _coordinator(tmp_path, FakeAdapter(present=present))
    db = tmp_path / "t.db"
    if case in ("clean", "incomplete", "graph_already_absent"):
        _seed_revision(db, "n-1")
    if case == "incomplete":
        _seed_mcp_event(db, node_uuid=None)

    out = coord.erase_memory("n-1")

    assert out["reason"] == expected_reason
    assert _stored(coord, out["op_id"]) == {
        "reason": out["reason"],
        "incomplete_reasons": out.get("incomplete_reasons", []),
        "resumed": False,
    }


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("clean", ERASED),
        ("incomplete", ERASED_INCOMPLETE),
        ("graph_already_absent", GRAPH_ALREADY_ABSENT),
        ("nothing_to_erase", NOTHING_TO_ERASE),
    ],
)
def test_namespace_stored_result_matches_the_live_reply(tmp_path, case, expected_reason):
    if case == "graph_already_absent":
        adapter = _ZeroDeleteAdapter(present=True, members=["m-1"])
    elif case == "nothing_to_erase":
        adapter = FakeAdapter(present=True, members=[])
    else:
        adapter = FakeAdapter(present=True, members=["m-1"])
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    if case in ("clean", "incomplete", "graph_already_absent"):
        _seed_revision(db, "m-1")
    if case == "incomplete":
        _seed_mcp_event(db, node_uuid=None)

    out = coord.erase_namespace("group-1")

    assert out["reason"] == expected_reason
    assert _stored(coord, out["op_id"]) == {
        "reason": out["reason"],
        "incomplete_reasons": out.get("incomplete_reasons", []),
        "resumed": False,
    }


def test_crash_after_purge_before_commit_replays_as_resumed(tmp_path, monkeypatch):
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    db = tmp_path / "t.db"
    _seed_revision(db, "n-1")
    with monkeypatch.context() as patched:
        patched.setattr(erasure_coordinator, "commit_or_settle", _die)
        with pytest.raises(_Crash):
            coord.erase_memory("n-1")
    op_id = _only_op_id(db)
    row = coord.journal.get(op_id)
    assert row["state"] == "PREPARED"
    assert coord.subjects.count_unpurged(op_id) == 0

    outcome, _ = _replay_after_crash(coord, op_id)

    assert outcome == "SKIPPED"
    assert _stored(coord, op_id) == {
        "reason": ERASED,
        "incomplete_reasons": [],
        "resumed": True,
    }
    decoded = decode_erasure_result(coord.journal.get(op_id)["erasure_result"])
    assert decoded is not None and decoded.base == ERASED


def test_crash_after_purge_of_absent_graph_replays_completed_on_retry(tmp_path, monkeypatch):
    coord = _coordinator(tmp_path, FakeAdapter(present=False))
    db = tmp_path / "t.db"
    _seed_revision(db, "n-1")
    with monkeypatch.context() as patched:
        patched.setattr(erasure_coordinator, "commit_or_settle", _die)
        with pytest.raises(_Crash):
            coord.erase_memory("n-1")
    op_id = _only_op_id(db)
    row = coord.journal.get(op_id)

    outcome, _ = _replay_after_crash(coord, op_id)

    assert outcome == "SKIPPED"
    assert _stored(coord, op_id) == {
        "reason": _COMPLETED_ON_RETRY,
        "incomplete_reasons": [],
        "resumed": True,
    }
    decoded = decode_erasure_result(coord.journal.get(op_id)["erasure_result"])
    assert decoded is not None and decoded.base == _COMPLETED_ON_RETRY


def test_replay_rederives_saved_query_code_and_keeps_the_erased_base(tmp_path, monkeypatch):
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    db = tmp_path / "t.db"
    _seed_revision(db, "n-1")
    _seed_saved_query(db)
    with monkeypatch.context() as patched:
        patched.setattr(erasure_coordinator, "commit_or_settle", _die)
        with pytest.raises(_Crash):
            coord.erase_memory("n-1")
    op_id = _only_op_id(db)
    row = coord.journal.get(op_id)

    outcome, _ = _replay_after_crash(coord, op_id)

    assert outcome == "SKIPPED"
    assert _stored(coord, op_id) == {
        "reason": ERASED_INCOMPLETE,
        "incomplete_reasons": [SAVED_QUERIES_UNCHECKED],
        "resumed": True,
    }
    decoded = decode_erasure_result(coord.journal.get(op_id)["erasure_result"])
    assert decoded is not None and decoded.base == ERASED


def test_crash_after_fence_release_failed_replays_as_resumed(tmp_path, monkeypatch):
    fences = _Fences()
    fences.release_error = True
    adapter = FakeAdapter(present=True)
    adapter.backend = SimpleNamespace(erasure_fence=lambda: fences)
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    _seed_revision(db, "n-1")
    with monkeypatch.context() as patched:
        patched.setattr(erasure_coordinator, "commit_or_settle", _die)
        with pytest.raises(_Crash):
            coord.erase_memory("n-1")
    op_id = _only_op_id(db)
    row = coord.journal.get(op_id)

    outcome, _ = _replay_after_crash(coord, op_id)

    assert outcome == "SKIPPED"
    stored = _stored(coord, op_id)
    assert stored is not None and stored["resumed"] is True
    assert "fence_release_failed" not in stored["incomplete_reasons"]


def test_another_owners_stored_result_stands(tmp_path, monkeypatch):
    coord = _coordinator(tmp_path, FakeAdapter(present=True))
    db = tmp_path / "t.db"
    _seed_revision(db, "n-1")
    other_token = "other-owner-token"
    other_result = ErasureResult(
        base=GRAPH_ALREADY_ABSENT, codes=("twin_missing",), resumed=True
    )
    encoded = encode_erasure_result(other_result, other_token)
    real_mark = coord.journal.mark_committed

    def other_commits_first(
        op_id, *, owner_token, after_graph_work=True, erasure_result=None
    ):
        with sqlite3.connect(db) as conn:
            conn.execute(
                "UPDATE graph_operations SET state = 'COMMITTED', resolved_by_token = ?, "
                "commit_graph_work = 0, erasure_result = ? WHERE op_id = ?",
                (other_token, encoded, op_id),
            )
            conn.commit()
        return real_mark(
            op_id,
            owner_token=owner_token,
            after_graph_work=after_graph_work,
            erasure_result=erasure_result,
        )

    monkeypatch.setattr(coord.journal, "mark_committed", other_commits_first)

    out = coord.erase_memory("n-1")

    assert out.get("completed_by_other_owner") is True
    assert _stored(coord, out["op_id"]) == {
        "reason": ERASED_INCOMPLETE,
        "incomplete_reasons": ["twin_missing"],
        "resumed": True,
    }


def test_late_twin_that_finishes_leaves_the_outer_result_clean(tmp_path):
    adapter = _PendingOnce()
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    _seed_revision(db, "q-1")

    out = coord.erase_memory("q-1")

    assert out["reason"] == ERASED and out["late_twin_erased"] == ERASED
    assert adapter.cleared == ["q-1"]
    assert _stored(coord, out["op_id"]) == {
        "reason": ERASED,
        "incomplete_reasons": [],
        "resumed": False,
    }


def test_late_twin_finishing_with_only_saved_queries_removes_the_failure_code(tmp_path):
    db = tmp_path / "t.db"
    adapter = _PendingOnce(on_pending=lambda: _seed_saved_query(db))
    coord = _coordinator(tmp_path, adapter)
    _seed_revision(db, "q-1")

    out = coord.erase_memory("q-1")

    assert out["reason"] == ERASED_INCOMPLETE
    assert out["incomplete_reasons"] == [SAVED_QUERIES_UNCHECKED]
    assert adapter.cleared == ["q-1"]
    assert _stored(coord, out["op_id"]) == {
        "reason": out["reason"],
        "incomplete_reasons": out["incomplete_reasons"],
        "resumed": False,
    }


def test_late_twin_that_fails_keeps_the_failure_code_and_its_reasons(tmp_path, monkeypatch):
    adapter = _PendingOnce()
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    _seed_revision(db, "q-1")
    real_run = coord._run
    calls = {"count": 0}

    def follow_fails(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            return {
                "reason": ERASED_INCOMPLETE,
                "incomplete_reasons": ["unaddressable_content"],
                "op_id": "follow-op",
            }
        return real_run(*args, **kwargs)

    monkeypatch.setattr(coord, "_run", follow_fails)

    out = coord.erase_memory("q-1")

    assert out["reason"] == ERASED_INCOMPLETE
    assert out["late_twin_erased"] == ERASED_INCOMPLETE
    assert out["incomplete_reasons"] == ["late_twin_erase_failed", "unaddressable_content"]
    assert adapter.cleared == []
    assert _stored(coord, out["op_id"]) == {
        "reason": out["reason"],
        "incomplete_reasons": out["incomplete_reasons"],
        "resumed": False,
    }


@pytest.mark.parametrize("noticed", [False, True])
def test_late_twin_follow_up_raising_keeps_the_pessimistic_code(tmp_path, monkeypatch, noticed):
    """The first erase keeps its id; a follow-up with its own notice raises to name itself."""
    adapter = _PendingOnce()
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    _seed_revision(db, "q-1")
    real_run = coord._run
    calls = {"count": 0}

    def fail_the_follow_up(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            error = RuntimeError("follow-up failed")
            if noticed:
                error.erasure_notice = "Erase follow-op did not finish."
            raise error
        return real_run(*args, **kwargs)

    monkeypatch.setattr(coord, "_run", fail_the_follow_up)

    if noticed:
        with pytest.raises(RuntimeError, match="follow-up failed"):
            coord.erase_memory("q-1")
    else:
        out = coord.erase_memory("q-1")
        assert out["op_id"] == _only_op_id(db)
        assert out["reason"] == ERASED_INCOMPLETE
        assert out["incomplete_reasons"] == ["late_twin_erase_failed"]

    assert adapter.cleared == []
    assert _stored(coord, _only_op_id(db)) == {
        "reason": ERASED_INCOMPLETE,
        "incomplete_reasons": ["late_twin_erase_failed"],
        "resumed": False,
    }


def test_a_graph_error_in_the_twin_check_keeps_the_erase_id(tmp_path, caplog):
    """The connection drops right after the commit: the reply still names the finished erase."""

    def dropped():
        raise RuntimeError("SECRET-GRAPH-TEXT")

    adapter = _PendingOnce(on_pending=dropped)
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    _seed_revision(db, "q-1")

    with caplog.at_level(logging.WARNING):
        out = coord.erase_memory("q-1")

    assert out["op_id"] == _only_op_id(db)
    assert out["reason"] == ERASED_INCOMPLETE
    assert out["incomplete_reasons"] == ["late_twin_erase_failed"]
    assert adapter.deleted_nodes == ["q-1"]
    assert "SECRET-GRAPH-TEXT" not in caplog.text
    assert coord.journal.get(out["op_id"])["state"] == "COMMITTED"
    assert _stored(coord, out["op_id"]) == {
        "reason": out["reason"],
        "incomplete_reasons": out["incomplete_reasons"],
        "resumed": False,
    }


def test_a_graph_error_clearing_the_flag_keeps_the_finished_result(tmp_path, monkeypatch):
    adapter = _PendingOnce()
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    _seed_revision(db, "q-1")
    monkeypatch.setattr(adapter, "clear_erasure_compensation", _die)

    out = coord.erase_memory("q-1")

    assert out["reason"] == ERASED and out["late_twin_erased"] == ERASED
    assert _stored(coord, out["op_id"]) == {
        "reason": ERASED,
        "incomplete_reasons": [],
        "resumed": False,
    }


def test_the_second_amend_repeats_the_code_when_the_first_one_failed(tmp_path, monkeypatch):
    coord = _coordinator(tmp_path, _PendingOnce())
    db = tmp_path / "t.db"
    _seed_revision(db, "q-1")
    replies = [coord._run, lambda **_kw: {"reason": ERASED_INCOMPLETE, "op_id": "follow-op"}]
    monkeypatch.setattr(coord, "_run", lambda **kw: replies.pop(0)(**kw))
    amends = [_die, coord.journal.amend_erasure_result]
    monkeypatch.setattr(
        coord.journal, "amend_erasure_result", lambda op, **kw: amends.pop(0)(op, **kw)
    )

    out = coord.erase_memory("q-1")

    assert replies == [] and amends == []
    assert _stored(coord, out["op_id"]) == {
        "reason": ERASED_INCOMPLETE,
        "incomplete_reasons": ["late_twin_erase_failed"],
        "resumed": False,
    }


def test_death_between_the_amend_and_the_follow_up_keeps_the_code(tmp_path, monkeypatch):
    adapter = _PendingOnce()
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    _seed_revision(db, "q-1")
    real_mark = erasure_result_outcome.mark_late_twin_pending

    class _Death(BaseException):
        """Not an Exception, so no handler can turn it into a reply."""

    def mark_then_die(journal, op_id):
        real_mark(journal, op_id)
        raise _Death

    monkeypatch.setattr(erasure_result_outcome, "mark_late_twin_pending", mark_then_die)

    with pytest.raises(_Death):
        coord.erase_memory("q-1")

    assert adapter.deleted_nodes == ["q-1"] and adapter.cleared == []
    assert _stored(coord, _only_op_id(db)) == {
        "reason": ERASED_INCOMPLETE,
        "incomplete_reasons": ["late_twin_erase_failed"],
        "resumed": False,
    }


def test_a_failing_amend_is_logged_and_does_not_fail_the_erase(
    tmp_path, monkeypatch, caplog
):
    adapter = _PendingOnce()
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    _seed_revision(db, "q-1")

    def broken_amend(op_id, *, add=(), remove=()):
        raise RuntimeError("SECRET-AMEND-TEXT")

    monkeypatch.setattr(coord.journal, "amend_erasure_result", broken_amend)

    with caplog.at_level(logging.WARNING):
        out = coord.erase_memory("q-1")

    assert out["reason"] == ERASED
    assert out["late_twin_erased"] == ERASED
    assert adapter.deleted_nodes == ["q-1", "q-1"]
    assert adapter.cleared == ["q-1"]
    assert out["op_id"] in caplog.text
    assert "RuntimeError" in caplog.text
    assert "SECRET-AMEND-TEXT" not in caplog.text
    assert _stored(coord, out["op_id"]) == {
        "reason": ERASED,
        "incomplete_reasons": [],
        "resumed": False,
    }


def test_resend_stores_the_replayed_erases_reasons_on_the_new_row(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    op_id = rig.failed_after_record(monkeypatch)
    row = rig.coord.journal.get(op_id)
    record = parse_graph_step_record(row["erasure_graph_step"])
    assert record is not None
    bounds = record["bounds"]
    assert isinstance(bounds, dict)
    assert rig.coord.journal.record_graph_step_finished(
        op_id,
        owner_token=row["owner_token"],
        graph_deleted=int(record["graph_deleted"]),
        bounds=bounds,
        incomplete_reasons=["twin_missing"],
    )

    out = rig.send()

    assert out["op_id"] != op_id
    assert out["reason"] == ERASED_INCOMPLETE
    assert out["incomplete_reasons"] == ["twin_missing"]
    assert _stored(rig.coord, out["op_id"]) == {
        "reason": out["reason"],
        "incomplete_reasons": out["incomplete_reasons"],
        "resumed": False,
    }
