"""Claiming participant locks on entities an erase only found late.

A real sidecar built from the stores themselves (as ``tests/test_erasure_attempt_wiring.py``
does): the claim reads the real journal and lock tables and returns what it could not take.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from menhir.infrastructure.erasure_late_locks import (
    LateEntityLockedError,
    claim_late_entities,
)
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.services.erasure_result_outcome import derived_reason_codes
from tests._sidecar_fixture import build_sidecar

pytestmark = [pytest.mark.unit]

KIND = "EXPLICIT_ERASURE"
OP = "op-late"
OTHER = "op-other"


class _Rig:
    """The sidecar plus the raw SQL a test needs to seed journal rows and locks."""

    def __init__(self, tmp_path) -> None:
        self.db = tmp_path / "t.db"
        build_sidecar(tmp_path).close()
        self.subjects = ErasureSubjectStore(db_path=self.db)

    def journal_row(self, op_id: str, state: str) -> None:
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO graph_operations (op_id, operation_kind, request_json, state, "
                "created_at, updated_at) VALUES (?, ?, '{}', ?, 't0', 't0')",
                (op_id, KIND, state),
            )

    def lock(self, entity_uuid: str, op_id: str, created_at: str = "original") -> None:
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO graph_operation_locks "
                "(entity_uuid, op_id, operation_kind, created_at) VALUES (?, ?, ?, ?)",
                (entity_uuid, op_id, KIND, created_at),
            )

    def locks(self) -> dict[str, tuple[str, str, str]]:
        with closing(sqlite3.connect(self.db)) as conn:
            rows = conn.execute(
                "SELECT entity_uuid, op_id, operation_kind, created_at "
                "FROM graph_operation_locks"
            ).fetchall()
        return {uuid: (op_id, kind, at) for uuid, op_id, kind, at in rows}

    def held_rows(self) -> set[tuple[str, str]]:
        with closing(sqlite3.connect(self.db)) as conn:
            rows = conn.execute(
                "SELECT op_id, subject_value FROM erasure_subjects "
                "WHERE subject_type = 'HELD_ENTITY'"
            ).fetchall()
        return {(op_id, value) for op_id, value in rows}

    def claim(self, late: set[str]) -> tuple[set[str], set[str]]:
        """Claim inside a caller-owned transaction and commit it, as a caller would."""
        conn = sqlite3.connect(self.db)
        try:
            claimed, held = claim_late_entities(
                conn, op_id=OP, operation_kind=KIND, late=late
            )
            conn.commit()
            return claimed, held
        finally:
            conn.close()


def test_a_free_uuid_is_claimed_and_locked(tmp_path):
    rig = _Rig(tmp_path)
    assert rig.claim({"u-free"}) == ({"u-free"}, set())
    locks = rig.locks()
    assert set(locks) == {"u-free"}
    op_id, kind, created_at = locks["u-free"]
    assert (op_id, kind) == (OP, KIND)
    assert created_at


def test_this_ops_own_lock_is_kept_and_claimed(tmp_path):
    rig = _Rig(tmp_path)
    rig.journal_row(OP, "PREPARED")
    rig.lock("u-own", OP)
    assert rig.claim({"u-own"}) == ({"u-own"}, set())
    assert rig.locks() == {"u-own": (OP, KIND, "original")}


def test_a_held_by_other_prepared_op_refuses_and_writes_nothing(tmp_path):
    rig = _Rig(tmp_path)
    rig.journal_row(OTHER, "PREPARED")
    rig.lock("u-taken", OTHER)
    conn = sqlite3.connect(rig.db)
    try:
        with pytest.raises(LateEntityLockedError) as excinfo:
            claim_late_entities(
                conn, op_id=OP, operation_kind=KIND, late={"u-taken", "u-free"}
            )
        # Not even the free uuid of the same call was written.
        assert conn.execute("SELECT entity_uuid FROM graph_operation_locks").fetchall() == [
            ("u-taken",)
        ]
        conn.commit()
    finally:
        conn.close()
    assert rig.locks() == {"u-taken": (OTHER, KIND, "original")}
    message = str(excinfo.value)
    assert "u-taken" not in message and OTHER not in message
    assert issubclass(LateEntityLockedError, RuntimeError)
    assert not issubclass(LateEntityLockedError, PermissionError)


def test_another_ops_lock_is_held_and_left_untouched(tmp_path):
    rig = _Rig(tmp_path)
    rig.journal_row(OTHER, "NEEDS_REVIEW")
    rig.lock("u-review", OTHER)
    rig.lock("u-orphan", "op-without-journal", created_at="orphan")
    assert rig.claim({"u-review", "u-orphan", "u-free"}) == (
        {"u-free"},
        {"u-review", "u-orphan"},
    )
    locks = rig.locks()
    assert set(locks) == {"u-review", "u-orphan", "u-free"}
    assert locks["u-review"] == (OTHER, KIND, "original")
    assert locks["u-orphan"] == ("op-without-journal", KIND, "orphan")
    assert locks["u-free"][:2] == (OP, KIND)


def test_a_claimed_uuids_held_entity_row_is_deleted(tmp_path):
    rig = _Rig(tmp_path)
    rig.journal_row(OP, "PREPARED")
    rig.journal_row(OTHER, "NEEDS_REVIEW")
    rig.lock("u-held", OTHER)
    rig.subjects.record_subjects(
        OP, [("HELD_ENTITY", uuid) for uuid in ("u-free", "u-held", "u-own")]
    )
    rig.subjects.record_subjects(OTHER, [("HELD_ENTITY", "u-free")])
    assert rig.claim({"u-free", "u-held"}) == ({"u-free"}, {"u-held"})
    assert rig.held_rows() == {(OP, "u-held"), (OP, "u-own"), (OTHER, "u-free")}


def test_derived_reason_codes_reports_late_held_entities():
    assert derived_reason_codes({"late_held": 1}) == ["entity_held_by_other_operation"]
    assert derived_reason_codes({"late_held": 0}) == []
