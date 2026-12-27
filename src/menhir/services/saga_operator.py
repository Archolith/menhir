"""Operator logic for stranded saga rows (#427 fix B). Plain dicts out, no Typer.

Every function takes the journal, the kind->handler mapping and the reconciliation gate as
parameters so tests can inject fakes. Writes happen only in ``attest``, ``resolve(apply=True)``,
``clear_review`` and ``complete_erasure(apply=True)``; ``list_operations``, ``show_operation`` and a
dry-run ``resolve`` or ``complete_erasure`` write nothing.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.graph_operations_graph_step import graph_step_record_is_invalid
from menhir.infrastructure.graph_operations_model import GraphOperationError
from menhir.infrastructure.graph_operations_namespace_block import NAMESPACE_KEY_PREFIX
from menhir.infrastructure.graph_operations_transitions import StaleTransitionError
from menhir.infrastructure.telemetry.helpers import connect_telemetry_db
from menhir.services.erasure_lost_inventory import (
    effective_subjects,
    erasable_subjects,
    missing_name_kind,
)
from menhir.services.erasure_request import EraseName
from menhir.services.saga_reconcile_outcomes import (
    REPLAYED,
    SKIPPED,
    WOULD_FAIL,
    WOULD_MARK_ALREADY_APPLIED,
    WOULD_NEEDS_REVIEW,
    WOULD_REPLAY,
    WOULD_RESTORE,
)

if TYPE_CHECKING:
    from menhir.infrastructure.graph_operations import GraphOperationsJournal
    from menhir.services.erasure_coordinator import ErasureCoordinator

ERASURE_KIND = "EXPLICIT_ERASURE"
_DELETE_KINDS = frozenset({"ENTITY_DELETE", "SESSION_TTL_DELETE", "DECAY_DELETE"})
_LIST_STATES = ("PREPARED", "NEEDS_REVIEW")


def _refuse(reason: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "refused": True, "reason": reason, **extra}


def _ownership(row: Mapping[str, Any]) -> str:
    return oo.classify_ownership(dict(row))


def _claim_history(journal: Any, op_id: str) -> list[dict[str, Any]]:
    with connect_telemetry_db(journal.db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT claim_token, claim_kind, claimed_at FROM graph_operation_claims "
            "WHERE op_id = ? ORDER BY rowid",
            (op_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def list_operations(journal: Any, *, state: str | None = None) -> dict[str, Any]:
    states = (state,) if state else _LIST_STATES
    out: list[dict[str, Any]] = []
    for st in states:
        for row in journal.list_by_state(st):
            out.append(
                {
                    "op_id": row.get("op_id"),
                    "kind": row.get("operation_kind"),
                    "state": row.get("state"),
                    "ownership": _ownership(row),
                    "attempt_count": row.get("attempt_count"),
                    "last_error": row.get("last_error"),
                }
            )
    return {"ok": True, "operations": out}


def show_operation(journal: Any, handlers: Mapping[str, Any], op_id: str) -> dict[str, Any]:
    row = journal.get(op_id)
    if row is None:
        return _refuse(f"no such operation {op_id!r}")
    result: dict[str, Any] = {
        "ok": True,
        "row": row,
        "claims": _claim_history(journal, op_id),
        "ownership": _ownership(row),
        "verdict": None,
    }
    handler = handlers.get(row.get("operation_kind"))
    if row.get("state") == "PREPARED" and hasattr(handler, "classify_prepared_row"):
        outcome, diag = handler.classify_prepared_row(row)
        result["verdict"] = {"outcome": outcome, "diag": diag}
    return result


def attest(journal: Any, op_id: str, *, owner_token: str, by: str) -> dict[str, Any]:
    if not (by or "").strip():
        return _refuse("--by is required")
    if not (owner_token or "").strip():
        return _refuse("--owner-token is required")
    recorded = bool(
        journal.attest_owner_death(op_id, attested_by=by, expected_owner_token=owner_token)
    )
    if not recorded:
        return _refuse(
            "attestation not recorded (row not PREPARED, lease still live, or owner token "
            "differs from the one given)",
            op_id=op_id,
            recorded=False,
        )
    return {"ok": True, "op_id": op_id, "recorded": True}


def _is_before_state(kind: str, row: Mapping[str, Any], outcome: str, diag: Mapping[str, Any]) -> bool:
    if outcome in (WOULD_REPLAY, WOULD_RESTORE):
        return True
    if kind in _DELETE_KINDS and outcome == WOULD_NEEDS_REVIEW:
        # The delete handler reports "all targets still present" as NEEDS_REVIEW with every
        # target listed in ``survivors``. That is the before-state; a PARTIAL survivor list is not.
        try:
            targets = {str(t) for t in json.loads(row["request_json"]).get("targets") or []}
        except (TypeError, ValueError, KeyError, AttributeError):
            return False
        survivors = {str(s) for s in diag.get("survivors") or []}
        return bool(targets) and survivors == targets
    return False


_RETRY_SCHEDULE = (
    "(first after about a minute, then less and less often, down to once an hour; after "
    "8 failures the row moves to NEEDS_REVIEW)"
)


def resolve(
    journal: Any,
    handlers: Mapping[str, Any],
    gate: Any,
    op_id: str,
    *,
    by: str,
    apply: bool = False,
) -> dict[str, Any]:
    if not (by or "").strip():
        return _refuse("--by is required")
    row = journal.get(op_id)
    if row is None:
        return _refuse(f"no such operation {op_id!r}")
    if row.get("state") != "PREPARED":
        if (
            row.get("state") == "NEEDS_REVIEW"
            and row.get("operation_kind") == ERASURE_KIND
        ):
            return _refuse(
                "a quarantined erasure must be completed, not resolved: use "
                "`menhir saga complete-erasure`",
                kind=ERASURE_KIND,
            )
        return _refuse(f"row is {row.get('state')}, not PREPARED; use clear-review for NEEDS_REVIEW")
    token = row.get("owner_token")
    if not isinstance(token, str) or not token.strip():
        return _refuse("ownerless row: needs direct repair")
    kind = str(row.get("operation_kind"))
    if kind == ERASURE_KIND:
        return _refuse(
            "a partial erasure must be completed, not abandoned, so resolve does not apply. Menhir "
            f"retries it automatically {_RETRY_SCHEDULE} once the attempt has ended or its owner "
            "is proven gone; after a killed process, attest its claim token (`menhir saga attest`)",
            kind=kind,
        )
    handler = handlers.get(kind)
    if not hasattr(handler, "classify_prepared_row"):
        return _refuse(f"no handler with classify_prepared_row for kind {kind!r}", kind=kind)

    ownership = _ownership(row)
    if ownership != oo.ABANDONED:
        return _refuse(
            f"ownership is {ownership}, not ABANDONED: attest the writer's death first "
            "(only true if that process is gone; restart the server for a row written by the "
            "running one), then resolve",
            ownership=ownership,
        )

    outcome, diag = handler.classify_prepared_row(row)
    planned = _planned_close(kind, row, by, outcome, diag)
    report: dict[str, Any] = {
        "ok": True,
        "op_id": op_id,
        "kind": kind,
        "outcome": outcome,
        "planned": planned["action"],
        "applied": False,
    }
    if not apply:
        return report

    if not gate.acquire():
        return _refuse("reconciliation gate is held by another process", op_id=op_id)
    try:
        claim = oo.new_claim_token()
        if not journal.claim_abandoned_operation(op_id, owner_token=claim):
            return _refuse("claim failed (row no longer abandoned or already claimed)", op_id=op_id)
        try:
            outcome, diag = handler.classify_prepared_row(journal.get(op_id) or row)
            planned = _planned_close(kind, row, by, outcome, diag)
            action = planned["action"]
            if action == "COMMITTED":
                journal.mark_committed(op_id, owner_token=claim, after_graph_work=False)
            elif action == "FAILED":
                journal.mark_failed(op_id, owner_token=claim, reason=planned["reason"])
            else:
                journal.mark_needs_review(
                    op_id, owner_token=claim, observed_error=planned["reason"]
                )
        except Exception as exc:  # noqa: BLE001 -- the claim must not strand the row
            # The row is now claimed by this short-lived process, and the claim cleared the
            # attestation: left PREPARED it would read as a live owner and block a live boot.
            error = f"operator {by}: resolve failed after the claim: {type(exc).__name__}: {exc}"
            try:
                journal.mark_needs_review(op_id, owner_token=claim, observed_error=error)
                quarantined = True
            except Exception:  # noqa: BLE001
                quarantined = False
            return _refuse(error, op_id=op_id, claim_token=claim, quarantined=quarantined)
        report.update(outcome=outcome, planned=action, applied=True, claim_token=claim)
        return report
    finally:
        gate.release()


def _planned_close(
    kind: str, row: Mapping[str, Any], by: str, outcome: str, diag: Mapping[str, Any]
) -> dict[str, str]:
    if outcome == WOULD_MARK_ALREADY_APPLIED:
        return {"action": "COMMITTED", "reason": ""}
    if outcome == WOULD_FAIL:
        return {"action": "FAILED", "reason": f"operator {by} closed: {diag.get('observed_error')}"}
    if _is_before_state(kind, row, outcome, diag):
        return {"action": "FAILED", "reason": f"operator {by} closed: graph at before-state"}
    return {
        "action": "NEEDS_REVIEW",
        "reason": f"operator {by}: {diag.get('observed_error') or outcome}",
    }


def clear_review(journal: Any, op_id: str, *, to_state: str, by: str) -> dict[str, Any]:
    if not (by or "").strip():
        return _refuse("--by is required")
    try:
        # Inside the try: a row with an unreadable column is refused, not a crash.
        kind = (journal.get(op_id) or {}).get("operation_kind")
        journal.clear_needs_review(op_id, to_state=to_state, operator=by)
    except (GraphOperationError, StaleTransitionError) as exc:
        return _refuse(str(exc), op_id=op_id, to_state=to_state)
    result = {"ok": True, "op_id": op_id, "to_state": to_state, "operator": by}
    if to_state == "COMMITTED" and kind == ERASURE_KIND:
        result["warning"] = _CLOSED_UNFINISHED_WARNING
    return result


_CLOSED_UNFINISHED_WARNING = (
    "this erase was closed without finishing its purge, so some text may remain; writes are open "
    "again within a few minutes, while the server is running"
)


def _refuse_unquarantined(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """Refusal for a row that is not a NEEDS_REVIEW erasure, or None."""
    kind = str(row.get("operation_kind"))
    state = row.get("state")
    if kind != ERASURE_KIND:
        reason = f"row is kind {kind!r}, not {ERASURE_KIND}; complete-erasure is erasure-only"
    elif state == "PREPARED":
        reason = (
            "row is PREPARED, not quarantined: complete-erasure does not apply. Menhir retries it "
            f"automatically {_RETRY_SCHEDULE} once the attempt has ended or its owner is proven "
            "gone; live replay at startup can also finish it. After a killed command, attest the "
            "claim token once it has exited (`menhir saga attest`); no restart is needed. If a "
            "retry meets a memory the erase never listed, the row moves to NEEDS_REVIEW"
        )
    elif state != "NEEDS_REVIEW":
        reason = f"row is {state}, not NEEDS_REVIEW; only a quarantined erasure can be completed"
    else:
        return None
    return _refuse(reason, kind=kind)


_UNRECORDED_MEMBERS_WARNING = (
    "{n} memor{y} in the namespace {are} not in this erase's recorded subjects: they were stored "
    "after the erase ran, so finishing it deletes them too; re-run with --include-newer to do so"
)
_UNREADABLE_MEMBERSHIP_REFUSAL = (
    "namespace membership could not be read, so the erase cannot be finished safely now"
)
_UNRECORDED_ERASE_REFUSAL = (
    "this erase was made by an older version or stopped before its delete was recorded, or "
    "the record is damaged, so "
    "finishing it deletes everything now in the namespace, including {n} memories stored since; "
    "re-run with --include-newer to delete them as well"
)
_UNRECORDED_ERASE_REFUSAL_UNKNOWN_N = (
    "this erase was made by an older version or stopped before its delete was recorded, or "
    "the record is damaged, so "
    "finishing it deletes everything now in the namespace, including memories stored since; "
    "re-run with --include-newer to delete them as well"
)

_DAMAGED_RECORD_WARNING = (
    "this erase's graph-step record is damaged: --apply repeats the graph delete, unless the purge had "
    "already finished, and always reports the erase as incomplete"
)

_NAME_MISMATCH_REFUSAL = (
    "the name given does not match this erase row: a memory row takes --memory (its target) and a "
    "namespace erase row takes --namespace"
)
_DAMAGED_MEMORY_NAME_NEEDED = (
    "this erase's stored request is damaged: re-run with --memory UUID to finish it"
)
_DAMAGED_NAMESPACE_NAME_NEEDED = (
    "this erase's stored request is damaged: re-run with --namespace NAME to finish it"
)
_MISSING_SUBJECTS_MEMORY_NEEDED = (
    "subject inventory is missing: this erase's recorded subjects are missing: "
    "re-run with --memory UUID to finish it"
)
_MISSING_SUBJECTS_NAMESPACE_NEEDED = (
    "subject inventory is missing: this erase's recorded subjects are missing: "
    "re-run with --namespace NAME to finish it"
)
_MISSING_SUBJECTS_NAME_NEEDED = {
    "memory": _MISSING_SUBJECTS_MEMORY_NEEDED,
    "namespace": _MISSING_SUBJECTS_NAMESPACE_NEEDED,
}
_NAMED_MEMORY_UNSCOPED_WARNING = (
    "the matching name resolves to no single namespace, so this finish is not limited to one namespace"
)
_MOVED_TARGETS_WARNING = (
    "part of this erase is now outside its namespace, and this finish erases it there: "
)
_OUTSIDE_NAMESPACE_HINT = (
    "; part of this erase may now be in a namespace the erase was not allowed to touch. To erase it "
    "there too, run this command again with --memory UUID, the memory the erase was for; without "
    "--apply it lists what would be erased where"
)
_BLANK_NAME_REFUSAL = "--memory and --namespace must not be blank"


def _given_but_blank(value: str | None) -> bool:
    """True for a name option that was given but holds no text."""
    return value is not None and not value.strip()


def _erase_name(
    memory: str | None, namespace: str | None, *, context: dict[str, Any]
) -> tuple[EraseName | None, dict[str, Any] | None]:
    """``(named, refusal)`` for the operator's name; a given but blank option is refused."""
    if _given_but_blank(memory) or _given_but_blank(namespace):
        return None, _refuse(_BLANK_NAME_REFUSAL, **context)
    if not memory and not namespace:
        return None, None
    return EraseName(memory=memory or None, namespace=namespace or None), None


def _supports_named(handler: object) -> bool:
    return callable(getattr(handler, "check_name", None))


def _is_namespace_row(row: Mapping[str, Any]) -> bool:
    target = row.get("target_key")
    return isinstance(target, str) and target.startswith(NAMESPACE_KEY_PREFIX)


def _named_memory_warning(
    handler: ErasureCoordinator, op_id: str, named: EraseName
) -> str | None:
    """What finishing by this name reaches outside the erase's namespace, or None."""
    reach = handler.named_memory_reach(op_id, named=named)
    if reach is None:
        return _NAMED_MEMORY_UNSCOPED_WARNING
    if not reach:
        return None
    return _MOVED_TARGETS_WARNING + ", ".join(f"{uuid} in {key}" for uuid, key in reach.items())


def _missing_inventory_name(
    handler: ErasureCoordinator, row: Mapping[str, Any], op_id: str
) -> str | None:
    """The name-needed text for a restorable row without one, or None."""
    try:
        recorded = handler.subjects.fetch_subjects(op_id)
    except Exception:  # noqa: BLE001
        return None  # _count_recorded_subjects reports the unreadable inventory
    kind = missing_name_kind(row, recorded)
    return _MISSING_SUBJECTS_NAME_NEEDED.get(kind) if kind is not None else None


def _erase_name_check(
    handler: ErasureCoordinator,
    op_id: str,
    row: Mapping[str, Any],
    named: EraseName | None,
    *,
    apply: bool,
    context: dict[str, Any],
) -> tuple[str | None, dict[str, Any] | None]:
    """``(name_warning, refusal)`` from the handler's check of the name the operator gave."""
    if not _supports_named(handler):
        return None, None
    try:
        damaged, matches = handler.check_name(row, named)
    except Exception as exc:  # noqa: BLE001
        return None, _refuse(f"name check failed: {type(exc).__name__}", **context)
    if named is not None and not matches:
        return None, _refuse(_NAME_MISMATCH_REFUSAL, **context)
    if damaged and named is None:
        needed = (
            _DAMAGED_NAMESPACE_NAME_NEEDED
            if _is_namespace_row(row)
            else _DAMAGED_MEMORY_NAME_NEEDED
        )
        if apply:
            return None, _refuse(needed, **context)
        return needed, None
    if named is not None and named.memory and not apply:
        try:
            return _named_memory_warning(handler, op_id, named), None
        except Exception as exc:  # noqa: BLE001
            return None, _refuse(f"name check failed: {type(exc).__name__}", **context)
    return None, None


def _resolve_erase_name(
    handler: ErasureCoordinator,
    row: Mapping[str, Any],
    op_id: str,
    *,
    memory: str | None,
    namespace: str | None,
    apply: bool,
    context: dict[str, Any],
) -> tuple[EraseName | None, str | None, dict[str, Any] | None]:
    """``(named, name_warning, refusal)`` for the name the operator gave and the row's inventory."""
    named, refusal = _erase_name(memory, namespace, context=context)
    if refusal is not None:
        return None, None, refusal
    name_warning: str | None = None
    missing_name = _missing_inventory_name(handler, row, op_id) if named is None else None
    if named is None and missing_name is not None:
        # A restorable row with missing inventory names the option it needs first: this takes
        # precedence over the damaged-request message and works when the request is readable.
        if apply:
            return named, name_warning, _refuse(missing_name, **context)
        name_warning = missing_name
    else:
        name_warning, refusal = _erase_name_check(
            handler, op_id, row, named, apply=apply, context=context
        )
        if refusal is not None:
            return named, name_warning, refusal
    return named, name_warning, None


def _finish_erasure_dry_run(
    handler: ErasureCoordinator,
    op_id: str,
    row: Mapping[str, Any],
    named: EraseName | None,
    *,
    context: dict[str, Any],
    subjects_total: int,
    graph_step_finished: bool | None,
    unrecorded_members: int | None,
    namespace_without_record: bool,
    name_warning: str | None,
) -> dict[str, Any]:
    """Classify the quarantined row and report what a real finish would do."""
    try:
        if named is not None and _supports_named(handler):
            outcome, diag = handler.classify_prepared_row(row, named=named)
        else:
            outcome, diag = handler.classify_prepared_row(row)
    except Exception as exc:  # noqa: BLE001
        return _refuse(f"classification failed: {type(exc).__name__}", **context)
    return _dry_run_result(
        context,
        outcome=outcome,
        diag=diag,
        subjects_total=subjects_total,
        graph_step_finished=graph_step_finished,
        unrecorded_members=unrecorded_members,
        newer_members=_newer_members(handler, op_id, named),
        namespace_without_record=namespace_without_record,
        record_damaged=graph_step_record_is_invalid(row.get("erasure_graph_step")),
        name_warning=name_warning,
    )


def _count_recorded_subjects(
    handler: ErasureCoordinator,
    op_id: str,
    row: Mapping[str, Any],
    named: EraseName | None,
) -> tuple[int, str | None]:
    """``(count, refusal)`` over every effective erasable subject, purged or not.

    Replay commits a row with no unpurged subjects, which is right when they were all purged and
    wrong when none was ever recorded. A row whose missing inventory a matching name restores
    counts that restored subject, and a restorable row without a name is not refused here so the
    name-needed warning or refusal reports it instead.
    """
    try:
        recorded = handler.subjects.fetch_subjects(op_id)
    except Exception as exc:  # noqa: BLE001
        return 0, f"subject inventory unreadable: {type(exc).__name__}"
    erasable = erasable_subjects(effective_subjects(row, recorded, named))
    if erasable:
        return len(erasable), None
    if missing_name_kind(row, recorded) is not None:
        return 0, None
    return 0, (
        "subject inventory is missing: the op has no recorded subjects, so there is nothing to "
        "complete from"
    )


def _graph_step_status(
    handler: ErasureCoordinator, op_id: str, named: EraseName | None = None
) -> tuple[bool | None, int | None]:
    """``(graph_step_finished, unrecorded_members)`` from the coordinator, or ``(None, None)``.

    A handler without the status method (older handler, or a test stand-in) reports no step
    information rather than failing the command.
    """
    status = getattr(handler, "namespace_graph_step_status", None)
    if not callable(status):
        return None, None
    if named is None:
        recorded, unrecorded = status(op_id)
    else:
        recorded, unrecorded = status(op_id, named=named)
    return recorded, unrecorded


def _newer_members(
    handler: ErasureCoordinator, op_id: str, named: EraseName | None = None
) -> int | None:
    """Members added by an earlier ``--include-newer`` run; None when it cannot be told."""
    count = getattr(handler, "namespace_newer_members", None)
    if not callable(count):
        return None
    try:
        return count(op_id) if named is None else count(op_id, named=named)
    except Exception:  # noqa: BLE001
        return None


def _newer_warning(newer_members: int | None) -> str | None:
    if not newer_members:
        return None
    one = newer_members == 1
    return (
        f"{newer_members} memor{'y' if one else 'ies'} stored after the erase "
        f"{'was' if one else 'were'} added to it by an earlier --include-newer run and will be "
        "deleted too"
    )


def _member_warning(unrecorded_members: int | None, *, namespace_without_record: bool) -> str | None:
    """The plain warning for a dry run, or None when there is nothing to warn about."""
    if unrecorded_members is None:
        return None
    if unrecorded_members > 0:
        return _UNRECORDED_MEMBERS_WARNING.format(
            n=unrecorded_members,
            y="y" if unrecorded_members == 1 else "ies",
            are="is" if unrecorded_members == 1 else "are",
        )
    if namespace_without_record:
        return (
            "this erase's graph step is not recorded: finishing it deletes everything now in the "
            "namespace; re-run with --include-newer to do so"
        )
    return None


def _refuse_unsafe_finish(
    unrecorded_members: int | None, *, namespace_without_record: bool, include_newer: bool
) -> str | None:
    """The refusal text for an unsafe ``--apply``, or None when the finish may proceed."""
    if unrecorded_members is None:
        return _UNREADABLE_MEMBERSHIP_REFUSAL
    if namespace_without_record and not include_newer:
        if unrecorded_members:
            return _UNRECORDED_ERASE_REFUSAL.format(n=unrecorded_members)
        return _UNRECORDED_ERASE_REFUSAL_UNKNOWN_N
    return None


def complete_erasure(
    journal: GraphOperationsJournal,
    handlers: Mapping[str, Any],
    op_id: str,
    *,
    by: str,
    apply: bool = False,
    include_newer: bool = False,
    memory: str | None = None,
    namespace: str | None = None,
) -> dict[str, Any]:
    """Finish a quarantined EXPLICIT_ERASURE by running the live-replay recovery for its row.

    Does not take the reconciliation gate, which would pause every other saga writer for the whole
    erase; it owns this one row through ``reopen_quarantined_erasure``, as a normal erase does.
    Failures report the exception type only: the text can quote erased content.

    A namespace erase whose graph step is not durably recorded would, on replay, delete the whole
    namespace partition including memories stored since. ``include_newer`` acknowledges that and
    allows the finish; without it such a row is refused.

    ``memory`` or ``namespace`` names the row's target when its stored request is damaged or its
    recorded subjects are missing.
    """
    if not (by or "").strip():
        return _refuse("--by is required")
    row = journal.get(op_id)
    if row is None:
        return _refuse(f"no such operation {op_id!r}")
    refusal = _refuse_unquarantined(row)
    if refusal is not None:
        return refusal
    context = {"op_id": op_id, "kind": ERASURE_KIND}
    handler = handlers.get(ERASURE_KIND)
    if not hasattr(handler, "replay_prepared_row"):
        return _refuse(f"no handler with replay_prepared_row for kind {ERASURE_KIND!r}", **context)

    named, name_warning, refusal = _resolve_erase_name(
        handler,
        row,
        op_id,
        memory=memory,
        namespace=namespace,
        apply=apply,
        context=context,
    )
    if refusal is not None:
        return refusal
    subjects_total, unusable = _count_recorded_subjects(handler, op_id, row, named)
    if unusable is not None:
        return _refuse(unusable, **context)
    try:
        graph_step_finished, unrecorded_members = _graph_step_status(handler, op_id, named)
        namespace_without_record = _is_namespace_erase_without_record(handler, op_id, named)
    except Exception as exc:  # noqa: BLE001
        return _refuse(f"graph-step status unreadable: {type(exc).__name__}", **context)
    if apply:
        unsafe = _refuse_unsafe_finish(
            unrecorded_members,
            namespace_without_record=namespace_without_record,
            include_newer=include_newer,
        )
        if unsafe is not None:
            return _refuse(unsafe, **context)
        return _apply_complete_erasure(
            journal,
            handler,
            op_id,
            by=by,
            replace_invalid_record=graph_step_record_is_invalid(row.get("erasure_graph_step")),
            include_newer=include_newer,
            named=named,
        )
    return _finish_erasure_dry_run(
        handler,
        op_id,
        row,
        named,
        context=context,
        subjects_total=subjects_total,
        graph_step_finished=graph_step_finished,
        unrecorded_members=unrecorded_members,
        namespace_without_record=namespace_without_record,
        name_warning=name_warning,
    )


def _dry_run_result(
    context: dict[str, Any],
    *,
    outcome: str,
    diag: dict[str, Any],
    subjects_total: int,
    graph_step_finished: bool | None,
    unrecorded_members: int | None,
    newer_members: int | None,
    namespace_without_record: bool,
    record_damaged: bool,
    name_warning: str | None = None,
) -> dict[str, Any]:
    """The dry-run result dict, with the damaged-record and membership warnings that apply."""
    result: dict[str, Any] = {
        "ok": True,
        **context,
        "outcome": outcome,
        "diag": diag,
        "applied": False,
        "subjects_total": subjects_total,
        "graph_step_finished": graph_step_finished,
        "unrecorded_members": unrecorded_members,
        "newer_members": newer_members,
    }
    warning = _member_warning(
        unrecorded_members, namespace_without_record=namespace_without_record
    )
    if graph_step_finished is not None and unrecorded_members is None:
        warning = f"{_UNREADABLE_MEMBERSHIP_REFUSAL}; --apply will refuse"
    damaged = _DAMAGED_RECORD_WARNING if record_damaged else None
    warnings = [
        w for w in (damaged, name_warning, warning, _newer_warning(newer_members)) if w
    ]
    if warnings:
        result["warning"] = "; ".join(warnings)
    return result


def _is_namespace_erase_without_record(
    handler: ErasureCoordinator, op_id: str, named: EraseName | None = None
) -> bool:
    """True when ``op_id`` is a namespace erase with no recorded graph step, per the handler."""
    check = getattr(handler, "is_namespace_erase_without_record", None)
    if not callable(check):
        return False
    return bool(check(op_id) if named is None else check(op_id, named=named))


def _apply_complete_erasure(
    journal: GraphOperationsJournal,
    handler: ErasureCoordinator,
    op_id: str,
    *,
    by: str,
    replace_invalid_record: bool = False,
    include_newer: bool = False,
    named: EraseName | None = None,
) -> dict[str, Any]:
    """Claim the quarantined row, replay it, and quarantine it again if the replay raises."""
    token = oo.new_claim_token()
    context = {"op_id": op_id, "kind": ERASURE_KIND}
    refusal = _apply_guard(journal, op_id, token, by=by, context=context)
    if refusal is not None:
        return refusal
    context["claim_token"] = token
    options = {"replace_invalid_record": True} if replace_invalid_record else {}
    if include_newer:
        options["include_newer"] = True
    if named is not None and _supports_named(handler):
        options["named"] = named
    try:
        outcome, diag = handler.replay_prepared_row(
            journal.get(op_id) or {}, owner_token=token, **options
        )
    except BaseException as exc:  # noqa: BLE001 -- Ctrl-C and the claim must not strand the row
        return _restore_needs_review(journal, op_id, token, exc, context)
    report = {**context, "outcome": outcome, "diag": diag, "applied": True}
    return _report_for_outcome(outcome, diag, report)


def _apply_guard(
    journal: GraphOperationsJournal,
    op_id: str,
    token: str,
    *,
    by: str,
    context: dict[str, Any],
) -> dict[str, Any] | None:
    """Re-open the quarantined row for this claim, or return the refusal to report."""
    if journal.reopen_quarantined_erasure(op_id, owner_token=token, operator=by):
        return None
    return _refuse(
        "re-open refused (row no longer NEEDS_REVIEW, or a participant lock is held by another "
        "op)",
        **context,
    )


def _restore_needs_review(
    journal: GraphOperationsJournal,
    op_id: str,
    token: str,
    exc: BaseException,
    context: dict[str, Any],
) -> dict[str, Any]:
    """Quarantine the row again after a failed replay; re-raise a non-Exception (Ctrl-C)."""
    message = f"completion failed: {type(exc).__name__}"
    try:
        journal.mark_needs_review(op_id, owner_token=token, observed_error=message)
    except Exception:  # noqa: BLE001
        message += (
            "; the row could not be moved back to NEEDS_REVIEW. Check `menhir saga show`: if it "
            "is PREPARED, attest this claim token once this command has exited; Menhir then "
            "retries it automatically, no restart needed"
        )
        if isinstance(exc, Exception):
            return _refuse(message, quarantined=False, **context)
        raise exc
    if isinstance(exc, Exception):
        if isinstance(exc, PermissionError):
            message += _OUTSIDE_NAMESPACE_HINT
        return _refuse(message, quarantined=True, **context)
    raise exc


def _report_for_outcome(
    outcome: str, diag: Mapping[str, Any], report: dict[str, Any]
) -> dict[str, Any]:
    """The applied result: complete, closed-but-incomplete, or a refusal for DRIFTED/STALE."""
    if outcome in (REPLAYED, SKIPPED):
        incomplete = list(diag.get("incomplete_reasons") or [])
        if incomplete or diag.get("reason") == "erased_incomplete":
            return {
                "ok": False,
                **report,
                "row_closed": True,
                "complete": False,
                "incomplete_reasons": incomplete,
                "statement": "the row is closed but some text may remain",
            }
        return {"ok": True, "complete": True, **report}
    # DRIFTED: the coordinator quarantined the row again. STALE: another owner finished it.
    return _refuse(f"completion outcome {outcome}: {diag.get('observed_error') or diag}", **report)
