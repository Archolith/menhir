"""Sending the same namespace erase again continues the unfinished one (ADR 0028 decision 6).

At most one namespace erase per group is unresolved, so a second PREPARE meets the first. This
module decides what that second request may do: claim the unfinished row and replay it, or reply
why not. A refusal before the claim deletes nothing. Every such reply carries the op id and fixed
text only.

A request continues only an unfinished erase of its own scope and mode. The mode (``erase``, or
``reset`` for a namespace reset) is stored in the row at PREPARE and read from the row afterwards.

A replay that has started may already have deleted listed members, whatever it then replies.

An attempt is over only when its owner said so (the ended mark) or the owner is proven gone
(ABANDONED). Elapsed time alone never counts.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_fence import ErasureAttemptLostError
from menhir.infrastructure.graph_operations_graph_step import (
    InvalidGraphStepRecordError,
    parse_graph_step_record,
)
from menhir.infrastructure.graph_operations_model import (
    SagaWritesPausedError,
    UnresolvedOperationError,
)
from menhir.services.erasure_ended_mark import (
    ENDED,
    NO_MARK_ERRORS,
    EraseRefusedError,
    claim_route,
    flush_pending_ended_marks,
    marking_ended,
    row_owned,
)
from menhir.services.saga_reconcile_outcomes import DRIFTED, REPLAYED, SKIPPED, STALE

if TYPE_CHECKING:
    from menhir.infrastructure.graph_operations import GraphOperationsJournal

logger = logging.getLogger(__name__)

# None of these is a success reason (``DELETION_SUCCEEDED_REASONS``).
OTHER_ERASE_UNFINISHED = "other_erase_unfinished"
ERASE_NEEDS_OPERATOR = "erase_needs_operator"
ERASE_IN_PROGRESS = "erase_in_progress"
#: A single-memory erase refused while an erase of its namespace is unfinished.
NAMESPACE_ERASE_UNFINISHED = "namespace_erase_unfinished"

#: The ``mode`` a namespace erase stores in its request. A reset is not an erase (ADR 0028
#: decision 5).
ERASE_MODE = "erase"
RESET_MODE = "reset"

_MESSAGES = {
    NAMESPACE_ERASE_UNFINISHED: (
        "Erase {op_id} of this memory's namespace is unfinished, so this memory was not erased. "
        "Try again later."
    ),
    OTHER_ERASE_UNFINISHED: (
        "An unfinished erase of this namespace does not match this request (it has a different "
        "scope, or only one of the two is a reset): erase {op_id}. This request deleted nothing. "
        "Menhir retries that erase automatically unless it needs an operator. Send this request "
        "again once it has finished."
    ),
    ERASE_NEEDS_OPERATOR: (
        "An operator must finish erase {op_id}: `menhir saga complete-erasure {op_id} --by NAME` "
        "shows the plan, and `--apply` runs it. Writes in the namespace may stay blocked until "
        "then. `--apply` may need `--include-newer`; the plan says so."
    ),
    ERASE_IN_PROGRESS: "Erase {op_id} is in progress. Send the request again later.",
}

_UNRESOLVED_STATES = ("PREPARED", "NEEDS_REVIEW")


@dataclass(frozen=True)
class Resend:
    """One repeated namespace erase request and what the coordinator lends it."""

    journal: GraphOperationsJournal
    group_id: str
    namespace: str | None
    #: This request's mode, ``ERASE_MODE`` or ``RESET_MODE``.
    mode: str
    #: ``ErasureCoordinator.replay_prepared_row``.
    replay: Callable[..., tuple[str, dict[str, Any]]]
    #: Attaches the caller's text to a failed replay; reads the fence, so it runs before the mark.
    note_unfinished: Callable[[str, Exception], None]
    #: One normal new erase of the same request, which only reports a further conflict.
    #: Called with ``carried_reasons=`` when a replay finished incomplete reasons.
    erase_again: Callable[..., dict[str, Any]]
    incomplete_reason: str
    #: The reasons of a new erase that ran, which an earlier incomplete result is added to.
    ran_reasons: frozenset[str]


def unfinished_reply(reason: str, op_id: str) -> dict[str, Any]:
    return {
        "reason": reason,
        "op_id": op_id,
        "diagnostics": {"message": _MESSAGES[reason].format(op_id=op_id)},
    }


#: ``reason`` of an erase whose PREPARE failed (``erasure_coordinator.PREPARE_FAILED``).
_PREPARE_FAILED = "prepare_failed"
#: No "nothing was deleted": a re-send's new erase can fail here after a replay deleted data.
_COULD_NOT_START = "The erase could not start. Send the request again later."


def raise_if_refused(outcome: Mapping[str, Any]) -> None:
    """Raise :class:`EraseRefusedError` for a reply saying the erase could not start or go on."""
    reason = str(outcome.get("reason") or "")
    if reason == _PREPARE_FAILED:
        raise EraseRefusedError(_COULD_NOT_START, reason=reason)
    if reason in _MESSAGES:
        raise EraseRefusedError(
            outcome["diagnostics"]["message"], reason=reason, op_id=outcome["op_id"]
        )


def describe_unfinished(conflict: UnresolvedOperationError) -> dict[str, Any]:
    """The reply for a conflict that is only reported, never acted on."""
    reason = ERASE_NEEDS_OPERATOR if conflict.state == "NEEDS_REVIEW" else ERASE_IN_PROGRESS
    return unfinished_reply(reason, conflict.op_id)


def resend_unfinished(conflict: UnresolvedOperationError, *, resend: Resend) -> dict[str, Any]:
    """Continue the unfinished erase ``conflict`` names, or say why this request cannot."""
    journal, op_id = resend.journal, conflict.op_id
    token = oo.new_claim_token()
    try:
        flush_pending_ended_marks(journal)
        row = journal.get(op_id)
        finished = row is None or row["state"] not in _UNRESOLVED_STATES
        if not finished:
            refusal = _refusal(row, resend)
            if refusal is not None:
                return unfinished_reply(refusal, op_id)
            if not _claim(journal, row, token):
                # Lost to another attempt (or nothing to claim). Never follow that with a new
                # erase: the winner is working on the row, or just finished it for its caller.
                return unfinished_reply(ERASE_IN_PROGRESS, op_id)
    except Exception as exc:  # noqa: BLE001
        # Nothing has run yet. The caller gets fixed text, never the exception's.
        logger.warning("erasure %s: re-send could not claim: %s", op_id, type(exc).__name__)
        return unfinished_reply(ERASE_IN_PROGRESS, op_id)
    if finished:
        return resend.erase_again()
    return _replay_claimed(op_id, token, resend)


def _refusal(row: Mapping[str, Any], resend: Resend) -> str | None:
    """Why this request may not continue ``row``, judged from the row alone."""
    request = _stored_request(row, resend.group_id)
    if request is None:
        return ERASE_NEEDS_OPERATOR
    scope = normalize_namespace(request["scoped_namespace"] or resend.group_id)
    if scope != normalize_namespace(resend.namespace or resend.group_id):
        return OTHER_ERASE_UNFINISHED
    if row["state"] == "NEEDS_REVIEW":
        return ERASE_NEEDS_OPERATOR
    mode = stored_mode(request)
    if mode is None:
        return ERASE_NEEDS_OPERATOR
    if mode != resend.mode:
        return OTHER_ERASE_UNFINISHED
    return None


def stored_mode(request: Mapping[str, Any]) -> str | None:
    """The mode of a stored request, or ``None`` when the stored value cannot be read.

    A request with no ``mode`` key is from before the mode was stored, so it is an erase.
    """
    if "mode" not in request:
        return ERASE_MODE
    mode = request["mode"]
    # Type first: an unhashable stored value must read as unreadable, not raise.
    return mode if isinstance(mode, str) and mode in (ERASE_MODE, RESET_MODE) else None


def _stored_request(row: Mapping[str, Any], group_id: str) -> dict[str, Any] | None:
    """The unfinished erase's request, or ``None`` when its scope cannot be read.

    Checked before the caller normalises: ``normalize_namespace`` turns a missing value into the
    default namespace, which must never count as a match.
    """
    try:
        request = json.loads(str(row.get("request_json") or ""))
    except (ValueError, RecursionError):
        return None
    if not isinstance(request, dict) or request.get("namespace") != group_id:
        return None
    scoped = request.get("scoped_namespace")
    if "scoped_namespace" not in request or not (scoped is None or isinstance(scoped, str)):
        return None
    return request


def _claim(journal: GraphOperationsJournal, row: Mapping[str, Any], token: str) -> bool:
    """Take the row only if its owner marked the attempt ended or is proven gone."""
    op_id = row["op_id"]
    try:
        route = claim_route(row)
        if route == ENDED:
            return journal.claim_ended_erasure(op_id, owner_token=token, ignore_delay=True)
        if route == oo.ABANDONED:
            return journal.claim_abandoned_operation(
                op_id, owner_token=token, check_writes_allowed=True
            )
    except SagaWritesPausedError:
        return False  # recovery holds the gate; nothing was claimed
    return False


def _replay_claimed(op_id: str, token: str, resend: Resend) -> dict[str, Any]:
    """Replay the row this request now owns, and turn the outcome into the caller's reply."""
    report: dict[str, Any] = {}
    try:
        with marking_ended(
            resend.journal,
            op_id,
            owner_token=token,
            before_mark=partial(resend.note_unfinished, op_id),
            count_failure=False,
        ):
            row = resend.journal.get(op_id) or {"op_id": op_id}
            recorded = _graph_step_recorded(row)
            outcome, diagnostics = resend.replay(row, owner_token=token, report=report)
    except (*NO_MARK_ERRORS, ErasureAttemptLostError) as exc:
        # A lost fence entry on a row this request still owns is an ordinary, marked failure.
        if isinstance(exc, ErasureAttemptLostError) and row_owned(resend.journal, op_id, token):
            raise
        logger.warning("erasure %s: re-send lost the row: %s", op_id, type(exc).__name__)
        return unfinished_reply(ERASE_IN_PROGRESS, op_id)

    if outcome == DRIFTED:
        return unfinished_reply(ERASE_NEEDS_OPERATOR, op_id)
    if outcome == REPLAYED and not recorded:
        return report
    # The graph delete of this erase ran before this request (or there was nothing left to run),
    # so memories stored since are still there: only a new erase can report them gone.
    if outcome not in (REPLAYED, SKIPPED, STALE) or not _committed(resend.journal, op_id):
        return unfinished_reply(ERASE_IN_PROGRESS, op_id)
    earlier = diagnostics.get("incomplete_reasons")
    if earlier:
        result = resend.erase_again(carried_reasons=earlier)
    else:
        result = resend.erase_again()
    return _keeping_incomplete(result, earlier, resend)


def _committed(journal: GraphOperationsJournal, op_id: str) -> bool:
    """A row that cannot be read is not known to be committed."""
    try:
        return (journal.get(op_id) or {}).get("state") == "COMMITTED"
    except Exception as exc:  # noqa: BLE001
        logger.warning("erasure %s: re-send could not re-read: %s", op_id, type(exc).__name__)
        return False


def _graph_step_recorded(row: Mapping[str, Any]) -> bool:
    """A damaged record is not a recorded step; the replay quarantines it."""
    try:
        return parse_graph_step_record(row.get("erasure_graph_step")) is not None
    except InvalidGraphStepRecordError:
        return False


def _keeping_incomplete(
    result: dict[str, Any], earlier: list[str] | None, resend: Resend
) -> dict[str, Any]:
    """Keep what the finished erase left incomplete: the new one does not measure it again."""
    if not earlier or result.get("reason") not in resend.ran_reasons:
        return result
    return {
        **result,
        "reason": resend.incomplete_reason,
        "incomplete_reasons": list(
            dict.fromkeys([*earlier, *(result.get("incomplete_reasons") or [])])
        ),
    }
