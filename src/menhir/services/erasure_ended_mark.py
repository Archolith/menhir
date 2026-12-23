"""The ended mark of an erase attempt, and what a caller is told when one fails (ADR 0028).

The mark says the owner makes no further graph call for the row, so a retry may claim it. It is
written after ``owned_mutation`` has exited and after the last graph call.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from menhir.infrastructure.erasure_fence import ErasureAttemptLostError
from menhir.infrastructure.graph_operations_transitions import StaleTransitionError
from menhir.services.saga_writer_heartbeat import SagaOwnershipLost

if TYPE_CHECKING:
    from menhir.infrastructure.graph_operations import GraphOperationsJournal

logger = logging.getLogger(__name__)

#: Another writer has the row, so this one has nothing to say about it. A lost fence entry
#: (``ErasureAttemptLostError``) is not listed: it says nothing about the row, so ``row_owned`` does.
NO_MARK_ERRORS = (SagaOwnershipLost, StaleTransitionError)

#: Marks that could not be written, as (database path, op id, owner token). Process-global: the
#: runtime, the compensation sweep and the dispatcher each build their own coordinator.
_PENDING: set[tuple[str, str, str]] = set()
_PENDING_LOCK = threading.Lock()


class ErasureUnfinishedError(RuntimeError):
    """An erase failed partway. The message never carries the underlying exception's text."""


def unfinished_message(op_id: str, *, writes_blocked: bool) -> str:
    """The caller's text for a failed erase. Claim blocked writes only for a closed fence."""
    blocked = " Writes in that namespace stay blocked until it does." if writes_blocked else ""
    return f"Erase {op_id} did not finish.{blocked} Menhir retries it automatically."


@contextlib.contextmanager
def reporting_unfinished() -> Iterator[None]:
    """Replace a failed erase's exception with its notice, for the callers of the backend."""
    try:
        yield
    except Exception as exc:
        notice = getattr(exc, "erasure_notice", None)
        if notice is None:
            raise
        raise ErasureUnfinishedError(notice) from None


@contextlib.contextmanager
def marking_ended(
    journal: GraphOperationsJournal,
    op_id: str,
    *,
    owner_token: str,
    before_mark: Callable[[Exception], None] | None = None,
) -> Iterator[None]:
    """Mark the attempt ended when the body raises; the exception propagates unchanged.

    Wrap this around ``owned_mutation``, never inside it. ``before_mark`` does whatever graph read
    the failure still needs, because no graph call may follow the mark.
    """
    try:
        yield
    except NO_MARK_ERRORS:
        raise
    except Exception as exc:
        if isinstance(exc, ErasureAttemptLostError) and not row_owned(journal, op_id, owner_token):
            raise
        if before_mark is not None:
            before_mark(exc)
        write_ended_mark(journal, op_id, owner_token=owner_token)
        raise


def row_owned(journal: GraphOperationsJournal, op_id: str, owner_token: str) -> bool | None:
    """Whether the row is still PREPARED under ``owner_token``; ``None`` when unreadable."""
    try:
        row = journal.get(op_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("erasure %s: row unreadable: %s", op_id, type(exc).__name__)
        return None
    return bool(row) and row["state"] == "PREPARED" and row["owner_token"] == owner_token


def write_ended_mark(journal: GraphOperationsJournal, op_id: str, *, owner_token: str) -> None:
    """Write the ended mark, or keep it for ``flush_pending_ended_marks``. Never raises.

    A False return means the row moved on: nothing to keep.
    """
    try:
        journal.record_erasure_attempt_ended(op_id, owner_token=owner_token)
    except Exception as exc:  # noqa: BLE001
        logger.warning("erasure %s: ended mark not written: %s", op_id, type(exc).__name__)
        with contextlib.suppress(Exception):
            entry = (_db_key(journal), op_id, owner_token)
            with _PENDING_LOCK:
                _PENDING.add(entry)


def flush_pending_ended_marks(journal: GraphOperationsJournal) -> int:
    """Write the kept marks of ``journal``'s database; returns how many rows were marked.

    A mark whose write fails again is kept.
    """
    database = _db_key(journal)
    with _PENDING_LOCK:
        entries = [entry for entry in _PENDING if entry[0] == database]
    marked = 0
    for entry in entries:
        _, op_id, owner_token = entry
        try:
            written = journal.record_erasure_attempt_ended(op_id, owner_token=owner_token)
        except Exception as exc:  # noqa: BLE001
            logger.warning("erasure %s: ended mark not written: %s", op_id, type(exc).__name__)
            continue
        with _PENDING_LOCK:
            _PENDING.discard(entry)
        marked += bool(written)
    return marked


def _db_key(journal: GraphOperationsJournal) -> str:
    return os.path.normcase(str(Path(journal.db_path).resolve()))
