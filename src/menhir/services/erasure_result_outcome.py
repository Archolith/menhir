"""Final erasure result written to an EXPLICIT_ERASURE journal row (Unit 2).

The stored result carries fixed base and reason codes, a ``resumed`` flag and the claim token
only (P4). A first run stores what it computed before it commits; a replay that skips the purge
stores only what it could re-derive and marks itself ``resumed``. Late-twin amendments are best
effort: saving a result never stops or fails an erase (P3).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from functools import partial

from menhir.domain.erasure import (
    SAVED_QUERIES_UNCHECKED,
    only_saved_queries_unchecked,
    own_erase_id,
)
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_erasure_result import ErasureResult

logger = logging.getLogger(__name__)

_LATE_TWIN_ERASE_FAILED = "late_twin_erase_failed"
_REPLAY_ERASED = "erased"
_REPLAY_COMPLETED_ON_RETRY = "completed_on_retry"


def _size(derived: Mapping[str, object], key: str) -> int:
    value = derived.get(key)
    return len(value) if isinstance(value, (list, tuple, set, frozenset)) else 0


def _number(derived: Mapping[str, object], key: str) -> int:
    value = derived.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _strings(derived: Mapping[str, object], key: str) -> list[str]:
    value = derived.get(key)
    if not isinstance(value, (list, tuple, set, frozenset)):
        return []
    out: list[str] = []
    for item in value:
        text = str(item)
        if item and text not in out:
            out.append(text)
    return out


def derived_summary(derived: Mapping[str, object]) -> dict[str, object]:
    """The derived-cleanup counters reported in the reply; the stored result keeps no counts."""
    return {
        "entities_deleted": _size(derived, "entities_deleted"),
        "entities_flagged": _size(derived, "entities_flagged"),
        "edges_deleted": _size(derived, "edges_deleted"),
        "edges_flagged": _size(derived, "edges_flagged"),
        "unknown_provenance": _number(derived, "unknown_provenance"),
        "conflicts_deleted": _number(derived, "conflicts_deleted"),
        "twin_missing": bool(derived.get("twin_missing")),
        "merge_audits_tombstoned": _number(derived, "merge_audits_tombstoned"),
        "merge_audits_unscrubbed": _number(derived, "merge_audits_unscrubbed"),
        "leftover_views_scrubbed": _number(derived, "leftover_views_scrubbed"),
        "leftover_notes_deleted": _number(derived, "leftover_notes_deleted"),
        "reread_blocked_sources": _strings(derived, "reread_blocked_sources"),
    }


def derived_changed(summary: Mapping[str, object]) -> bool:
    """Whether this run's graph work removed or hid any derived data."""
    return any(
        int(summary.get(key) or 0) > 0
        for key in (
            "entities_deleted",
            "entities_flagged",
            "edges_deleted",
            "edges_flagged",
            "conflicts_deleted",
            "merge_audits_tombstoned",
            "leftover_views_scrubbed",
            "leftover_notes_deleted",
        )
    )


def derived_reason_codes(derived: Mapping[str, object]) -> list[str]:
    """The graph-step reason codes derivable from a run's derived-cleanup accumulator."""
    reasons: list[str] = []
    if _number(derived, "unknown_provenance") > 0:
        reasons.append("unknown_provenance")
    if _number(derived, "merge_audits_unscrubbed") > 0:
        reasons.append("merge_audits_unscrubbed")
    if derived.get("twin_missing"):
        reasons.append("twin_missing")
    if _number(derived, "late_held") > 0:
        reasons.append("entity_held_by_other_operation")
    return reasons


def verification_reasons(
    stranded: Mapping[str, int],
    stranded_known: bool,
    wal_checkpoint_complete: bool,
    observations_dropped: bool,
) -> list[str]:
    """Reason codes for the checks that follow a purge."""
    return [
        why
        for flag, why in (
            (stranded, "unaddressable_content"),
            (not stranded_known, "unaddressable_census_failed"),
            (not wal_checkpoint_complete, "wal_checkpoint_incomplete"),
            (not observations_dropped, "observation_drop_failed"),
        )
        if flag
    ]


def _base_reason(
    graph_deleted: int,
    records_matched: bool,
    changed: bool,
    *,
    erased: str,
    graph_already_absent: str,
    nothing_to_erase: str,
) -> str:
    if graph_deleted:
        return erased
    if records_matched:
        return graph_already_absent
    if changed:
        return erased
    return nothing_to_erase


def _commit_result(
    base: str,
    incomplete_reasons: Sequence[str],
    carried_reasons: Sequence[str] | None,
    reread_blocked_sources: Sequence[str] = (),
) -> ErasureResult:
    codes = tuple(dict.fromkeys([*incomplete_reasons, *(carried_reasons or ())]))
    return ErasureResult(
        base=base,
        codes=codes,
        resumed=False,
        reread_blocked_sources=tuple(dict.fromkeys(reread_blocked_sources)),
    )


def finish_erasure_outcome(
    *,
    graph_deleted: int,
    records_matched: bool,
    derived: Mapping[str, object],
    incomplete_reasons: list[str],
    release_fence: bool,
    stranded: Mapping[str, int],
    stranded_known: bool,
    wal_checkpoint_complete: bool,
    observations_dropped: bool,
    saved_queries_unchecked: bool,
    carried_reasons: Sequence[str] | None,
    erased: str,
    erased_incomplete: str,
    graph_already_absent: str,
    nothing_to_erase: str,
) -> tuple[str, dict[str, object], ErasureResult]:
    """Compute the reply reason and the result stored with the commit, before committing."""
    summary = derived_summary(derived)
    base = _base_reason(
        graph_deleted,
        records_matched,
        derived_changed(summary),
        erased=erased,
        graph_already_absent=graph_already_absent,
        nothing_to_erase=nothing_to_erase,
    )
    incomplete_reasons.extend(derived_reason_codes(derived))
    if release_fence or incomplete_reasons or base in (erased, graph_already_absent):
        incomplete_reasons.extend(
            verification_reasons(
                stranded, stranded_known, wal_checkpoint_complete, observations_dropped
            )
        )
        if saved_queries_unchecked:
            incomplete_reasons.append(SAVED_QUERIES_UNCHECKED)
    blocked = summary["reread_blocked_sources"]
    result = _commit_result(
        base,
        incomplete_reasons,
        carried_reasons,
        blocked if isinstance(blocked, list) else (),
    )
    return (erased_incomplete if incomplete_reasons else base), summary, result


def _replay_base(read_record: Callable[[], Mapping[str, object] | None]) -> str:
    try:
        record = read_record()
    except Exception:  # noqa: BLE001 - saving a result never fails a replay
        return _REPLAY_COMPLETED_ON_RETRY
    if record is None:
        return _REPLAY_COMPLETED_ON_RETRY
    deleted = record.get("graph_deleted")
    if isinstance(deleted, bool) or not isinstance(deleted, int):
        return _REPLAY_COMPLETED_ON_RETRY
    return _REPLAY_ERASED if deleted > 0 else _REPLAY_COMPLETED_ON_RETRY


def replay_erasure_result(
    read_record: Callable[[], Mapping[str, object] | None],
    reasons: Sequence[str],
    reread_blocked_sources: Sequence[str] = (),
) -> ErasureResult:
    """The result of a replay that skipped the purge: re-derived codes and ``resumed``."""
    return ErasureResult(
        base=_replay_base(read_record),
        codes=tuple(dict.fromkeys(reasons)),
        resumed=True,
        reread_blocked_sources=tuple(dict.fromkeys(reread_blocked_sources)),
    )


def _follow_reasons(follow: Mapping[str, object]) -> list[str]:
    value = follow.get("incomplete_reasons")
    if not isinstance(value, (list, tuple)):
        return []
    return [code for code in value if isinstance(code, str)]


def amend_erasure_result(
    journal: GraphOperationsJournal,
    op_id: str,
    *,
    add: Sequence[str] = (),
    remove: Sequence[str] = (),
) -> None:
    """Best-effort amend: log only the op id and exception type, never fail the erase."""
    try:
        journal.amend_erasure_result(op_id, add=list(add), remove=list(remove))
    except Exception as exc:
        logger.warning(
            "erasure %s: erasure result amend failed: %s", op_id, type(exc).__name__
        )


def mark_late_twin_pending(journal: GraphOperationsJournal, op_id: str) -> None:
    """Keep the pessimistic late-twin code on the original row before the follow-up runs."""
    amend_erasure_result(journal, op_id, add=(_LATE_TWIN_ERASE_FAILED,))


def record_late_twin_follow_up(
    journal: GraphOperationsJournal,
    op_id: str,
    follow: Mapping[str, object],
    *,
    finished: bool,
) -> None:
    """One amend after the follow-up: drop the failure code only when it finished, add its codes."""
    amend_erasure_result(
        journal,
        op_id,
        # Add the failure code again in case the first amend did not land.
        add=[*_follow_reasons(follow), *(() if finished else (_LATE_TWIN_ERASE_FAILED,))],
        remove=() if not finished else (_LATE_TWIN_ERASE_FAILED,),
    )


def erase_late_twin(
    journal: GraphOperationsJournal,
    graph_adapter: object,
    node_uuid: str,
    outcome: Mapping[str, object],
    *,
    erase: Callable[[], dict[str, object]],
    erased_incomplete: str,
    succeeded: frozenset[str],
) -> dict[str, object]:
    """Erase a twin flagged after the targets were resolved, and fold it into the reply.

    The erase in ``outcome`` is already committed, so a graph error here must not lose its id: it
    comes back as ``late_twin_erase_failed`` on that erase. A follow-up that failed with its own
    notice still raises, because that notice names the erase that is unfinished.
    """
    op_id = own_erase_id(outcome)
    pending = getattr(graph_adapter, "erasure_compensation_pending", None)
    if not callable(pending):
        return dict(outcome)
    try:
        if not pending(node_uuid):
            return dict(outcome)
        if op_id is not None:
            mark_late_twin_pending(journal, op_id)
        follow = erase()
    except Exception as exc:
        if op_id is None or getattr(exc, "erasure_notice", None) is not None:
            raise
        logger.warning("erasure %s: late twin check failed: %s", op_id, type(exc).__name__)
        mark_late_twin_pending(journal, op_id)
        return _late_twin_unknown(outcome, erased_incomplete=erased_incomplete)
    finished = follow.get("reason") in succeeded or only_saved_queries_unchecked(follow)
    clear = getattr(graph_adapter, "clear_erasure_compensation", None)
    if callable(clear) and finished:
        try:
            clear(node_uuid)  # otherwise the flag stays, and the sweep tries again
        except Exception as exc:
            if op_id is None:
                raise
            # The twin is gone; only its flag is left, so the result does not change.
            logger.warning("erasure %s: twin flag not cleared: %s", op_id, type(exc).__name__)
    if op_id is not None:
        record_late_twin_follow_up(journal, op_id, follow, finished=finished)
    # CF-325: a follow-up that is itself erased_incomplete left residue; the outer reply
    # must not stay a success class over it.
    return late_twin_outcome(
        outcome, follow, finished=finished,
        erased_incomplete=erased_incomplete, succeeded=succeeded,
    )


def erase_late_twins(
    journal: GraphOperationsJournal,
    graph_adapter: object,
    targets: Sequence[str],
    outcome: Mapping[str, object],
    *,
    erase: Callable[[str], dict[str, object]],
    erased_incomplete: str,
    succeeded: frozenset[str],
) -> dict[str, object]:
    """Follow up a late twin on every erased target: one erase can cover several queue nodes.

    Stops at the first follow-up that did not finish, so a later one cannot drop its failure
    code; the flags that are left stay for the sweep.
    """
    merged = dict(outcome)
    for target in targets:
        merged = erase_late_twin(
            journal, graph_adapter, target, merged,
            erase=partial(erase, target),
            erased_incomplete=erased_incomplete, succeeded=succeeded,
        )
        if _LATE_TWIN_ERASE_FAILED in _follow_reasons(merged):
            break
    return merged


def _late_twin_unknown(
    outcome: Mapping[str, object], *, erased_incomplete: str
) -> dict[str, object]:
    """The reply when the twin check or its erase could not run."""
    codes = dict.fromkeys([*_follow_reasons(outcome), _LATE_TWIN_ERASE_FAILED])
    return {**outcome, "reason": erased_incomplete, "incomplete_reasons": list(codes)}


def late_twin_outcome(
    outcome: Mapping[str, object],
    follow: Mapping[str, object],
    *,
    finished: bool,
    erased_incomplete: str,
    succeeded: frozenset[str],
) -> dict[str, object]:
    """The outer reply with the late-twin follow-up folded in, unchanged from today."""
    reason = follow.get("reason")
    merged = {**outcome, "late_twin_erased": reason}
    if reason in succeeded:
        return merged
    previous = outcome.get("incomplete_reasons")
    earlier = [code for code in previous if isinstance(code, str)] if isinstance(
        previous, (list, tuple)
    ) else []
    merged["reason"] = erased_incomplete
    merged["incomplete_reasons"] = list(
        dict.fromkeys(
            [
                *earlier,
                *([] if finished else [_LATE_TWIN_ERASE_FAILED]),
                *_follow_reasons(follow),
            ]
        )
    )
    return merged
