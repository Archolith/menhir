"""Offline contracts for the erasure orphan sweep's journal-state gate (#893).

The sweep may release a fence hold only for a journal row in ``_LOCK_RELEASE_STATES``. A PREPARED
row is skipped silently (its replay releases it); any other state -- NEEDS_REVIEW, an unknown value,
an empty string -- is quarantined: the fence is kept and exactly one warning names the op id, the
state and the operator command ``menhir saga complete-erasure``.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import patch

import pytest

from menhir.infrastructure import erasure_fence as ef

pytestmark = pytest.mark.unit

QUARANTINE_HINT = "menhir saga complete-erasure"


class _FakeStore:
    """Minimal store: one fence holding a single erasing op."""

    def __init__(self, op_id: str) -> None:
        self.op_id = op_id
        self.queries: list[str] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> list[dict]:
        self.queries.append(query)
        if "erasing_ops" in query and "RETURN DISTINCT op" in query:
            return [{"op": self.op_id}]
        return []


class _FakeJournal:
    """Journal stub returning one fixed row for the swept op."""

    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row
        self.lookups: list[str] = []

    def get(self, op_id: str) -> dict[str, Any] | None:
        self.lookups.append(op_id)
        return self.row


def _sweep(state: str | None, caplog: pytest.LogCaptureFixture) -> tuple[list[str], Any, list[str]]:
    """Run the sweep for one journal state; return (released, release_mock, warning messages)."""
    store = _FakeStore("op-1")
    journal = _FakeJournal(None if state is None else {"op_id": "op-1", "state": state})
    with caplog.at_level(logging.WARNING, logger=ef.logger.name):
        with patch.object(ef, "release_memory", return_value=["ns-1"]) as release:
            released = ef.release_orphaned_erasing_ops(store, journal, absent_grace_s=0)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    return released, release, warnings


@pytest.mark.parametrize("state", ["NEEDS_REVIEW", "SOMETHING_ELSE", ""])
def test_quarantined_state_keeps_fence_and_warns_once(
    state: str, caplog: pytest.LogCaptureFixture
) -> None:
    released, release, warnings = _sweep(state, caplog)

    assert released == []
    release.assert_not_called()
    assert len(warnings) == 1, warnings
    assert "op-1" in warnings[0]
    assert repr(state) in warnings[0]
    assert QUARANTINE_HINT in warnings[0]


def test_prepared_state_is_skipped_silently(caplog: pytest.LogCaptureFixture) -> None:
    released, release, warnings = _sweep("PREPARED", caplog)

    assert released == []
    release.assert_not_called()
    assert warnings == []


@pytest.mark.parametrize("state", ["COMMITTED", "REVERSED", "FAILED"])
def test_terminal_state_releases_the_fence_hold(
    state: str, caplog: pytest.LogCaptureFixture
) -> None:
    released, release, warnings = _sweep(state, caplog)

    assert released == ["op-1"]
    release.assert_called_once()
    assert release.call_args.args[1] == "op-1"
    assert not any(QUARANTINE_HINT in message for message in warnings), warnings
