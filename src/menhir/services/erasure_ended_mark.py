"""The ended mark of an erase attempt, and what a caller is told when one fails (ADR 0028).

The mark says the owner makes no further graph call for the row, so a retry may claim it. It is
written after ``owned_mutation`` has exited and after the last graph call.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from menhir.infrastructure import operation_owner as oo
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
#: The kept marks that must not add to the retry count when written (failed re-sends).
_UNCOUNTED: set[tuple[str, str, str]] = set()
_PENDING_LOCK = threading.Lock()

#: ``claim_route`` of a row whose owner marked its attempt ended.
ENDED = "ENDED"


def claim_route(row: Mapping[str, Any]) -> str:
    """How a retry may claim ``row``: ``ENDED``, or else its ownership classification.

    Only ``ENDED`` and ``ABANDONED`` allow a claim.
    """
    owner = row.get("owner_token")
    if owner and row.get("erasure_attempt_ended_token") == owner:
        return ENDED
    return oo.classify_ownership(row)


class ErasureUnfinishedError(RuntimeError):
    """An erase failed partway. The message never carries the underlying exception's text."""


class EraseRefusedError(RuntimeError):
    """An erase could not start, or an unfinished one stopped it. ``reason`` is a fixed code.

    The message is fixed text and never carries the underlying exception's. ``op_id`` names the
    unfinished erase, when there is one.
    """

    def __init__(self, message: str, *, reason: str, op_id: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.op_id = op_id


def unfinished_message(op_id: str, *, writes_blocked: bool) -> str:
    """The caller's text for a failed erase. Claim blocked writes only for a closed fence."""
    blocked = " Writes in that namespace stay blocked until it does." if writes_blocked else ""
    return f"Erase {op_id} did not finish.{blocked} Menhir retries it automatically."


def moved_message(op_id: str, memory: str, *, writes_blocked: bool) -> str:
    """The caller's text when part of a namespace-limited erase is in another namespace now."""
    blocked = " Writes in that namespace stay blocked until it does." if writes_blocked else ""
    return (
        f"Erase {op_id} did not finish.{blocked} Part of it is now in another namespace, where this "
        "erase may not delete, so Menhir's retries cannot finish it while it is there. Once they "
        f"stop, an operator can: menhir saga complete-erasure {op_id} --by NAME --memory {memory}"
    )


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
    count_failure: bool = True,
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
        write_ended_mark(journal, op_id, owner_token=owner_token, count_failure=count_failure)
        raise


def row_owned(journal: GraphOperationsJournal, op_id: str, owner_token: str) -> bool | None:
    """Whether the row is still PREPARED under ``owner_token``; ``None`` when unreadable."""
    try:
        row = journal.get(op_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("erasure %s: row unreadable: %s", op_id, type(exc).__name__)
        return None
    return bool(row) and row["state"] == "PREPARED" and row["owner_token"] == owner_token


def write_ended_mark(
    journal: GraphOperationsJournal, op_id: str, *, owner_token: str, count_failure: bool = True
) -> None:
    """Write the ended mark, or keep it for ``flush_pending_ended_marks``. Never raises.

    A False return means the row moved on: nothing to keep.
    """
    try:
        _record_mark(journal, op_id, owner_token, count_failure)
    except Exception as exc:  # noqa: BLE001
        logger.warning("erasure %s: ended mark not written: %s", op_id, type(exc).__name__)
        with contextlib.suppress(Exception):
            entry = (_db_key(journal), op_id, owner_token)
            with _PENDING_LOCK:
                _PENDING.add(entry)
                if not count_failure:
                    _UNCOUNTED.add(entry)


def _record_mark(
    journal: GraphOperationsJournal, op_id: str, owner_token: str, count_failure: bool
) -> bool:
    uncounted = {} if count_failure else {"count_failure": False}
    return journal.record_erasure_attempt_ended(op_id, owner_token=owner_token, **uncounted)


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
            written = _record_mark(journal, op_id, owner_token, entry not in _UNCOUNTED)
        except Exception as exc:  # noqa: BLE001
            logger.warning("erasure %s: ended mark not written: %s", op_id, type(exc).__name__)
            continue
        with _PENDING_LOCK:
            _PENDING.discard(entry)
            _UNCOUNTED.discard(entry)
        marked += bool(written)
    return marked


def _db_key(journal: GraphOperationsJournal) -> str:
    return os.path.normcase(str(Path(journal.db_path).resolve()))
