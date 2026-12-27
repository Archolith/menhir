"""The scheduled retry of unfinished erases (ADR 0028 decision 6).

A row is replayed only after this run claimed it with a new token: its owner marked the attempt
ended, or the owner is proven gone. Time alone never counts. Every claimed attempt ends with the
ended mark. A retry opens the fence only through the replay itself.

Exception text can quote the content being erased, so only type names and op ids leave this module.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from typing import Any

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_model import SagaWritesPausedError
from menhir.infrastructure.graph_operations_namespace_block import (
    NamespaceEraseUnfinishedError,
)
from menhir.infrastructure.graph_operations_ownership import readable_retry_count
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.erasure_ended_mark import (
    ENDED,
    claim_route,
    flush_pending_ended_marks,
    row_owned,
    write_ended_mark,
)
from menhir.services.saga_reconcile_outcomes import DRIFTED, REPLAYED, SKIPPED, STALE
from menhir.services.scheduler_protocols import JOB_FAILED_KEY

logger = logging.getLogger(__name__)

#: Ended attempts after which the row goes to an operator instead of being replayed again.
MAX_FAILURES = 8
RETRIES_EXHAUSTED = "automatic retries used up"


def run_erasure_retries(
    graph_adapter: object,
    *,
    journal: GraphOperationsJournal | None = None,
    should_stop: Callable[[], bool] = lambda: False,
    budget_s: float = 60.0,
) -> dict[str, object]:
    """Retry every unfinished erase that may be claimed now; never raises a row's exception.

    ``should_stop`` and ``budget_s`` are checked between rows only: a running replay is never
    interrupted. ``finished_incomplete`` lists the erases that finished but left something behind;
    they are not in ``finished``.
    """
    result: dict[str, Any] = {
        "finished": [],
        "finished_incomplete": [],
        "needs_review": [],
        "failed": 0,
        "lost": 0,
        "waiting": 0,
        "active": 0,
        "owner_unknown": 0,
        "unclaimed": 0,
        "stopped": False,
        "paused": False,
    }
    try:
        deadline = time.monotonic() + budget_s
        # The inventory must be the journal's database: an empty one reads as nothing left to erase.
        stores: dict[str, Any] = (
            {}
            if journal is None
            else {"journal": journal, "subjects": ErasureSubjectStore(db_path=journal.db_path)}
        )
        coordinator = ErasureCoordinator(graph_adapter=graph_adapter, **stores)
        flush_pending_ended_marks(coordinator.journal)
        # Namespace erases come first: a memory erase waits for its namespace's erase, so this
        # order lets both finish in one run.
        for op_id in coordinator.journal.prepared_erasure_ids():
            if should_stop() or time.monotonic() >= deadline:
                result["stopped"] = True
                break
            _retry_row(coordinator, op_id, result)
            if result["paused"]:
                break
    except Exception as exc:  # noqa: BLE001
        logger.warning("erasure retry run failed: %s", type(exc).__name__)
        return {JOB_FAILED_KEY: True, "error_type": type(exc).__name__}
    return result


def _retry_row(coordinator: ErasureCoordinator, op_id: str, result: dict[str, Any]) -> None:
    """Claim one listed row and run it, or count why not."""
    token = oo.new_claim_token()
    try:
        # Read here, one row at a time: a damaged row must not stop the other erases.
        row = coordinator.journal.get(op_id)
        if row is None or row.get("state") != "PREPARED":
            result["active"] += 1  # another claimant finished it since the listing
            return
        route = claim_route(row)
        if route == ENDED:
            exhausted = readable_retry_count(row.get("erasure_retry_count")) >= MAX_FAILURES
            # At the limit the row goes to review at the next run, not after another delay.
            claimed = coordinator.journal.claim_ended_erasure(
                op_id,
                owner_token=token,
                ignore_delay=exhausted,
                namespace_keys=coordinator.claim_namespace_keys(row),
            )
        elif route == oo.ABANDONED:
            claimed = coordinator.journal.claim_abandoned_operation(
                op_id,
                owner_token=token,
                check_writes_allowed=True,
                namespace_keys=coordinator.claim_namespace_keys(row),
            )
        else:
            result["owner_unknown" if route == oo.OWNER_UNKNOWN else "active"] += 1
            return
    except NamespaceEraseUnfinishedError:
        result["waiting"] += 1
        return
    except SagaWritesPausedError:
        result["paused"] = True  # recovery holds the gate for every row
        return
    except Exception as exc:  # noqa: BLE001
        logger.warning("erasure %s: retry could not claim: %s", op_id, type(exc).__name__)
        result["unclaimed"] += 1
        return
    if not claimed:
        result["active"] += 1  # not due yet, or another claimant was first
        return
    _run_claimed(coordinator, op_id, token, result)


def _run_claimed(
    coordinator: ErasureCoordinator, op_id: str, token: str, result: dict[str, Any]
) -> None:
    """Replay the claimed row, or send it to review, then mark the attempt ended."""
    journal = coordinator.journal
    try:
        # Read again: a takeover of an unmarked row raised the count.
        row = journal.get(op_id) or {"op_id": op_id}
        if readable_retry_count(row.get("erasure_retry_count")) >= MAX_FAILURES:
            journal.mark_needs_review(
                op_id, owner_token=token, observed_error=_exhausted_text(row.get("last_error"))
            )
            _report_needs_review(op_id, result)
            return
        outcome, diagnostics = coordinator.replay_prepared_row(row, owner_token=token)
        if outcome == DRIFTED:
            _report_needs_review(op_id, result)
        elif outcome in (REPLAYED, SKIPPED):
            incomplete = bool(diagnostics.get("incomplete_reasons"))
            result["finished_incomplete" if incomplete else "finished"].append(op_id)
        elif outcome == STALE:
            result["lost"] += 1
        else:
            _report_failure(journal, op_id, token, str(outcome), result)
    except Exception as exc:  # noqa: BLE001
        _report_failure(journal, op_id, token, type(exc).__name__, result)
    finally:
        # Unconditional. SagaOwnershipLost can also mean three failed lease renewals with the row
        # still ours, and an unmarked row of a live process is never claimable again. The mark
        # changes only a PREPARED row under this token, so it is a no-op otherwise.
        write_ended_mark(journal, op_id, owner_token=token)


def _exhausted_text(last_error: object) -> str:
    """The review text, naming the last failure when the row holds only an exception type name.

    An older row can hold full exception text, which may quote erased content.
    """
    if isinstance(last_error, str) and re.fullmatch(r"[A-Za-z0-9_]+", last_error):
        return f"{RETRIES_EXHAUSTED} (last: {last_error})"
    return RETRIES_EXHAUSTED


def _report_needs_review(op_id: str, result: dict[str, Any]) -> None:
    result["needs_review"].append(op_id)
    logger.warning(
        "erasure %s needs an operator: run `menhir saga complete-erasure %s --by NAME`",
        op_id,
        op_id,
    )


def _report_failure(
    journal: GraphOperationsJournal,
    op_id: str,
    token: str,
    error_type: str,
    result: dict[str, Any],
) -> None:
    # Read before the mark: once marked, another claimant may take the row.
    if row_owned(journal, op_id, token) is False:
        result["lost"] += 1
        return
    result["failed"] += 1
    logger.warning("erasure %s: retry failed: %s", op_id, error_type)
