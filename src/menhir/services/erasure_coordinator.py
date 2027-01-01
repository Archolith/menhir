"""Explicit erasure as a durable cross-store saga (CF-165).

Neo4j and the SQLite sidecar cannot commit one transaction together, so explicit erasure is
journaled. Subject membership is captured before graph deletion; PREPARE and the durable subject
inventory commit atomically; the graph and sidecar are then erased; addressable residue is verified
before COMMIT. A PREPARED operation is therefore resumable after a crash without rediscovering
subjects from a graph that may already be gone.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
import uuid as uuidlib
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import Any, Callable, Iterable, Iterator, Mapping

from menhir.domain.erasure import SAVED_QUERIES_UNCHECKED
from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.graph_backend import (
    GraphOperationNotImplemented,
    SagaOwnershipRevoked,
)
from menhir.infrastructure.erasure_attempt_guard import (
    ErasureAttempt,
    ErasureTargetMovedError,
)
from menhir.infrastructure.erasure_fence import (
    ErasureAttemptLostError,
    ErasureFenceRepository,
    SealResult,
)
from menhir.infrastructure.namespace_erase_members import (
    ErasureUnlistedMembersError,
    NamespaceMembers,
    member_hash,
)
from menhir.infrastructure.erasure_receipts import merge_receipt_nodes, receipt_unknown
from menhir.infrastructure.erasure_subjects import (
    ErasureSubjectStore,
    release_flagged_survivors,
)
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_erasure_result import (
    decode_stored_erasure_result,
    read_erasure_result,
)
from menhir.infrastructure.graph_operations_model import UnresolvedOperationError
from menhir.infrastructure.graph_operations_namespace_block import (
    NAMESPACE_KEY_PREFIX,
    NamespaceEraseUnfinishedError,
)
from menhir.infrastructure.graph_operations_graph_step import (
    RECORD_INVALID_REASON,
    InvalidGraphStepRecordError,
    bounds_from_record,
    graph_step_record_is_invalid,
    parse_graph_step_record,
)
from menhir.infrastructure.telemetry import connect_telemetry_db
from menhir.infrastructure.telemetry.erasure_purge import (
    ErasureSubjects,
    NamespaceBounds,
    capture_namespace_bounds,
    count_residual_content,
    count_unaddressable_content,
    namespace_bounds_missing_tables,
    purge_content,
    saved_queries_left,
)
from menhir.services.erasure_departed import departed_for_namespace
from menhir.services.erasure_ended_mark import (
    marking_ended,
    moved_message,
    unfinished_message,
)
from menhir.services.erasure_late_entities import claim_late_entities_step
from menhir.services.erasure_lost_inventory import (
    MISSING_SUBJECTS_ERROR,
    effective_subjects as _effective_subject_rows,
    erasable_subjects,
    has_inventory_restored_marker,
    restored_write,
    subject_values,
)
from menhir.services.erasure_request import (
    DAMAGED_REQUEST,
    DamagedEraseRequestError,
    EraseName,
    StoredRequest,
    inventory_scope,
    name_matches,
    read_request,
)
from menhir.services.erasure_self_release import (
    release_self_subjects_for_op,
    sealed_key_epochs,
    survivor_epochs,
    unsealed_survivor_epochs,
)
from menhir.services.erasure_result_outcome import (
    derived_reason_codes,
    erase_late_twins,
    finish_erasure_outcome,
    replay_erasure_result,
    verification_reasons,
)
from menhir.services.erasure_resend import (
    ERASE_MODE,
    NAMESPACE_ERASE_UNFINISHED,
    RESET_MODE,
    Resend,
    describe_unfinished,
    resend_unfinished,
    unfinished_reply,
)
from menhir.services.failure_text import FailureTextClear, plan_failure_text_clear
from menhir.services.saga_reconcile_outcomes import (
    DRIFTED,
    REPLAYED,
    SKIP,
    SKIPPED,
    STALE,
    WOULD_NEEDS_REVIEW,
    WOULD_REPLAY,
)
from menhir.services.saga_writer_heartbeat import SagaOwnershipLost, owned_mutation
from menhir.services.saga_writer_outcomes import (
    COMPLETED_BY_OTHER_OWNER,
    commit_or_settle,
    quarantine_after_graph_work,
)
from menhir.clock import utc_now_iso as _utc_now_iso

logger = logging.getLogger(__name__)

INVALID_RECORD_ERROR = (
    "the graph-step record is damaged, so it is unknown whether the graph delete finished; "
    "check it with `menhir saga complete-erasure`"
)

ERASURE_KIND = "EXPLICIT_ERASURE"

#: Reported (never stored) when the frozen purge bounds omit a table that exists now and has an
#: integer key: its old rows were left in place because no bound says which are older.
BOUNDS_INCOMPLETE = "bounds_incomplete"

#: Seeded when a damaged stored request is finished from the operator's name.
STORED_REQUEST_DAMAGED = "stored_request_damaged"

NOTHING_TO_ERASE = "nothing_to_erase"
GRAPH_ALREADY_ABSENT = "graph_already_absent"
ERASED = "erased"
PREPARE_FAILED = "prepare_failed"
RESIDUAL_CONTENT = "residual_content_after_purge"
MEMBERSHIP_CAPTURE_FAILED = "membership_capture_failed"
ERASED_INCOMPLETE = "erased_incomplete"

# Boolean compatibility callers cannot communicate incompleteness. They may therefore report
# success ONLY for complete outcomes. This deliberately excludes ERASED_INCOMPLETE: the E2E trace
# proved that current target content can become unaddressable, so "incomplete is only unrelated
# historical corpus residue" is not a valid authorization/presentation assumption.
DELETION_SUCCEEDED_REASONS = frozenset({ERASED, GRAPH_ALREADY_ABSENT})


#: A replay met a node the erase never listed, or a stored list that cannot be read.
UNLISTED_MEMBERS = "unlisted_members"
UNREADABLE_MEMBER_LIST = "stored member list is unreadable"

#: The stored form of a member: ``<label or uuid>|<sha256 hex>`` (see ``member_hash``).
_MEMBER_HASH = re.compile(r"[^|]+\|[0-9a-f]{64}")


class MembershipCaptureFailedError(RuntimeError):
    """Namespace membership could not be read; the replay deleted nothing (invariant C)."""


def _subjects_for_uuids(
    uuids: "frozenset[str] | set[str]", *, namespaces: "frozenset[str]" = frozenset()
) -> ErasureSubjects:
    """Build the purge subject set from captured graph UUIDs.

    A graph UUID is stored under both ``node_uuid`` and ``episode_uuid`` sidecar columns, so the
    same captured set deliberately fills both buckets. ``session_ids`` stays empty: after feedback
    minimization no content-bearing registry entry depends on a session-only subject, and inventing
    a session->namespace mapping would cross ownership boundaries.
    """
    frozen = frozenset(uuids)
    return ErasureSubjects(
        node_uuids=frozen,
        episode_uuids=frozen,
        namespaces=frozenset(namespaces),
    )


@dataclass
class ErasureCoordinator:
    """Runs explicit erasure of a memory or whole namespace as a journaled saga."""

    graph_adapter: Any
    journal: GraphOperationsJournal = field(default_factory=GraphOperationsJournal)
    subjects: ErasureSubjectStore = field(default_factory=ErasureSubjectStore)

    def __post_init__(self) -> None:
        self.journal._ensure_ready()
        self.subjects._ensure_ready()
        from menhir.infrastructure.telemetry.store import McpTelemetryStore

        McpTelemetryStore(db_path=self.journal.db_path)._ensure_ready()

    # ------------------------------------------------------------------ public entry points
    def erase_memory(
        self,
        node_uuid: str,
        *,
        dry_run: bool = False,
        caller_namespace: str | None = None,
        include_owner: bool = True,
        _follow_late_twin: bool = True,
    ) -> dict[str, Any]:
        """Erase one memory -- the node, its `:Episodic` twin, and every sidecar row addressable to them.

        A memory has two `:Episodic` nodes (Menhir's queue node and the Graphiti episode it resolves
        to); both carry the verbatim content, so erasing either erases both (audit Q1 / #119). The
        twins are resolved BEFORE prepare and recorded as subjects, so a crash after deleting one is
        replayed for all of them; each node runs the unchanged single-node graph cascade. A twin
        lookup failure propagates (fail closed) rather than erasing only half the memory.

        The captured evidence carrying the memory's words (its admitted turns, their projection
        episodes and the projections' twins) is resolved and erased the same way. Left behind, a
        turn is re-perceived by the next Phase 3 pass and the erased claim returns (#170 item 5).
        """
        node_uuid = (node_uuid or "").strip()
        if not node_uuid:
            return {"reason": NOTHING_TO_ERASE, "subjects": 0}
        scope = normalize_namespace(caller_namespace) if caller_namespace is not None else None
        if scope is not None:
            # CF-326: the transport guards look up Entity/Episodic only, so a scoped caller holding
            # a foreign TurnEvidence turn_id got through. This check sits below every transport;
            # nothing is prepared, sealed or purged for a foreign target.
            keys_lookup = getattr(self.graph_adapter, "erase_target_namespace_keys", None)
            keys = list(keys_lookup(node_uuid) or []) if callable(keys_lookup) else []
            if keys and keys != [scope]:
                return {
                    "reason": ERASED_INCOMPLETE,
                    "incomplete_reasons": ["foreign_target"],
                    "purged": {},
                }
        twin_lookup = getattr(self.graph_adapter, "episodic_twin_uuids", None)
        twins: list[str] = []
        if callable(twin_lookup):
            # The scope bounds a target that is already gone, which has no namespace to check.
            found_twins = (
                twin_lookup(node_uuid, caller_namespace=scope) if scope else twin_lookup(node_uuid)
            )
            twins = [str(t) for t in (found_twins or []) if t]
        evidence_lookup = getattr(self.graph_adapter, "erasure_evidence_uuids", None)
        evidence: list[str] = []
        if callable(evidence_lookup):
            # Fakes pin the old signature, so the opt-out is passed only when it applies.
            owner_args: dict[str, Any] = {} if include_owner else {"include_owner": False}
            for base in [node_uuid, *twins]:
                found = (
                    evidence_lookup(base, caller_namespace=scope, **owner_args)
                    if scope
                    else evidence_lookup(base, **owner_args)
                )
                evidence.extend(str(u) for u in (found or []) if u)
        targets: list[str] = []
        for target in [node_uuid, *twins, *evidence]:
            if target not in targets:
                targets.append(target)
        # Derived facts/entities restating the memory (#423); fail closed like the twin lookup.
        preview_lookup = getattr(self.graph_adapter, "erasure_derived_preview", None)
        preview = preview_lookup(targets, twin_found=bool(twins)) if callable(preview_lookup) else {}
        if not isinstance(preview, dict):
            preview = {}
        derived = _new_derived()
        caller_namespace = scope
        derived["caller_namespace"] = caller_namespace
        derived["twin_missing"] = bool(preview.get("twin_missing"))
        # Only entities fenced at PREPARE may be deleted; a merge holding one makes PREPARE fail.
        fence = sorted({str(u) for u in preview.get("entities_delete") or [] if u} - set(targets))
        derived["deletable"] = set(fence)
        derived_uuids = sorted(
            {str(u) for k in ("entities_delete", "edges_delete") for u in preview.get(k) or [] if u}
            - set(targets)
        )
        erasure_fence = self._erasure_fence()
        # Stored so PREPARE and every later claim can wait for a namespace erase covering them.
        namespace_keys = (
            [] if dry_run else self._target_namespace_keys([*targets, *derived_uuids])
        )
        absent_evidence: set[str] = set()
        if dry_run:
            keys_of = getattr(self.graph_adapter, "erase_target_namespace_keys", None)
            if callable(keys_of):
                # A dry run counts only ids the graph holds; an absent evidence id is no subject.
                absent_evidence = {
                    t for t in evidence if t not in {node_uuid, *twins} and not keys_of(t)
                }
        outcome = self._run(
            # Previewed derived items are not proven deleted yet; the receipt or cascade records
            # them as DERIVED_UUID once they are. FLAGGED_UUID is never denylisted.
            subjects=[("NODE_UUID", target) for target in targets if target not in absent_evidence]
            + [("FLAGGED_UUID", u) for u in derived_uuids],
            purge=_subjects_for_uuids(set(targets) | set(derived_uuids)),
            request={"targets": targets, "fence_uuids": fence, "namespace": None,
                     "caller_namespace": caller_namespace, "namespace_keys": namespace_keys,
                     "twin_missing": bool(preview.get("twin_missing"))},
            target_uuid=node_uuid,
            target_key=None,
            delete_graph=lambda op, closure, **guard: self._delete_memory_targets(
                op, list(dict.fromkeys([*targets, *closure])), derived, **guard
            ),
            dry_run=dry_run,
            derived=derived,
            seal=(
                lambda op_id, **claim: erasure_fence.seal_memory(
                    op_id, targets, caller_namespace=scope, **claim
                )
            ) if erasure_fence is not None else None,
            attempt_fence=(
                erasure_fence if isinstance(erasure_fence, ErasureFenceRepository) else None
            ),
        )
        if outcome.get("reason") in (NAMESPACE_ERASE_UNFINISHED, PREPARE_FAILED, RESIDUAL_CONTENT):
            return outcome  # a flag already set stays for the sweep, once this op holds no locks
        # A twin linked after the targets were resolved keeps the queue node as a flagged
        # tombstone (B-1). Erase it now; the sweep's pending retry covers a crash before this.
        if not _follow_late_twin or dry_run:
            return outcome
        return erase_late_twins(
            self.journal, self.graph_adapter, targets, outcome,
            erase=lambda target: self.erase_memory(
                target, caller_namespace=caller_namespace, include_owner=include_owner,
                _follow_late_twin=False
            ),
            erased_incomplete=ERASED_INCOMPLETE,
            succeeded=DELETION_SUCCEEDED_REASONS,
        )

    def erase_namespace(
        self,
        group_id: str,
        *,
        namespace: str | None = None,
        dry_run: bool = False,
        continue_unfinished: bool = True,
        reset: bool = False,
        _carried_reasons: list[str] | None = None,
    ) -> dict[str, Any]:
        """Erase a namespace graph partition, TurnEvidence, and addressable sidecar content.

        While an erase of this group is unfinished, sending the same erase again continues that
        one (``erasure_resend``). ``continue_unfinished=False`` is the one new erase that may
        follow it: it only reports a further conflict.

        ``reset=True`` journals the operation as a namespace reset rather than an erase (ADR 0028
        decision 5). Neither continues an unfinished operation of the other.
        """
        group_id = (group_id or "").strip()
        if not group_id:
            return {"reason": NOTHING_TO_ERASE, "subjects": 0}

        member_uuids = self._capture_namespace_uuids(group_id, namespace)
        erasure_fence = self._erasure_fence()
        attempt_fence = (
            erasure_fence if isinstance(erasure_fence, ErasureFenceRepository) else None
        )
        # The member list a retry is held to (ADR 0028 decision 6); only a real fence has one.
        lists_members = attempt_fence is not None and not dry_run
        members = (
            self._capture_members(group_id, namespace)
            if lists_members and member_uuids is not None
            else None
        )
        if member_uuids is None or (lists_members and members is None):
            return _membership_failed(group_id, namespace)
        departed_preflight, preflight_error = self._departed_preflight(
            group_id, namespace, member_uuids, dry_run=dry_run
        )
        if departed_preflight is None:
            return _membership_failed(group_id, namespace, error=preflight_error)

        subject_rows: list[tuple[str, str]] = [("NAMESPACE", group_id)]
        if namespace and namespace != group_id:
            subject_rows.append(("NAMESPACE", namespace))
        subject_rows.extend(("NODE_UUID", u) for u in member_uuids)
        if members is not None:
            subject_rows.extend(_member_subjects(members))
        namespaces = {group_id} | ({namespace} if namespace else set())
        departed_uuids: set[str] = set()
        departed_step: Callable[[], set[str]] | None = None
        relist: Callable[[], NamespaceMembers | None] | None = None
        if dry_run:
            departed_uuids = set(departed_preflight)
            subject_rows.extend(("DEPARTED_UUID", u) for u in sorted(departed_uuids))
        else:
            departed_step, relist = self._departed_step_and_relist(
                group_id, namespace, member_uuids, lists_members=lists_members
            )
        mode = RESET_MODE if reset else ERASE_MODE
        on_unresolved: Callable[[UnresolvedOperationError], dict[str, Any]] = describe_unfinished
        if continue_unfinished:
            on_unresolved = partial(
                resend_unfinished,
                resend=Resend(
                    journal=self.journal,
                    group_id=group_id,
                    namespace=namespace,
                    mode=mode,
                    replay=self.replay_prepared_row,
                    note_unfinished=partial(self._note_unfinished, attempt_fence),
                    erase_again=partial(
                        self._erase_namespace_after_replay,
                        group_id,
                        namespace=namespace,
                        reset=reset,
                    ),
                    incomplete_reason=ERASED_INCOMPLETE,
                    ran_reasons=frozenset(DELETION_SUCCEEDED_REASONS)
                    | {NOTHING_TO_ERASE, ERASED_INCOMPLETE},
                ),
            )

        return self._run(
            subjects=subject_rows,
            purge=_subjects_for_uuids(
                set(member_uuids) | departed_uuids,
                namespaces=frozenset(n for n in namespaces if n),
            ),
            request={
                "targets": [],
                "namespace": group_id,
                "scoped_namespace": namespace,
                "member_count": len(member_uuids),
                "mode": mode,
            },
            target_uuid=None,
            target_key=f"{NAMESPACE_KEY_PREFIX}{group_id}",
            delete_graph=lambda _op, closure, **guard: self._delete_namespace_graph(
                group_id, namespace=namespace, mode=mode, attempt=guard.get("attempt")
            ),
            dry_run=dry_run,
            seal=(
                lambda op_id, **claim: erasure_fence.seal_namespace(
                    op_id, str(namespace or group_id), **claim
                )
            ) if erasure_fence is not None else None,
            attempt_fence=attempt_fence,
            relist=relist,
            on_unresolved=on_unresolved,
            departed=departed_step,
            _carried_reasons=_carried_reasons,
        )

    def _erase_namespace_after_replay(
        self,
        group_id: str,
        *,
        namespace: str | None,
        reset: bool,
        carried_reasons: list[str] | None = None,
    ) -> dict[str, Any]:
        """A new namespace erase after a replay carries the replayed erase's earlier reasons."""
        return self.erase_namespace(
            group_id,
            namespace=namespace,
            continue_unfinished=False,
            reset=reset,
            _carried_reasons=carried_reasons,
        )

    def _target_namespace_keys(self, uuids: list[str]) -> list[str]:
        """The namespaces of the graph nodes an erase of ``uuids`` addresses (absent: none)."""
        lookup = getattr(self.graph_adapter, "erase_target_namespace_keys", None)
        if not callable(lookup):
            return []
        return sorted({str(key) for u in uuids for key in lookup(u) or []})

    def claim_namespace_keys(self, row: "Mapping[str, Any]") -> list[str] | None:
        """Keys to claim a memory erase row with, when it stored none; else ``None``."""
        if row.get("target_key") is not None:
            return None
        try:
            request = json.loads(str(row.get("request_json") or "{}"))
        except (ValueError, RecursionError):
            return None
        if not isinstance(request, dict) or isinstance(request.get("namespace_keys"), list):
            return None
        targets = request.get("targets")
        if not isinstance(targets, list):
            return None
        fence = request.get("fence_uuids")
        if "fence_uuids" in request and not isinstance(fence, list):
            return None
        uuids = [str(u) for u in [*targets, *(fence or [])] if u]
        return self._target_namespace_keys(uuids)

    # ------------------------------------------------------------------ saga body
    def _run(
        self,
        *,
        subjects: list[tuple[str, str]],
        purge: ErasureSubjects,
        request: dict[str, Any],
        target_uuid: str | None,
        target_key: str | None,
        delete_graph: Any,
        dry_run: bool,
        derived: dict[str, Any] | None = None,
        seal: Any = None,
        attempt_fence: ErasureFenceRepository | None = None,
        relist: Callable[[], NamespaceMembers | None] | None = None,
        on_unresolved: Callable[[UnresolvedOperationError], dict[str, Any]] | None = None,
        departed: Callable[[], set[str]] | None = None,
        _carried_reasons: list[str] | None = None,
    ) -> dict[str, Any]:
        if dry_run:
            with contextlib.closing(self._connect()) as conn, conn:
                preview = purge_content(conn, purge, dry_run=True)
                conn.rollback()
                stranded = count_unaddressable_content(conn)
            addressable = sum(preview.rows_affected.values())
            if not addressable:
                return {
                    "reason": NOTHING_TO_ERASE,
                    "dry_run": True,
                    "subjects": len(subjects),
                    "unaddressable_rows": stranded,
                }
            return {
                "reason": ERASED_INCOMPLETE if stranded else ERASED,
                "dry_run": True,
                "subjects": len(subjects),
                "would_purge": preview.rows_affected,
                "unaddressable": sorted({*preview.skipped_unaddressable, *stranded}),
                "unaddressable_rows": stranded,
                **({"incomplete_reasons": ["unaddressable_content"]} if stranded else {}),
            }

        op_id = uuidlib.uuid4().hex
        request = {
            "op_id": op_id,
            "kind": ERASURE_KIND,
            "requested_at": _utc_now_iso(),
            **request,
        }

        token = oo.new_claim_token()
        conflict: UnresolvedOperationError | None = None
        try:
            with contextlib.closing(self._connect()) as conn, conn:
                self.journal.prepare(
                    operation_kind=ERASURE_KIND,
                    request_json=_canonical(request),
                    target_uuid=target_uuid,
                    target_key=target_key,
                    op_id=op_id,
                    owner_token=token,
                    conn=conn,
                )
                self.subjects.record_subjects(op_id, subjects, conn=conn)
                conn.commit()
        except NamespaceEraseUnfinishedError as exc:
            return unfinished_reply(NAMESPACE_ERASE_UNFINISHED, exc.op_id)
        except Exception as exc:  # noqa: BLE001
            if on_unresolved is not None and isinstance(exc, UnresolvedOperationError):
                conflict = exc
            else:
                # Exception text can quote the content being erased: keep only the type.
                logger.warning("%s abstained: PREPARE failed: %s", ERASURE_KIND, type(exc).__name__)
                return {
                    "reason": PREPARE_FAILED,
                    "diagnostics": {"error": type(exc).__name__},
                }
        if conflict is not None:
            # Outside the PREPARE connection and its except block: a replay takes its own, and its
            # errors must not carry the conflict as their context.
            return on_unresolved(conflict)

        with marking_ended(
            self.journal,
            op_id,
            owner_token=token,
            before_mark=partial(self._note_unfinished, attempt_fence, op_id),
        ), owned_mutation(
            self.journal, op_id, operation_kind=ERASURE_KIND, owner_token=token
        ), self._closing_refused_seal(seal, attempt_fence, op_id, token) as first_seal:
            return self._erase_and_verify(
                op_id=op_id,
                owner_token=token,
                purge=purge,
                delete_graph=delete_graph,
                derived=derived,
                seal=first_seal,
                attempt_fence=attempt_fence,
                relist=relist,
                departed=departed,
                _carried_reasons=_carried_reasons,
            )

    @contextlib.contextmanager
    def _closing_refused_seal(
        self,
        seal: Callable[..., object] | None,
        fence: ErasureFenceRepository | None,
        op_id: str,
        owner_token: str,
    ) -> Iterator[Callable[..., object] | None]:
        """For a first attempt: close the row as FAILED when the seal itself refused it.

        No replay could ever finish that row. Yields the seal to run; the refusal propagates
        unchanged.
        """
        if seal is None:
            yield None
            return
        refused: list[PermissionError] = []

        def sealing(*args: object, **kwargs: object) -> object:
            try:
                return seal(*args, **kwargs)
            except PermissionError as exc:
                refused.append(exc)
                raise

        try:
            yield sealing
        except PermissionError as exc:
            if any(exc is refusal for refusal in refused):
                self._close_unsealed(fence, op_id, owner_token)
            raise

    def _close_unsealed(
        self, fence: ErasureFenceRepository | None, op_id: str, owner_token: str
    ) -> None:
        """FAILED only when a real fence provably does not list the op; else leave it PREPARED."""
        if fence is None:
            return
        try:
            if fence.lists_op(op_id) is False:
                # No error text on a closed row: the census would count it as content no erase
                # can reach, and every later erase would report itself incomplete.
                with contextlib.closing(self._connect()) as conn, conn:
                    _lock_owned_row(conn, op_id, owner_token)
                    _clear_own_error(conn, op_id, owner_token)
                    _forget_flagged_subjects(conn, op_id)
                self.journal.mark_failed(op_id, owner_token=owner_token)
        except Exception as exc:  # noqa: BLE001
            logger.warning("erasure %s: refused erase not closed: %s", op_id, type(exc).__name__)

    def _note_unfinished(
        self, fence: ErasureFenceRepository | None, op_id: str, exc: Exception
    ) -> None:
        """Attach the caller's text to a failed first attempt, from the fence as it is now."""
        blocked = False
        if fence is not None:
            try:
                blocked = fence.lists_op(op_id)
            except Exception as read_error:  # noqa: BLE001
                # Unknown is not blocked: the text must not claim what was not read.
                logger.warning(
                    "erasure %s: fence unreadable: %s", op_id, type(read_error).__name__
                )
        logger.warning("erasure %s did not finish: %s", op_id, type(exc).__name__)
        if isinstance(exc, PermissionError) and not blocked:
            return  # a tenancy refusal at the seal: the caller keeps its 403, not a retry notice
        moved = self._memory_outside_scope(op_id, exc)
        exc.erasure_notice = (  # type: ignore[attr-defined]
            unfinished_message(op_id, writes_blocked=blocked)
            if moved is None
            else moved_message(op_id, moved, writes_blocked=blocked)
        )

    def _memory_outside_scope(self, op_id: str, exc: Exception) -> str | None:
        """The memory of a namespace-limited erase that ``exc`` stopped at another namespace."""
        if not isinstance(exc, (PermissionError, ErasureTargetMovedError)):
            return None
        try:
            row = self.journal.get(op_id) or {}
            limited = read_request(row, set()).caller_namespace is not None
        except Exception:  # noqa: BLE001 - only the wording depends on it
            return None
        return str(row["target_uuid"]) if limited and row.get("target_uuid") else None

    def _erasure_fence(self) -> ErasureFenceRepository | None:
        backend = getattr(self.graph_adapter, "backend", None)
        return backend.erasure_fence() if backend is not None else None

    def _sealed_closure_uuids(self, op_id: str) -> set[str]:
        """Every subject this op's seal marked (empty without a fence repository)."""
        fence = self._erasure_fence()
        return fence.sealed_closure_uuids(op_id) if fence is not None else set()

    def _rederive_flagged_uuids(self, erased: set[str]) -> set[str]:
        """Items an erase of ``erased`` flagged for rederive (their repair keys name the erased uuid)."""
        fence = self._erasure_fence()
        return fence.rederive_flagged_uuids(erased) if fence is not None else set()

    def release_orphaned_erasing_ops(self) -> list[str]:
        """Release fence entries whose journal row is terminal or absent (scheduler sweep)."""
        fence = self._erasure_fence()
        return fence.release_orphans(self.journal) if fence is not None else []

    def _raise_floors(self, namespace_keys: Any, epoch: int) -> None:
        from menhir.infrastructure.graphiti_observation_store import upsert_namespace_floor

        with contextlib.closing(self._connect()) as conn, conn:
            try:
                for key in namespace_keys:
                    upsert_namespace_floor(conn, str(key), int(epoch))
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc):
                    raise
                return  # no replay store in this sidecar
            conn.commit()

    def _checkpoint_graph_receipt(self, fence: ErasureFenceRepository, op_id: str) -> None:
        """Commit the sidecar inventory before removing its graph recovery copy."""
        nodes = fence.read_purge_receipt_nodes(op_id)
        deleted, flagged = merge_receipt_nodes(nodes)
        unknown = sum(receipt_unknown(node) for node in nodes)
        if deleted or flagged or unknown:
            self.subjects.record_subjects(
                op_id,
                [("DERIVED_UUID", u) for u in sorted(deleted)]
                + [("FLAGGED_UUID", u) for u in sorted(flagged)],
            )
            fence.clear_purge_receipt(op_id)

    # ------------------------------------------------------------------ the first attempt
    def _owns(self, op_id: str, owner_token: str) -> bool:
        """True only while the row is PREPARED under this run's token; an unreadable journal raises."""
        row = self.journal.get(op_id)
        return bool(row) and row["state"] == "PREPARED" and row["owner_token"] == owner_token

    def _record_owned(
        self, op_id: str, owner_token: str, subjects: list[tuple[str, str]]
    ) -> None:
        """Record subjects only if this run still owns the row, checked in the write transaction.

        A replaced attempt must not add to the member list a retry is held to.
        """
        self.subjects.ensure_ready()
        with contextlib.closing(self._connect()) as conn, conn:
            _lock_owned_row(conn, op_id, owner_token)
            self.subjects.record_subjects(op_id, subjects, conn=conn)
            conn.commit()

    @contextlib.contextmanager
    def _owned_transaction(
        self, op_id: str, owner_token: str
    ) -> Iterator[sqlite3.Connection]:
        """Yield one write transaction while this run still owns the PREPARED row."""
        self.subjects.ensure_ready()
        with contextlib.closing(self._connect()) as conn, conn:
            _lock_owned_row(conn, op_id, owner_token)
            yield conn

    def _checkpoint_attempt_receipt(
        self,
        fence: ErasureFenceRepository,
        attempt: ErasureAttempt,
        owner_token: str,
        *,
        durable: bool = False,
    ) -> None:
        """``_checkpoint_graph_receipt`` for an attempt: clear only the receipts that were read.

        A node carrying an unknown-provenance count is kept for the read that puts that count in
        the durable graph-step record, so only a ``durable`` call (the release) clears it.
        """
        nodes = fence.read_purge_receipt_nodes(attempt.op_id)
        if not nodes:
            return
        deleted, flagged = merge_receipt_nodes(nodes)
        self._record_owned(
            attempt.op_id,
            owner_token,
            [("DERIVED_UUID", u) for u in sorted(deleted)]
            + [("FLAGGED_UUID", u) for u in sorted(flagged)],
        )
        clearable = nodes if durable else [n for n in nodes if receipt_unknown(n) == 0]
        if clearable:
            fence.clear_purge_receipt_nodes(attempt, clearable)

    def _seal_attempt(
        self,
        fence: ErasureFenceRepository,
        seal: Callable[..., object],
        op_id: str,
        owner_token: str,
        *,
        memory: bool,
        members: NamespaceMembers | None = None,
    ) -> tuple[SealResult | None, ErasureAttempt]:
        """Seal under a fresh attempt id and describe the attempt every graph write re-checks."""
        attempt_id = uuidlib.uuid4().hex
        result = seal(op_id, attempt_id=attempt_id, owns=partial(self._owns, op_id, owner_token))
        sealed = result if isinstance(result, SealResult) else None
        attempt = ErasureAttempt(
            op_id,
            attempt_id,
            sealed=bool(sealed and sealed.namespace_keys) or fence.lists_op(op_id),
            members=members,
        )
        if memory:
            self._checkpoint_attempt_receipt(fence, attempt, owner_token)
        return sealed, attempt

    def _record_relisted(
        self, op_id: str, owner_token: str, members: NamespaceMembers | None
    ) -> None:
        """Make what appeared between PREPARE and the seal durable before the first delete.

        The sidecar purge reads its subjects by op, so recording them is enough to reach them.
        """
        if members is None:
            raise MembershipCaptureFailedError(
                "namespace membership could not be read after the seal"
            )
        self._record_owned(op_id, owner_token, _member_subjects(members))

    def _release_attempt(
        self,
        fence: ErasureFenceRepository,
        attempt: ErasureAttempt,
        owner_token: str,
        reasons: list[str],
        *,
        memory: bool,
    ) -> bool:
        """Release this attempt's own fence entry; a replaced attempt stops here.

        True when the fence no longer lists this op, False when the release failed.
        """
        if memory:
            # If persistence fails, leave the fence and PREPARED row for replay.
            try:
                self._checkpoint_attempt_receipt(fence, attempt, owner_token, durable=True)
            except (ErasureAttemptLostError, SagaOwnershipLost, SagaOwnershipRevoked):
                raise  # not ours to write on
            except Exception as exc:  # noqa: BLE001
                self.journal.record_attempt(
                    attempt.op_id, error=type(exc).__name__, owner_token=owner_token
                )
                raise
        try:
            result = fence.release_attempt(attempt.op_id, attempt.attempt_id)
        except (GraphOperationNotImplemented, SagaOwnershipRevoked):
            raise  # a revoked owner must not carry on to the purge
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "erasure %s: fence release failed: %s", attempt.op_id, type(exc).__name__
            )
            reasons.append("fence_release_failed")
            return False
        if result.attempt_lost or (attempt.sealed and not result.released):
            raise ErasureAttemptLostError("the fence no longer holds this attempt's entry")
        return True

    def _repair_erased_projections(self, op_id: str) -> None:
        """Rebuild the Views this erase left pending, now that its fence is open.

        A failure changes nothing about the erase: the receipts stay pending for the scheduler.
        """
        repair = getattr(self.graph_adapter, "repair_erased_projections", None)
        if not callable(repair):
            return
        try:
            repair(op_id=op_id)
        except (SagaOwnershipRevoked, SagaOwnershipLost):
            raise
        except Exception as exc:  # noqa: BLE001
            # Type only: the text can quote the content being erased.
            logger.warning("erasure %s: view rebuild failed: %s", op_id, type(exc).__name__)

    def _erase_and_verify(
        self,
        *,
        op_id: str,
        owner_token: str,
        purge: ErasureSubjects,
        delete_graph: Any,
        derived: dict[str, Any] | None = None,
        seal: Any = None,
        release_fence: bool = False,
        seeded_graph_deleted: int = 0,
        seeded_reasons: "list[str] | None" = None,
        replace_invalid_record: bool = False,
        attempt_fence: ErasureFenceRepository | None = None,
        relist: Callable[[], NamespaceMembers | None] | None = None,
        members: NamespaceMembers | None = None,
        departed: Callable[[], set[str]] | None = None,
        _carried_reasons: list[str] | None = None,
    ) -> dict[str, Any]:
        """Seal, delete graph state, release, purge the sidecar, verify, then transition.

        ``attempt_fence`` is set on a real fence, first attempt and replay alike: the seal (or a
        replay's take) records an attempt id, every graph write re-checks it, and the release drops
        only that entry. ``ErasureAttemptLostError`` leaves the fence and the journal to the attempt
        that replaced this one. Without it (other fences) the calls are unchanged.

        ``members`` holds a namespace replay to the stored list. A delete that would remove anything
        else quarantines the row: nothing is released or purged.

        ``seeded_graph_deleted`` and ``seeded_reasons`` come from a prior run's durable
        ``erasure_graph_step`` record: a replay that skips the graph step must still report the
        delete it observed then, and its recorded reasons must keep the outcome incomplete.
        """
        if derived is None:
            derived = _new_derived()
        incomplete_reasons: list[str] = list(dict.fromkeys(seeded_reasons or []))
        baseline_graph_deleted = int(seeded_graph_deleted or 0)
        sealed: SealResult | None = None
        graph_step_recorded = False
        attempt: ErasureAttempt | None = None
        try:
            if seal is not None and attempt_fence is not None:
                sealed, attempt = self._seal_attempt(
                    attempt_fence, seal, op_id, owner_token, memory=not purge.namespaces,
                    members=members,
                )
            elif seal is not None:
                result_seal = seal(op_id)
                sealed = result_seal if isinstance(result_seal, SealResult) else None
            if sealed is not None and purge.namespaces:
                # Retained observations staged under an older epoch are refused from now on.
                self._raise_floors(sealed.namespace_keys, sealed.sealed_epoch)
            closure: list[str] = []
            if sealed is not None:
                closure = [u for u in sealed.closure_uuids if u not in purge.node_uuids]
                if closure:
                    # Durable before the deletes: a replay must reach what the seal found.
                    rows = [("NODE_UUID", u) for u in closure]
                    if attempt is not None:
                        self._record_owned(op_id, owner_token, rows)
                    else:
                        with contextlib.closing(self._connect()) as conn, conn:
                            self.subjects.record_subjects(op_id, rows, conn=conn)
                            conn.commit()
                    purge = _subjects_for_uuids(
                        set(purge.node_uuids) | set(closure), namespaces=frozenset(purge.namespaces)
                    )
                if sealed.unfenced_inflight:
                    incomplete_reasons.append("unfenced_inflight")
            guard: dict[str, Any] = {}
            if attempt is not None:
                guard = {
                    "attempt": attempt,
                    "record": partial(self._record_owned, op_id, owner_token),
                    "owned": partial(self._owned_transaction, op_id, owner_token),
                }
                if relist is not None:
                    self._record_relisted(op_id, owner_token, relist())
            if departed is not None:
                rows = [
                    ("DEPARTED_UUID", str(u))
                    for u in sorted({str(u) for u in (departed() or ()) if u})
                ]
                if attempt is not None:
                    self._record_owned(op_id, owner_token, rows)
                elif rows:
                    with contextlib.closing(self._connect()) as conn, conn:
                        self.subjects.record_subjects(op_id, rows, conn=conn)
                        conn.commit()
            graph_deleted = int(delete_graph(op_id, closure, **guard) or 0)
            # Freeze the namespace purge boundary at the seal instant, BEFORE the record write and
            # so before the fence release below. Everything queued for the namespace must land first
            # (#527), then the boundary is snapshotted: rows written after it belong to traffic this
            # erase never sealed and must not be touched. A drain timeout or capture failure takes
            # the except path (record_attempt, raise); the record is not written, so the fence stays
            # held.
            from menhir.infrastructure.telemetry.async_writer import TELEMETRY_WRITER
            from menhir.infrastructure.telemetry.helpers import _SQLITE_BUSY_TIMEOUT_S

            TELEMETRY_WRITER.drain_strict(_SQLITE_BUSY_TIMEOUT_S * 2)
            with contextlib.closing(self._connect()) as conn, conn:
                # The seal's epoch comes from the graph; a graph reset or replaced under a kept
                # sidecar restarts it below older rows, so also cover every row already stored.
                sealed_epoch = max(
                    int(sealed.sealed_epoch) if sealed is not None else 0,
                    self._stored_gate_epoch(conn, op_id),
                )
                captured_bounds = capture_namespace_bounds(conn, sealed_epoch=sealed_epoch)
            if attempt is not None and not purge.namespaces:
                # Derived items the delete left for want of provenance reach the record only
                # through the receipt, which the seal kept for this read: the largest count, once.
                derived["unknown_provenance"] = max(
                    int(derived["unknown_provenance"]),
                    sum(receipt_unknown(n) for n in attempt_fence.read_purge_receipt_nodes(op_id)),
                )
            # The graph delete has RETURNED. Durably record that before the fence is released, so a
            # later replay of this op never deletes the same graph state again (invariants A/B). A
            # write failure takes the except path below (record_attempt, raise). The frozen bounds
            # ride along: an existing record's bounds are kept unchanged and never advanced.
            self.journal.record_graph_step_finished(
                op_id,
                owner_token=owner_token,
                graph_deleted=max(graph_deleted, baseline_graph_deleted),
                incomplete_reasons=[*incomplete_reasons, *derived_reason_codes(derived)],
                bounds=_bounds_to_dict(captured_bounds),
                replace_invalid=replace_invalid_record,
            )
            graph_step_recorded = True
        except ErasureAttemptLostError:
            raise  # the replacement owns the journal row and the fence now
        except ErasureUnlistedMembersError as exc:
            # Either delete can raise it, and on FalkorDB an earlier statement may already have
            # deleted something, so the row is always quarantined as after graph work.
            observed = (
                f"{UNLISTED_MEMBERS}: unlisted={exc.unlisted} unidentified={exc.unidentified}"
            )
            quarantine_after_graph_work(
                self.journal, op_id, owner_token=owner_token, observed_error=observed
            )
            return {"reason": UNLISTED_MEMBERS, "op_id": op_id, "observed_error": observed}
        except Exception as exc:  # noqa: BLE001
            self.journal.record_attempt(
                op_id,
                error=type(exc).__name__,
                owner_token=owner_token,
            )
            raise

        # Release only once the graph step finished AND its record is durable (invariant D). A
        # seal, floor, delete or record failure never reaches this point, on a first attempt or a
        # replay, so the fence stays closed for the retry (ADR 0028 decision 6).
        if graph_step_recorded and (seal is not None or release_fence):
            if attempt is not None:
                if self._release_attempt(
                    attempt_fence, attempt, owner_token, incomplete_reasons,
                    memory=not purge.namespaces,
                ):
                    # Before the purge, so every later outcome is already past the rebuild.
                    self._repair_erased_projections(op_id)
            elif (fence := self._erasure_fence()) is not None:
                if isinstance(fence, ErasureFenceRepository) and not purge.namespaces:
                    # If persistence fails, leave the fence and PREPARED row for replay.
                    self._checkpoint_graph_receipt(fence, op_id)
                try:
                    fence.release(op_id)
                except GraphOperationNotImplemented:
                    raise
                except Exception as exc:  # noqa: BLE001
                    # Markers stay and the orphan sweep releases the epoch later.
                    logger.warning(
                        "erasure %s: fence release failed: %s", op_id, type(exc).__name__
                    )
                    incomplete_reasons.append("fence_release_failed")

        try:
            # #527: a queued observability row for this subject must land before the purge,
            # not after it. Timing out raises, so the erasure stays PREPARED and retryable.
            from menhir.infrastructure.telemetry.async_writer import TELEMETRY_WRITER
            from menhir.infrastructure.telemetry.helpers import _SQLITE_BUSY_TIMEOUT_S

            TELEMETRY_WRITER.drain_strict(_SQLITE_BUSY_TIMEOUT_S * 2)
            # The frozen bounds are read back FRESH from the durable record, so every run -- the one
            # that performed the graph step and every later replay -- purges and counts against the
            # SAME boundary the seal captured. A record without bounds is a bug, not a licence to
            # purge unbounded, so it raises rather than running on.
            record = self._read_graph_step_record(op_id)
            if record is None:
                raise RuntimeError(f"erasure {op_id}: no graph-step record to bound the purge")
            bounds = bounds_from_record(record)
            key_epochs: dict[str, int] = {}
            subject_epochs: dict[str, int] = {}
            if not purge.namespaces:  # graph reads, so before the SQLite transaction
                key_epochs = sealed_key_epochs(
                    self.graph_adapter,
                    self._sealed_namespace_keys(op_id),
                    default=bounds.sealed_epoch,
                )
                flagged = self._unpurged_flagged_uuids(op_id)
                subject_epochs = survivor_epochs(self.graph_adapter, flagged, key_epochs)
            # The release above, or a retry, moves the fence past the frozen epoch.
            survivor_epoch = max([bounds.sealed_epoch, *key_epochs.values()])
            if not purge.namespaces and survivor_epoch < 1:  # the target was gone: no seal
                key_epochs, subject_epochs = unsealed_survivor_epochs(
                    self.graph_adapter, self._erasure_fence(), flagged,
                    caller_namespace=(derived or {}).get("caller_namespace"),
                )
            self.subjects.ensure_ready()
            failure_text = FailureTextClear()
            if not purge.namespaces:  # a namespace erase reaches each failed message by its uuid
                failure_text = plan_failure_text_clear(
                    self._connect, self._erasure_fence(), op_id,
                    sealed=key_epochs if survivor_epoch >= 1 else {},
                    caller_namespace=(derived or {}).get("caller_namespace"),
                )
            with contextlib.closing(self._connect()) as conn, conn:
                # A replaced attempt must not purge, or move the row another owner holds.
                _lock_owned_row(conn, op_id, owner_token)
                _clear_own_error(conn, op_id, owner_token)
                if _bounds_incomplete(conn, op_id, bounds):
                    incomplete_reasons.append(BOUNDS_INCOMPLETE)
                # Op-keyed: the purge and census read subjects by subquery over erasure_subjects,
                # never as one bound variable per member (40k-member erases). Rows are blanked,
                # not deleted; secure_delete plus scheduled compaction removes the old bytes.
                # Namespace-keyed matches are bounded by the frozen record; uuid/episode-keyed
                # predicates stay unbounded automatically.
                op_purge = ErasureSubjects(op_id=op_id)
                result = purge_content(conn, op_purge, dry_run=False, bounds=bounds)
                failure_text.apply(conn)
                leftover = count_residual_content(conn, op_purge, bounds=bounds)
                if not leftover:
                    self.subjects.mark_purged(op_id, conn=conn)
                    release_self_subjects_for_op(
                        conn, op_id=op_id, epoch=bounds.sealed_epoch, key_epochs=key_epochs
                    )
                    release_flagged_survivors(
                        conn,
                        op_id=op_id,
                        epoch=survivor_epoch,
                        subject_epochs=subject_epochs,
                    )
                conn.commit()
        except ErasureAttemptLostError:
            raise  # the row has another owner: nothing is written on it
        except Exception as exc:  # noqa: BLE001
            self.journal.record_attempt(
                op_id,
                error=type(exc).__name__,
                owner_token=owner_token,
            )
            raise

        wal_checkpoint_complete = self._checkpoint_wal(op_id)

        if leftover:
            quarantine_after_graph_work(
                self.journal, op_id,
                observed_error=f"{RESIDUAL_CONTENT}: {sorted(leftover)}",
                owner_token=owner_token,
            )
            return {
                "reason": RESIDUAL_CONTENT,
                "op_id": op_id,
                "purged": result.rows_affected,
                "residual": leftover,
            }

        stranded, stranded_known, observations_dropped = self._drop_purged_and_census(op_id)

        # A skipped graph step (replay of an already-recorded op) contributes 0 here; the baseline
        # from the record keeps the reported count honest.
        graph_deleted = max(graph_deleted, baseline_graph_deleted)
        reason, derived_summary, erasure_result = finish_erasure_outcome(
            graph_deleted=graph_deleted,
            records_matched=result.matched,
            derived=derived,
            incomplete_reasons=incomplete_reasons,
            release_fence=release_fence,
            stranded=stranded,
            stranded_known=stranded_known,
            wal_checkpoint_complete=wal_checkpoint_complete,
            observations_dropped=observations_dropped,
            saved_queries_unchecked="recall_query_log.query" in result.skipped_no_subjects,
            carried_reasons=_carried_reasons,
            erased=ERASED,
            erased_incomplete=ERASED_INCOMPLETE,
            graph_already_absent=GRAPH_ALREADY_ABSENT,
            nothing_to_erase=NOTHING_TO_ERASE,
        )
        settled = commit_or_settle(
            self.journal,
            op_id,
            owner_token=owner_token,
            after_graph_work=True,
            observed="erasure graph and sidecar purge complete",
            erasure_result=erasure_result,
        )

        return {
            **({"completed_by_other_owner": True} if settled == COMPLETED_BY_OTHER_OWNER else {}),
            **(
                {"incomplete_reasons": list(dict.fromkeys(incomplete_reasons))}
                if reason == ERASED_INCOMPLETE
                else {}
            ),
            "wal_checkpoint_complete": wal_checkpoint_complete,
            "derived": derived_summary,
            "reason": reason,
            "op_id": op_id,
            "graph_deleted": graph_deleted,
            "purged": result.rows_affected,
            "unaddressable": sorted({*result.skipped_unaddressable, *stranded}),
            "unaddressable_rows": stranded,
            "unaddressable_known": stranded_known,
            # Generic, not session-specific: any future content class whose key dimensions are
            # absent from this erasure is surfaced rather than silently treated as covered.
            "not_covered": list(result.skipped_no_subjects),
        }

    # ------------------------------------------------------------------ after the purge
    def _checkpoint_wal(self, op_id: str) -> bool:
        """Fold the WAL so purged pages do not linger in it; False when it did not complete."""
        import time as _time

        wal_checkpoint_complete = False
        try:
            checkpoint_conn = self._connect()
            try:
                # TRUNCATE waits out the busy handler on every attempt while a reader holds an old
                # snapshot; the default 5 s handler times 6 attempts past the caller's 30 s timeout.
                checkpoint_conn.execute("PRAGMA busy_timeout=250")
                for delay in (0.1, 0.2, 0.4, None):
                    row = checkpoint_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    if row is not None and int(row[0]) == 0:
                        wal_checkpoint_complete = True
                        break
                    if delay is None:
                        break
                    _time.sleep(delay)
            finally:
                checkpoint_conn.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "erasure %s: wal_checkpoint(TRUNCATE) failed: %s", op_id, type(exc).__name__
            )
        if not wal_checkpoint_complete:
            logger.warning("erasure %s: WAL checkpoint did not complete (busy reader/writer)", op_id)
        return wal_checkpoint_complete

    def _drop_purged_and_census(self, op_id: str) -> tuple[dict[str, int], bool, bool]:
        """Drop purged observations, then count unaddressable text.

        Returns ``(rows, census_succeeded, observations_dropped)``.
        """
        observations_dropped = True
        try:
            # Residuals read zero: the NULL-payload observation rows and their index can go.
            from menhir.infrastructure import graphiti_observation_store as _obs

            with contextlib.closing(self._connect()) as conn, conn:
                _obs.drop_purged(_obs.purged_digests(conn, ErasureSubjects(op_id=op_id)), conn=conn)
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "erasure %s: dropping purged observations failed: %s", op_id, type(exc).__name__
            )
            observations_dropped = False

        try:
            with contextlib.closing(self._connect()) as conn, conn:
                stranded = count_unaddressable_content(conn)
            stranded_known = True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "erasure %s: unaddressable census failed, refusing to report completeness: %s",
                op_id,
                type(exc).__name__,
            )
            stranded, stranded_known = {}, False
        return stranded, stranded_known, observations_dropped

    def _verify_purged_row(self, op_id: str, *, owner_token: str) -> list[str]:
        """Run the checks that follow a purge again; return what keeps the erase incomplete.

        Subjects are marked purged before these checks run, so "no unpurged subjects" does not
        prove they ran. Their results are not stored, so every replay that skips the purge repeats
        them before it commits the row. The row's own error text goes first: a failed attempt can
        have stored one after the purge, and the census would count it.
        """
        try:
            record = self._read_graph_step_record(op_id)
        except InvalidGraphStepRecordError:
            record = None  # the caller already reports the damaged record itself
        with contextlib.closing(self._connect()) as conn, conn:
            _clear_own_error(conn, op_id, owner_token)
            # No record means a build from before the record purged this op, and those builds
            # purged without bounds, so no old row was held back.
            bounds_incomplete = record is not None and _bounds_incomplete(
                conn, op_id, bounds_from_record(record)
            )
            saved_queries_unchecked = saved_queries_left(conn, op_id)
            conn.commit()
        wal_checkpoint_complete = self._checkpoint_wal(op_id)
        stranded, stranded_known, observations_dropped = self._drop_purged_and_census(op_id)
        reasons = verification_reasons(
            stranded, stranded_known, wal_checkpoint_complete, observations_dropped
        )
        if saved_queries_unchecked:
            reasons.append(SAVED_QUERIES_UNCHECKED)
        return [BOUNDS_INCOMPLETE, *reasons] if bounds_incomplete else reasons

    # ------------------------------------------------------------------ recovery
    def classify_prepared_row(
        self, row: "Mapping[str, Any]", *, named: EraseName | None = None
    ) -> tuple[str, dict[str, Any]]:
        """Decide what a PREPARED erasure row needs, without mutating anything."""
        op_id = str(row.get("op_id") or "")
        if not op_id:
            return WOULD_NEEDS_REVIEW, {"observed_error": "erasure row has no op_id"}
        if graph_step_record_is_invalid(row.get("erasure_graph_step")):
            return WOULD_NEEDS_REVIEW, {"observed_error": INVALID_RECORD_ERROR}
        outcome, diagnostics = self._classify_subjects(op_id)
        if outcome != WOULD_REPLAY:
            # Without a name nothing can be restored, and an unreadable inventory must not raise.
            restore = None
            if named is not None:
                restore = restored_write(row, self.subjects.fetch_subjects(op_id), named)
            if restore is None:
                return outcome, diagnostics
            outcome, diagnostics = WOULD_REPLAY, {"subjects": len(restore)}
        row = self._with_stored_request(row)
        subjects = self._effective_subjects(row, op_id, named)
        namespaces = subject_values(subjects, "NAMESPACE")
        try:
            read_request(row, namespaces)
        except DamagedEraseRequestError:
            node_uuids = subject_values(subjects, "NODE_UUID")
            if not self._matches_name(row, op_id, named, namespaces, node_uuids):
                return WOULD_NEEDS_REVIEW, {"observed_error": DAMAGED_REQUEST}
        return outcome, diagnostics

    def check_name(
        self, row: "Mapping[str, Any]", named: EraseName | None
    ) -> tuple[bool, bool]:
        """Return ``(damaged, matches)`` for ``named`` against this row's effective subjects."""
        op_id = str(row.get("op_id") or "")
        full = self._with_stored_request(row)
        subjects = self._effective_subjects(full, op_id, named)
        namespaces = subject_values(subjects, "NAMESPACE")
        node_uuids = subject_values(subjects, "NODE_UUID")
        try:
            read_request(full, namespaces)
            damaged = False
        except DamagedEraseRequestError:
            damaged = True
        matches = named is not None and self._matches_name(
            full, op_id, named, namespaces, node_uuids
        )
        return damaged, matches

    def named_memory_reach(
        self, op_id: str, *, named: EraseName | None = None
    ) -> dict[str, str] | None:
        """The targets outside the erase's namespace that finishing by name erases, with where.

        None when the finish has no namespace limit at all: an unscoped erase is not reported, only
        a damaged row with no single derived namespace.
        """
        row = self.journal.get(op_id) or {"op_id": op_id}
        subjects = self._effective_subjects(row, op_id, named)
        node_uuids = subject_values(subjects, "NODE_UUID")
        try:
            scope = read_request(row, subject_values(subjects, "NAMESPACE")).caller_namespace
        except DamagedEraseRequestError:
            scope = self._named_caller_namespace(op_id, node_uuids)
            if scope is None:
                return None
        if scope is None:
            return {}
        return self._outside(node_uuids | self._sealed_closure_uuids(op_id), scope)

    def _outside(self, node_uuids: set[str], scope: str) -> dict[str, str]:
        """The targets still in the graph outside ``scope``, each with its namespace."""
        home = normalize_namespace(scope)
        return {
            uuid: key
            for uuid in sorted(node_uuids)
            for key in self._target_namespace_keys([uuid])
            if key != home
        }

    def _moved_out(self, node_uuids: set[str], keys: set[str]) -> bool:
        """True when a target still in the graph now lives outside the namespaces ``keys``."""
        return bool(set(self._target_namespace_keys(sorted(node_uuids))) - keys)

    def _followed_namespaces(
        self,
        row: Mapping[str, Any],
        op_id: str,
        stored: StoredRequest,
        named: EraseName | None,
        node_uuids: set[str],
    ) -> frozenset[str]:
        """The namespaces this erase's own targets moved to, when the operator named it (#1324).

        Without the name every replay is refused for good, with the old namespace still blocked.
        The stored scope is kept for everything else: see ``_target_scopes``.
        """
        if named is None or stored.group is not None or stored.caller_namespace is None:
            return frozenset()
        if not self._matches_name(row, op_id, named):
            return frozenset()
        return frozenset(self._outside(node_uuids, stored.caller_namespace).values())

    def _target_scopes(
        self, targets: list[str], derived: Mapping[str, Any]
    ) -> dict[str, str | None]:
        """The one namespace each target may be erased in; None when the erase has no limit.

        A target now in a followed namespace is limited to it. Any other, one already gone
        included, keeps the erase's own namespace.
        """
        scope = derived.get("caller_namespace")
        followed = derived.get("followed")
        scopes: dict[str, str | None] = dict.fromkeys(targets, scope)
        if scope and followed:
            for target in targets:
                keys = self._target_namespace_keys([target])
                if len(keys) == 1 and keys[0] in followed:
                    scopes[target] = keys[0]
        return scopes

    def _effective_subjects(
        self, row: "Mapping[str, Any]", op_id: str, named: EraseName | None
    ) -> list[dict[str, Any]]:
        """The row's recorded subjects plus what a matching ``named`` would restore."""
        recorded = self.subjects.fetch_subjects(op_id)
        return list(_effective_subject_rows(row, recorded, named))

    def _with_stored_request(self, row: "Mapping[str, Any]") -> "Mapping[str, Any]":
        """``row``, completed from the journal when the caller passed only part of it."""
        if "request_json" in row and "target_key" in row:
            return row
        return {**(self.journal.get(str(row.get("op_id"))) or {}), **row}

    def _request_namespaces(self, op_id: str) -> set[str]:
        """The NAMESPACE subjects recorded for ``op_id``, read from all rows."""
        return {
            str(r["subject_value"])
            for r in self.subjects.fetch_subjects(op_id)
            if r["subject_type"] == "NAMESPACE"
        }

    def _recorded_node_uuids(self, op_id: str) -> set[str]:
        """The NODE_UUID subjects recorded for ``op_id``, from all rows, purged or not."""
        return {
            str(r["subject_value"])
            for r in self.subjects.fetch_subjects(op_id)
            if r["subject_type"] == "NODE_UUID"
        }

    def _matches_name(
        self,
        row: Mapping[str, Any],
        op_id: str,
        named: EraseName | None,
        namespaces: set[str] | None = None,
        node_uuids: set[str] | None = None,
    ) -> bool:
        """True when ``named`` names this row's erasure target."""
        if named is None:
            return False
        found = self._request_namespaces(op_id) if namespaces is None else namespaces
        uuids = self._recorded_node_uuids(op_id) if node_uuids is None else node_uuids
        return name_matches(row, named, found, uuids)

    def _named_finish_request(
        self,
        row: Mapping[str, Any],
        op_id: str,
        named: EraseName | None,
        recorded_reasons: list[str],
    ) -> tuple[StoredRequest, list[str], set[str] | None] | None:
        """The stored request a matching name supplies for a damaged row, or None."""
        if named is None:
            return None
        namespaces = self._request_namespaces(op_id)
        node_uuids = self._recorded_node_uuids(op_id)
        if not name_matches(row, named, namespaces, node_uuids):
            return None
        if namespaces:
            return self._named_namespace_request(row, namespaces), list(recorded_reasons), None
        reasons = list(recorded_reasons)
        if STORED_REQUEST_DAMAGED not in reasons:
            reasons.append(STORED_REQUEST_DAMAGED)
        return self._named_memory_request(op_id, node_uuids), reasons, node_uuids

    def _named_namespace_request(
        self, row: Mapping[str, Any], namespaces: set[str]
    ) -> StoredRequest:
        """The derived request for a damaged namespace row finished by name."""
        group, scope = inventory_scope(row, namespaces)
        return StoredRequest(
            group=group,
            scope=scope or group,
            mode=None,
            caller_namespace=None,
            fence_uuids=(),
            twin_missing=False,
        )

    def _named_memory_request(self, op_id: str, node_uuids: set[str]) -> StoredRequest:
        """The derived request for a damaged memory row finished by name."""
        return StoredRequest(
            group=None,
            scope=None,
            mode=None,
            caller_namespace=self._named_caller_namespace(op_id, node_uuids),
            fence_uuids=tuple(sorted(self.journal.held_lock_uuids(op_id) - node_uuids)),
            twin_missing=False,
        )

    def _named_caller_namespace(self, op_id: str, node_uuids: set[str]) -> str | None:
        """The one namespace a damaged memory row belongs to, or None when unclear."""
        keys = self._sealed_namespace_keys(op_id)
        if not keys:
            keys = set(self._target_namespace_keys(list(node_uuids)))
        return next(iter(keys)) if len(keys) == 1 else None

    def _sealed_namespace_keys(self, op_id: str) -> set[str]:
        """The fence keys a memory seal marked, or empty when the fence cannot report them."""
        fence = self._erasure_fence()
        lookup = getattr(fence, "sealed_namespace_keys", None)
        if not callable(lookup):
            return set()
        keys = lookup(op_id)
        if not isinstance(keys, (set, frozenset, list, tuple)):
            return set()
        return {str(key) for key in keys if key}

    def _classify_subjects(
        self, op_id: str, *, raise_if_busy: bool = False
    ) -> tuple[str, dict[str, Any]]:
        """What the durable subject inventory alone says a PREPARED row needs."""
        try:
            subjects = self.subjects.fetch_subjects(op_id, unpurged_only=True)
            # The second read keeps the same failure handling: with nothing unpurged, only the
            # whole inventory can tell "all purged" from "never recorded".
            recorded = subjects or self.subjects.fetch_subjects(op_id)
        except Exception as exc:  # noqa: BLE001
            # The primary result code, so SQLite's extended busy and locked codes match too.
            code = (getattr(exc, "sqlite_errorcode", None) or 0) & 0xFF
            if raise_if_busy and code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            # The exception text can quote the content being erased, so only the type name is
            # recorded on the row; the type is logged with the op id for triage.
            logger.warning(
                "erasure %s: subject inventory unreadable: %s", op_id, type(exc).__name__
            )
            return WOULD_NEEDS_REVIEW, {
                "observed_error": f"subject inventory unreadable: {type(exc).__name__}"
            }
        if subjects:
            return WOULD_REPLAY, {"subjects": len(subjects)}
        if erasable_subjects(recorded):
            return SKIP, {"reason": "no unpurged subjects"}
        return WOULD_NEEDS_REVIEW, {"observed_error": MISSING_SUBJECTS_ERROR}

    def _replay_inventory(
        self,
        op_id: str,
        *,
        stored: StoredRequest,
        named_node_uuids: "set[str] | None",
        markers: "set[str]",
        owner_token: str,
    ) -> tuple[set[str], set[str], ErasureSubjects]:
        """Load the replay's graph inventory and build its subject purge set."""
        exclude = self._replay_closure_exclusion(op_id, stored, named_node_uuids)
        node_uuids, namespaces, derived_uuids = self._load_replay_inventory(
            op_id, markers=markers, owner_token=owner_token, exclude=exclude
        )
        if named_node_uuids is not None:
            node_uuids |= named_node_uuids
        flagged = self._unpurged_flagged_uuids(op_id) if stored.group is None else set()
        purge = _subjects_for_uuids(
            node_uuids | derived_uuids | exclude | flagged, namespaces=frozenset(namespaces)
        )
        return node_uuids, derived_uuids, purge

    def replay_prepared_row(
        self,
        row: "Mapping[str, Any]",
        *,
        owner_token: str,
        replace_invalid_record: bool = False,
        include_newer: bool = False,
        report: dict[str, Any] | None = None,
        named: EraseName | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Resume one crashed erasure from its durable subject inventory.

        Graph deletion is part of the same fail-closed replay body as sidecar purge. The old replay
        caught graph-delete exceptions, logged them, and then committed the sidecar purge anyway;
        that could terminally mark an erasure whose graph state was still present.

        A damaged graph-step record quarantines the row: repeating a namespace delete could remove
        memories stored since. Only the operator command passes ``replace_invalid_record``, after
        ``--include-newer`` accepted that; the outcome then stays incomplete.

        On a real fence a namespace replay with no record deletes only what the stored member list
        names, and anything else moves the row to NEEDS_REVIEW with the fence closed. Only
        ``include_newer`` (the operator) adds current members to the list and deletes unheld.

        ``report`` is filled with the full result of the erase body, in the shape a first erase
        returns, when that body ran to its end.
        """
        op_id = str(row.get("op_id") or "")
        try:
            record = self._read_graph_step_record(op_id)
            recorded_reasons = list(record.get("incomplete_reasons") or []) if record else []
        except InvalidGraphStepRecordError:
            if not replace_invalid_record:
                return self._quarantine_replay(op_id, INVALID_RECORD_ERROR, owner_token=owner_token)
            record, recorded_reasons = None, [RECORD_INVALID_REASON]
        # A matching operator name restores the missing inventory before any safety check reads
        # it; the durable marker row then reports the gap on this and every later replay.
        self._restore_named_inventory(row, op_id, named, owner_token)
        # A busy sidecar is a failed replay to retry, not a row to quarantine.
        outcome, diagnostics = self._classify_subjects(op_id, raise_if_busy=True)
        if outcome != WOULD_NEEDS_REVIEW:
            recorded_reasons = self._note_restored_inventory(op_id, recorded_reasons)
        # Only SKIP reads it: an unreadable inventory must still reach the quarantine below.
        memory_erase, caller_namespace = (
            self._early_exit_memory_context(row, op_id) if outcome == SKIP else (False, None)
        )
        early = self._replay_early_exit(
            op_id,
            outcome,
            diagnostics,
            owner_token=owner_token,
            recorded_reasons=recorded_reasons,
            memory_erase=memory_erase,
            caller_namespace=caller_namespace,
        )
        if early is not None:
            return early
        # A damaged request must not reach the graph, seal, inventory or purge.
        row = self._with_stored_request(row)
        named_node_uuids: set[str] | None = None
        resolved = self._replay_stored_request(row, op_id, named, recorded_reasons)
        if resolved is None:
            return self._quarantine_replay(op_id, DAMAGED_REQUEST, owner_token=owner_token)
        stored, recorded_reasons, named_node_uuids = resolved

        # CF-334: the seal commits before its closure is recorded here, so a crash in between
        # leaves closure-only twins known only to their markers. Read them back by op id.
        markers = self._sealed_closure_uuids(op_id)
        node_uuids, derived_uuids, purge = self._replay_inventory(
            op_id,
            stored=stored,
            named_node_uuids=named_node_uuids,
            markers=markers,
            owner_token=owner_token,
        )

        # CF-271/F5: the replay mutates the graph and sidecar exactly as the first attempt does, so it
        # holds the same ownership heartbeat and revocation predicate the dispatcher's claim began.
        derived = _new_derived()
        # Still fenced: the row is PREPARED, so its participant locks (incl. fence_uuids) hold.
        derived["deletable"] = set(stored.fence_uuids)
        derived["caller_namespace"] = stored.caller_namespace
        derived["followed"] = self._followed_namespaces(row, op_id, stored, named, node_uuids)
        fence = self._erasure_fence()
        group, scope = stored.group, stored.scope
        self._seed_memory_replay_derived(derived, fence, op_id, stored, recorded_reasons)
        # A namespace op whose graph step already finished and is recorded must NOT seal, raise the
        # floor or delete again (invariant A): a replay only finishes the sidecar purge and releases
        # the fence if it is still held.
        namespace_done = group is not None and record is not None
        recorded = record is not None
        attempt_fence = fence if isinstance(fence, ErasureFenceRepository) else None

        members: NamespaceMembers | None = None
        if attempt_fence is not None and group and not namespace_done and not include_newer:
            members = self._stored_members(op_id)
            if members is None:
                return self._quarantine_replay(
                    op_id, UNREADABLE_MEMBER_LIST, owner_token=owner_token
                )

        seal = self._replay_seal_step(
            fence,
            group=group,
            scope=scope,
            namespace_done=namespace_done,
            recorded=recorded,
            markers=markers,
            node_uuids=node_uuids,
            derived=derived,
        )
        delete_graph = self._replay_delete_step(
            op_id,
            owner_token=owner_token,
            group=group,
            scope=scope,
            namespace_done=namespace_done,
            recorded=recorded,
            include_newer=include_newer,
            node_uuids=node_uuids,
            derived=derived,
            mode=stored.mode,
        )

        with owned_mutation(self.journal, op_id, operation_kind=ERASURE_KIND, owner_token=owner_token):
            result = self._erase_and_verify(
                op_id=op_id,
                owner_token=owner_token,
                purge=purge,
                delete_graph=delete_graph,
                derived=derived,
                seal=seal,
                release_fence=True,
                seeded_graph_deleted=int(record["graph_deleted"]) if record else 0,
                seeded_reasons=recorded_reasons,
                replace_invalid_record=replace_invalid_record,
                attempt_fence=attempt_fence,
                members=members,
                departed=self._replay_departed_step(
                    group, scope, node_uuids, namespace_done=namespace_done
                ),
            )
        if report is not None:
            report.update(result)
        try:
            self.release_orphaned_erasing_ops()
        except GraphOperationNotImplemented:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("orphaned erasing-op release failed: %s", type(exc).__name__)
        return self._replay_result_outcome(op_id, result)

    def _restore_named_inventory(
        self,
        row: "Mapping[str, Any]",
        op_id: str,
        named: EraseName | None,
        owner_token: str,
    ) -> None:
        """Record the subjects a matching operator name restores, marker included.

        A read error is not swallowed: a transient failure must fail this replay to be retried,
        never let it finish without the ``stored_request_damaged`` report.
        """
        if named is None:
            return
        restore = restored_write(row, self.subjects.fetch_subjects(op_id), named)
        if restore is not None:
            self._record_owned(op_id, owner_token, restore)

    def _note_restored_inventory(
        self, op_id: str, recorded_reasons: list[str]
    ) -> list[str]:
        """Add ``stored_request_damaged`` when the durable rows hold the restored marker.

        Read from the marker rows themselves, never process memory, so a crash between the
        restore and the finish still reports it. A read error fails the replay to be retried.
        """
        if (
            has_inventory_restored_marker(self.subjects.fetch_subjects(op_id))
            and STORED_REQUEST_DAMAGED not in recorded_reasons
        ):
            return [*recorded_reasons, STORED_REQUEST_DAMAGED]
        return recorded_reasons

    def _replay_stored_request(
        self,
        row: "Mapping[str, Any]",
        op_id: str,
        named: EraseName | None,
        recorded_reasons: list[str],
    ) -> tuple[StoredRequest, list[str], set[str] | None] | None:
        """The stored request a replay resumes from, or None for a damaged row to quarantine.

        Only a name the row matches finishes a damaged request. The returned reasons are the
        recorded ones, plus ``stored_request_damaged`` for a memory erase.
        """
        try:
            stored = read_request(row, self._request_namespaces(op_id))
        except DamagedEraseRequestError:
            named_finish = self._named_finish_request(row, op_id, named, recorded_reasons)
            if named_finish is None:
                return None
            return named_finish
        return stored, recorded_reasons, None

    def _seed_memory_replay_derived(
        self,
        derived: dict[str, Any],
        fence: ErasureFenceRepository | None,
        op_id: str,
        stored: StoredRequest,
        recorded_reasons: list[str],
    ) -> None:
        """Seed what a memory erase reports: a crash before the graph-step record still reports
        what PREPARE and the seal saw."""
        if stored.group is not None:
            return
        derived["twin_missing"] = stored.twin_missing
        saw_unfenced = getattr(fence, "sealed_unfenced_inflight", None)
        if callable(saw_unfenced) and saw_unfenced(op_id) is True:
            if "unfenced_inflight" not in recorded_reasons:
                recorded_reasons.append("unfenced_inflight")

    def _replay_result_outcome(
        self, op_id: str, result: Mapping[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """The replay outcome and diagnostics the erase body's ``result`` reports."""
        if result.get("reason") == UNLISTED_MEMBERS:
            return DRIFTED, {"observed_error": result["observed_error"]}
        if result.get("reason") == RESIDUAL_CONTENT:
            return DRIFTED, {
                "observed_error": (
                    f"{RESIDUAL_CONTENT}: {sorted(result.get('residual') or {})}"
                )
            }
        if result.get("completed_by_other_owner"):
            return STALE, {"observed_error": "completed by another owner during this claim", "stale": True}
        reason = str(result.get("reason") or "")
        incomplete = list(result.get("incomplete_reasons") or [])
        self._warn_incomplete_replay(op_id, REPLAYED, incomplete)
        diag: dict[str, Any] = {"purged": result.get("purged", {}), "reason": reason}
        if incomplete:
            diag["incomplete_reasons"] = incomplete
        return REPLAYED, diag

    # ------------------------------------------------------------------ graph-step record helpers
    def _stored_gate_epoch(self, conn: sqlite3.Connection, op_id: str) -> int:
        """``MAX(gate_epoch)`` of the observations this op's namespaces hold, or 0 when none.

        Read while the fence is held, so every such row predates the boundary. A missing table is
        0: there is nothing to bound.
        """
        try:
            row = conn.execute(
                "SELECT MAX(gate_epoch) FROM graphiti_observations WHERE namespace IN "
                "(SELECT subject_value FROM erasure_subjects "
                "WHERE op_id = ? AND subject_type = 'NAMESPACE')",
                (op_id,),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            return 0
        return int(row[0]) if row and row[0] is not None else 0

    def _read_graph_step_record(self, op_id: str) -> dict[str, Any] | None:
        """Read this op's durable graph-step record FRESH from the journal, or None.

        Never trusts the passed row: the caller's snapshot can predate the record. A read error
        raises, and so does a damaged record, because "unknown" is not "not recorded": None makes a
        namespace replay seal and delete the whole partition again.
        """
        row = self.journal.get(op_id) or {}
        return parse_graph_step_record(row.get("erasure_graph_step"))

    def _replay_seal_step(
        self,
        fence: ErasureFenceRepository | None,
        *,
        group: str | None,
        scope: str | None,
        namespace_done: bool,
        recorded: bool,
        markers: set[str],
        node_uuids: set[str],
        derived: dict[str, Any],
    ) -> Callable[..., SealResult | None]:
        """The replay's seal, or its take of a fence that must not be sealed again."""
        attempt_fence = fence if isinstance(fence, ErasureFenceRepository) else None

        def seal(op: str, **claim: str | Callable[[], bool]) -> SealResult | None:
            if fence is None:
                return None
            if namespace_done or (recorded and attempt_fence is not None):
                # The graph delete already returned; sealing again would close an open fence, over
                # text written since. An attempt only takes over a fence that still lists the op.
                if attempt_fence is not None:
                    attempt_fence.take_attempt_for_namespace_replay(
                        op, claim["attempt_id"], claim["owns"]
                    )
                return None
            if group:
                # Namespace seals have no member markers. Reacquire the fence and
                # publish its new floor even if the first attempt already released it.
                return fence.seal_namespace(op, scope or group, **claim)
            # Even when all markers are already inventoried, they prove the
            # memory seal committed. Avoid re-expanding a completed closure, unless a target has
            # since moved to a namespace that seal did not close (#1324).
            sealed_keys = self._sealed_namespace_keys(op)
            moved = bool(sealed_keys) and self._moved_out(node_uuids, sealed_keys)
            if (markers and not moved) or not node_uuids:
                if attempt_fence is None:
                    return None
                # No keys: nothing was sealed now. The epoch bounds the purge and the release.
                epoch = attempt_fence.take_attempt_for_memory_replay(
                    op, claim["attempt_id"], claim["owns"]
                )
                return SealResult(sealed_epoch=int(epoch))
            # Following a moved target closes its namespace too; the delete checks each target's own.
            limit = None if derived.get("followed") else derived["caller_namespace"]
            return fence.seal_memory(op, sorted(node_uuids), caller_namespace=limit, **claim)

        return seal

    def _replay_delete_step(
        self,
        op_id: str,
        *,
        owner_token: str,
        group: str | None,
        scope: str | None,
        namespace_done: bool,
        recorded: bool,
        include_newer: bool,
        node_uuids: set[str],
        derived: dict[str, Any],
        mode: str | None,
    ) -> Callable[..., int]:
        """The replay's graph delete, in the shape ``_erase_and_verify`` calls."""

        def delete_graph(
            op: str, closure: list[str], **guard: ErasureAttempt | Callable[..., object]
        ) -> int:
            if namespace_done:
                # Invariant A/B: the record proves this op's namespace graph delete returned.
                return 0
            attempt = guard.get("attempt")
            if recorded and attempt is not None and not attempt.sealed:
                # Recorded and no fence lists the op: the delete is not repeated, but the
                # marked sources it reported still belong in this replay's committed result.
                if not group:
                    self._read_replay_reread_blocked_sources(op_id, derived)
                return 0
            if group:
                # Invariant C: capture current membership, record anything not already a durable
                # subject, then delete. An unreadable membership aborts before the delete. An
                # attempt is held to the stored list instead, unless the operator accepted newer.
                if attempt is None or include_newer:
                    self._record_namespace_members_replay(
                        op_id, group, scope, recorded=node_uuids, record=guard.get("record")
                    )
                    if attempt is not None:
                        self._record_relisted(
                            op_id, owner_token, self._capture_members(group, scope)
                        )
                return self._delete_namespace_graph(
                    group, namespace=scope, mode=mode, attempt=attempt
                )
            targets = sorted(node_uuids.union(closure))
            if not targets and recorded:
                self._read_replay_reread_blocked_sources(op_id, derived)
                return 0
            return (
                self._delete_memory_targets(op, targets, derived, **guard) if targets else 0
            )

        return delete_graph

    def _read_replay_reread_blocked_sources(
        self, op_id: str, derived: dict[str, Any]
    ) -> None:
        """Add the sources a recorded erase marked to a replay's derived result.

        Read-only and best effort: a read failure logs only the exception type and leaves the
        ids empty, so a replay whose graph delete is skipped still commits its result.
        """
        read = getattr(self.graph_adapter, "read_reread_blocked_sources", None)
        if not callable(read):
            return
        try:
            sources = [
                item
                for namespace in _erase_namespaces(derived)
                for item in read(op_id, **({"scope_namespace": namespace} if namespace else {})) or []
            ]
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "erasure %s: reread-blocked source read failed: %s", op_id, type(exc).__name__
            )
            return
        blocked = derived.setdefault("reread_blocked_sources", [])
        for item in sources or []:
            if item and str(item) not in blocked:
                blocked.append(str(item))

    def _early_exit_memory_context(
        self, row: "Mapping[str, Any]", op_id: str
    ) -> tuple[bool, str | None]:
        """Whether this row is a memory erase, and the caller namespace its request stored.

        A namespace group records NAMESPACE subjects and a keyed target, so only a memory erase
        re-reads its blocked sources before an early-exit result is committed. A damaged request
        leaves the namespace unknown, so that read stays unscoped.
        """
        namespaces = self._request_namespaces(op_id)
        try:
            stored = read_request(self._with_stored_request(row), namespaces)
        except DamagedEraseRequestError:
            return not namespaces, None
        return stored.group is None, stored.caller_namespace

    def _replay_early_exit(
        self,
        op_id: str,
        outcome: str,
        diagnostics: Mapping[str, Any],
        *,
        owner_token: str,
        recorded_reasons: "list[str]",
        memory_erase: bool,
        caller_namespace: str | None,
    ) -> tuple[str, dict[str, Any]] | None:
        """The SKIP / WOULD_NEEDS_REVIEW outcomes of a replay, or None to carry on."""
        if outcome == SKIP:
            completed_elsewhere = STALE, {
                "observed_error": "completed by another owner during this claim", "stale": True
            }
            try:
                with owned_mutation(
                    self.journal, op_id, operation_kind=ERASURE_KIND, owner_token=owner_token
                ):
                    found = self._verify_purged_row(op_id, owner_token=owner_token)
            except SagaOwnershipLost:
                if (self.journal.get(op_id) or {}).get("state") != "COMMITTED":
                    raise
                return completed_elsewhere
            recorded_reasons = list(dict.fromkeys([*recorded_reasons, *found]))
            existing = decode_stored_erasure_result(
                (self.journal.get(op_id) or {}).get("erasure_result")
            )
            preserved: list[str] = []
            if existing is not None:
                preserved = list(existing.result.reread_blocked_sources)
            elif memory_erase:
                # The column is written with the commit, so a crash between the sidecar purge and
                # the commit leaves it empty: read a memory erase's sources back, read-only.
                tmp: dict[str, Any] = {"caller_namespace": caller_namespace}
                self._read_replay_reread_blocked_sources(op_id, tmp)
                preserved = list(tmp.get("reread_blocked_sources") or [])
            # _verify_purged_row re-derives bounds, saved queries, census, WAL and observation
            # codes; fence_release_failed cannot be re-derived, which is what `resumed` tells
            # the reader.
            if commit_or_settle(
                self.journal,
                op_id,
                owner_token=owner_token,
                after_graph_work=False,
                observed="no unpurged subjects remain",
                erasure_result=replay_erasure_result(
                    partial(self._read_graph_step_record, op_id), recorded_reasons, preserved
                ),
            ) == COMPLETED_BY_OTHER_OWNER:
                return completed_elsewhere
            self._warn_incomplete_replay(op_id, SKIPPED, recorded_reasons)
            diag = {**diagnostics, **self._recorded_reason_diag(recorded_reasons)}
            saved = read_erasure_result(self.journal.get(op_id) or {})
            sources = (saved or {}).get("reread_blocked_sources")
            if isinstance(sources, list) and sources:
                diag["derived"] = {"reread_blocked_sources": list(sources)}
            return SKIPPED, diag
        if outcome == WOULD_NEEDS_REVIEW:
            return self._quarantine_replay(
                op_id, str(diagnostics.get("observed_error")), owner_token=owner_token
            )
        return None

    def _quarantine_replay(
        self, op_id: str, observed: str, *, owner_token: str
    ) -> tuple[str, dict[str, Any]]:
        self.journal.mark_needs_review(op_id, observed_error=observed, owner_token=owner_token)
        return DRIFTED, {"observed_error": observed}

    def _unpurged_flagged_uuids(self, op_id: str) -> set[str]:
        """The op's FLAGGED_UUID subjects still awaiting their column purge."""
        return {
            str(r["subject_value"])
            for r in self.subjects.fetch_subjects(op_id, unpurged_only=True)
            if r["subject_type"] == "FLAGGED_UUID"
        }

    def _replay_closure_exclusion(
        self,
        op_id: str,
        stored: StoredRequest,
        named_node_uuids: "set[str] | None",
    ) -> set[str]:
        """Keys a memory seal marker must not turn into NODE_UUID delete targets."""
        if stored.group is not None:
            return set()
        rows = self.subjects.fetch_subjects(op_id)
        restored = has_inventory_restored_marker(rows)
        if restored and named_node_uuids is not None:
            # Lost inventory + damaged request: held locks cannot tell targets from entities.
            return set()
        excluded = set(stored.fence_uuids)
        if not restored:
            unpurged_nodes = {
                str(r["subject_value"])
                for r in rows
                if r["subject_type"] == "NODE_UUID" and r.get("purged_at") is None
            }
            excluded |= (
                self.journal.held_lock_uuids(op_id)
                - unpurged_nodes
                - (named_node_uuids or set())
            )
        return excluded

    def _load_replay_inventory(
        self,
        op_id: str,
        *,
        markers: "set[str]",
        owner_token: str,
        exclude: "set[str] | frozenset[str]" = frozenset(),
    ) -> tuple[set[str], set[str], set[str]]:
        """Load NODE_UUID/NAMESPACE/DERIVED_UUID subjects and fold in seal/repair discoveries."""
        pending = self.subjects.fetch_subjects(op_id, unpurged_only=True)
        node_uuids = {str(r["subject_value"]) for r in pending if r["subject_type"] == "NODE_UUID"}
        namespaces = {str(r["subject_value"]) for r in pending if r["subject_type"] == "NAMESPACE"}
        derived_uuids = {
            str(r["subject_value"]) for r in pending if r["subject_type"] == "DERIVED_UUID"
        }
        flagged = {
            str(r["subject_value"]) for r in pending if r["subject_type"] == "FLAGGED_UUID"
        }
        # CF-334: the seal commits before its closure is recorded, so a crash in between leaves
        # closure-only twins known only to their markers.
        sealed_closure = markers - node_uuids - derived_uuids - exclude
        if sealed_closure:
            self._record_owned(
                op_id, owner_token, [("NODE_UUID", u) for u in sorted(sealed_closure)]
            )
            node_uuids |= sealed_closure
        # CF-335: the cascade's flagged items are known only to the graph once it commits; their
        # repair nodes, keyed by the erased uuid, are the durable fact.
        repaired = self._rederive_flagged_uuids(node_uuids | derived_uuids | exclude | flagged)
        if repaired:
            self._record_owned(
                op_id, owner_token, [("FLAGGED_UUID", u) for u in sorted(repaired)]
            )
        return node_uuids, namespaces, derived_uuids

    def _stored_members(self, op_id: str) -> NamespaceMembers | None:
        """The member list a replay is held to, or ``None`` when a stored value is damaged.

        Read from ALL rows, purged ones too. No ``GRAPH_MEMBER`` row (an erase from an older
        version) is an EMPTY list, so nothing is deleted unheld. A read error raises.
        """
        rows = self.subjects.fetch_subjects(op_id)
        hashes = [r["subject_value"] for r in rows if r["subject_type"] == "GRAPH_MEMBER"]
        if not all(isinstance(h, str) and _MEMBER_HASH.fullmatch(h) for h in hashes):
            return None
        uuids = {str(r["subject_value"]) for r in rows if r["subject_type"] == "NODE_UUID"}
        return NamespaceMembers(
            frozenset(uuids) if hashes else frozenset(), frozenset(hashes), 0
        )

    @staticmethod
    def _recorded_reason_diag(reasons: "list[str]") -> dict[str, Any]:
        return {"incomplete_reasons": list(reasons)} if reasons else {}

    def _warn_incomplete_replay(self, op_id: str, outcome: str, reasons: "list[str]") -> None:
        """One warning, op id and fixed codes only, when a replay finishes incomplete (invariant F)."""
        if reasons:
            logger.warning(
                "erasure %s: replay finished %s with incomplete reasons %s",
                op_id,
                outcome,
                sorted(set(reasons)),
            )

    def _record_namespace_members_replay(
        self,
        op_id: str,
        group_id: str,
        scope: str | None,
        *,
        recorded: "set[str]",
        record: Callable[[list[tuple[str, str]]], None] | None = None,
    ) -> None:
        """Capture current namespace members, then record any not already durable subjects (invariant C).

        Capture returning ``None`` aborts before the delete. Members already covered by the durable
        subject inventory are left alone; anything new is recorded before the delete so a replay
        reaches it.
        """
        members = self._capture_namespace_uuids(group_id, scope)
        if members is None:
            raise MembershipCaptureFailedError(
                "namespace membership could not be read; refusing the replay delete"
            )
        unrecorded = {str(u) for u in members} - set(recorded)
        if not unrecorded:
            return
        rows = [("NODE_UUID", u) for u in sorted(unrecorded)]
        if record is not None:
            record(rows)
        else:
            self.subjects.record_subjects(op_id, rows)

    def namespace_graph_step_status(
        self, op_id: str, *, named: EraseName | None = None
    ) -> tuple[bool | None, int | None]:
        """Public read-only check for the operator command (Unit 2 consumes it).

        Returns ``(recorded, unrecorded_members)``:

        * ``recorded`` -- whether the op's graph step is durable; ``None`` when the row is missing.
          A damaged record counts as not durable, so the operator command asks for
          ``--include-newer``.
        * ``unrecorded_members`` -- count of current namespace members that are not recorded subjects;
          ``0`` for a memory op or an already-recorded op; ``None`` when membership cannot be read.
        """
        row = self.journal.get(op_id)
        if row is None:
            return None, None
        recorded = _has_valid_record(row)
        if recorded:
            return True, 0
        rows = list(
            _effective_subject_rows(row, self.subjects.fetch_subjects(op_id), named)
        )
        namespaces = subject_values(rows, "NAMESPACE")
        group, scope = inventory_scope(row, namespaces)
        if group is None:
            return recorded, 0
        recorded_members = subject_values(rows, "NODE_UUID")
        hashes = subject_values(rows, "GRAPH_MEMBER")
        members = self._capture_namespace_uuids(group, scope)
        if members is None:
            return recorded, None
        return recorded, len(
            {
                str(u)
                for u in members
                if str(u) not in recorded_members and member_hash(f"uuid|{u}") not in hashes
            }
        )

    def namespace_newer_members(
        self, op_id: str, *, named: EraseName | None = None
    ) -> int | None:
        """Current members that an operator's ``--include-newer`` run added to an unfinished erase.

        A member counts when its earliest recorded row (uuid or identity hash) is no older than
        the first operator claim. ``0`` without such a claim, for a memory erase or a recorded
        graph step; ``None`` when membership cannot be read.
        """
        row = self.journal.get(op_id)
        if row is None or _has_valid_record(row):
            return 0
        claimed = self._first_operator_claim(op_id)
        if claimed is None:
            return 0
        recorded = self.subjects.fetch_subjects(op_id)
        rows = list(_effective_subject_rows(row, recorded, named))
        namespaces = subject_values(rows, "NAMESPACE")
        group, scope = inventory_scope(row, namespaces)
        if group is None:
            return 0
        members = self._capture_namespace_uuids(group, scope)
        if members is None:
            return None
        first: dict[str, datetime] = {}
        for r in recorded:
            if r["subject_type"] in ("NODE_UUID", "GRAPH_MEMBER"):
                value = str(r["subject_value"])
                recorded_at = datetime.fromisoformat(r["recorded_at"])
                first[value] = min(recorded_at, first.get(value, recorded_at))
        newer = 0
        for uuid in {str(u) for u in members}:
            times = [first[k] for k in (uuid, member_hash(f"uuid|{uuid}")) if k in first]
            newer += bool(times) and min(times) >= claimed
        return newer

    def _first_operator_claim(self, op_id: str) -> datetime | None:
        """When an operator first claimed the row, or None."""
        with contextlib.closing(self._connect()) as conn, conn:
            claims = conn.execute(
                "SELECT claimed_at FROM graph_operation_claims "
                "WHERE op_id = ? AND claim_kind LIKE 'operator:%'",
                (op_id,),
            ).fetchall()
        return min((datetime.fromisoformat(c[0]) for c in claims), default=None)

    def is_namespace_erase_without_record(
        self, op_id: str, *, named: EraseName | None = None
    ) -> bool:
        """True when ``op_id`` is a namespace erase whose graph step is not durably recorded.

        The operator command uses this to refuse finishing such a row: a replay would delete the
        whole namespace partition, including memories stored since the original erase ran. Reuses
        the same subject fetch and record parse ``namespace_graph_step_status`` reads.
        """
        row = self.journal.get(op_id)
        if row is None:
            return False
        if _has_valid_record(row):
            return False
        rows = list(
            _effective_subject_rows(row, self.subjects.fetch_subjects(op_id), named)
        )
        namespaces = subject_values(rows, "NAMESPACE")
        group, _scope = inventory_scope(row, namespaces)
        return group is not None

    # ------------------------------------------------------------------ helpers
    def _delete_namespace_graph(
        self,
        group_id: str,
        *,
        namespace: str | None,
        mode: str | None,
        attempt: ErasureAttempt | None = None,
    ) -> int:
        """Delete the graph partition and its raw TurnEvidence inside the durable saga.

        ``MemoryGraphAdapter.delete_namespace`` handles the group_id/scalar/event graph but
        TurnEvidence is keyed by its logical namespace. For every non-default silo the Graphiti
        group id is the namespace itself, so a direct coordinator call that omits the redundant
        ``namespace=`` argument must still purge that same TurnEvidence partition. Running both
        deletes here means a crash after either one leaves this erasure PREPARED and replayable
        instead of leaving raw prompts outside the journal.

        An erase records the retry keys of those nodes first (ADR 0028 decision 2). Only a stored
        reset skips it; ``mode=None`` (unreadable) records.
        """
        fence = self._erasure_fence()
        if mode != RESET_MODE and isinstance(fence, ErasureFenceRepository):
            if attempt is None:
                raise RuntimeError("erased keys cannot be recorded without a fence attempt")
            fence.record_namespace_keys(attempt, group_id, namespace)
        guard = {} if attempt is None else {"attempt": attempt}
        deleted = int(
            self.graph_adapter.delete_namespace(group_id, namespace=namespace, **guard) or 0
        )
        logical_namespace = str(namespace or group_id).strip()
        purge_turn_evidence = getattr(self.graph_adapter, "purge_turn_evidence", None)
        if logical_namespace and callable(purge_turn_evidence):
            deleted += int(purge_turn_evidence(logical_namespace, **guard) or 0)
        return deleted

    def _delete_memory_targets(
        self,
        op_id: str,
        targets: list[str],
        derived: dict[str, Any],
        *,
        attempt: ErasureAttempt | None = None,
        record: Callable[[list[tuple[str, str]]], Any] | None = None,
        owned: Callable[[], contextlib.AbstractContextManager[sqlite3.Connection]] | None = None,
    ) -> int:
        """Delete each target with the whole erasure's uuids in scope, then scrub merge audits.

        The targets' retry keys are recorded before the first delete (ADR 0028 decision 2). The
        pre-delete merge-audit scrub runs before the first cascade and checkpoints the ids it
        reports, so they survive the delete; the post-delete pass still runs with the deleted
        entity ids. Both passes can meet the same unreadable entry, so their unscrubbed counts
        are folded with ``max`` rather than summed.
        """
        guard = {} if attempt is None else {"attempt": attempt}
        record = record or partial(self.subjects.record_subjects, op_id)
        detailed = getattr(self.graph_adapter, "delete_memory_detailed", None)
        fence = self._erasure_fence()
        scopes = self._target_scopes(targets, derived)
        if isinstance(fence, ErasureFenceRepository):
            if attempt is None:
                raise RuntimeError("erased keys cannot be recorded without a fence attempt")
            if owned is not None:
                claim_late_entities_step(
                    graph_adapter=self.graph_adapter,
                    subjects=self.subjects,
                    op_id=op_id,
                    targets=list(targets),
                    derived=derived,
                    owned=owned,
                )
            for namespace in dict.fromkeys(scopes.values()):
                own = [target for target in targets if scopes[target] == namespace]
                fence.record_memory_keys(attempt, own, namespace)
        receipt = {"receipt_op": op_id} if isinstance(fence, ErasureFenceRepository) else {}
        deleted = 0
        # Persist each cascade result before another graph call can fail or the fence releases.
        # Replay uses the op inventory. Flagged items remain live and must not be denylisted.
        known = set(targets)
        flagged: set[str] = set()

        def checkpoint() -> None:
            extra = derived["extra_uuids"] - known
            live = (set(derived["entities_flagged"]) | set(derived["edges_flagged"])) - known - extra - flagged
            if extra or live:
                record(
                    [("DERIVED_UUID", u) for u in sorted(extra)]
                    + [("FLAGGED_UUID", u) for u in sorted(live)]
                )
                known.update(extra)
                flagged.update(live)

        pre_unscrubbed = self._run_merge_audit_scrub(
            derived,
            "scrub_merge_audit_before_erase",
            targets,
            receipt=receipt,
            guard=guard,
            checkpoint=checkpoint,
        )
        derived["merge_audits_unscrubbed"] += pre_unscrubbed
        for target in targets:
            result = (
                detailed(
                    target,
                    erased_uuids=list(targets),
                    deletable_entity_uuids=sorted(derived.get("deletable") or ()),
                    **receipt,
                    **guard,
                    **({"scope_namespace": scopes[target]} if scopes[target] else {}),
                )
                if callable(detailed)
                else None
            )
            if isinstance(result, dict):
                touched = bool(result.get("touched"))
                _fold_derived(derived, result)
                checkpoint()
            else:
                touched = bool(self.graph_adapter.delete_memory(target))
            deleted += 1 if touched else 0
        after_unscrubbed = self._run_merge_audit_scrub(
            derived,
            "scrub_merge_audit_for_episodes",
            targets,
            deleted=sorted(derived["entities_deleted"]),
            receipt=receipt,
            guard=guard,
            checkpoint=checkpoint,
        )
        derived["merge_audits_unscrubbed"] += max(0, after_unscrubbed - pre_unscrubbed)
        return deleted

    def _run_merge_audit_scrub(
        self,
        derived: dict[str, Any],
        method_name: str,
        targets: list[str],
        *,
        deleted: list[str] | None = None,
        receipt: dict[str, Any],
        guard: dict[str, Any],
        checkpoint: Callable[[], None],
    ) -> int:
        """Call one adapter merge-audit scrub, fold a dict result, return its unscrubbed count.

        The two passes may see the same unreadable entry, so the caller folds the returned
        counts with ``max``. An absent method or a non-dict result folds nothing.
        """
        method = getattr(self.graph_adapter, method_name, None)
        if not callable(method):
            return 0
        args = (list(targets),) if deleted is None else (list(targets), deleted)
        unscrubbed = 0
        for namespace in _erase_namespaces(derived):
            result = method(
                *args,
                **receipt,
                **guard,
                **({"namespace": namespace} if namespace else {}),
            )
            if not isinstance(result, dict):
                continue
            derived["merge_audits_tombstoned"] += int(result.get("merge_audits_tombstoned") or 0)
            derived["extra_uuids"].update(
                str(u) for u in result.get("merge_absorbed_uuids") or [] if u
            )
            checkpoint()
            unscrubbed += int(result.get("merge_audits_unscrubbed") or 0)
        return unscrubbed

    def _connect(self) -> sqlite3.Connection:
        """One connection over the shared sidecar file, so intent and inventory are atomic."""
        # The shared seam sets secure_delete=ON, temp_store=MEMORY, WAL and the busy timeout.
        return connect_telemetry_db(self.journal.db_path)

    def _capture_members(
        self, group_id: str, namespace: str | None
    ) -> NamespaceMembers | None:
        """List every node the two namespace deletes would remove, or ``None`` when unreadable."""
        try:
            return self.graph_adapter.capture_namespace_members(group_id, namespace=namespace)
        except AttributeError:
            raise
        except Exception as exc:  # noqa: BLE001
            # Type only: the message and the namespace name can both identify erased content.
            logger.warning(
                "erasure: could not list namespace members (%s); abstaining before any graph "
                "deletion",
                type(exc).__name__,
            )
            return None

    def _capture_namespace_uuids(
        self, group_id: str, namespace: str | None
    ) -> list[str] | None:
        """Enumerate the partition UUIDs, or ``None`` when membership could not be read."""
        try:
            return [
                str(u)
                for u in (
                    self.graph_adapter.capture_namespace_uuids(
                        group_id,
                        namespace=namespace,
                    )
                    or []
                )
                if u
            ]
        except AttributeError:
            raise
        except Exception as exc:  # noqa: BLE001
            # Type only: the message and the namespace name can both identify erased content.
            logger.warning(
                "erasure: could not capture namespace membership (%s); abstaining before "
                "any graph deletion",
                type(exc).__name__,
            )
            return None

    def _departed_preflight(
        self,
        group_id: str,
        namespace: str | None,
        member_uuids: Iterable[str],
        *,
        dry_run: bool,
    ) -> tuple[set[str] | None, str | None]:
        """Departed uuids for this erase, or the error type name when they cannot be read.

        The error type alone: the message and the namespace name can both identify erased content.
        """
        try:
            found = self._departed_uuids(
                group_id, namespace, member_uuids, dry_run=dry_run
            )
        except AttributeError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "erasure: could not read departed history (%s); abstaining before any graph "
                "deletion",
                type(exc).__name__,
            )
            return None, type(exc).__name__
        return found, None

    def _departed_step_and_relist(
        self,
        group_id: str,
        namespace: str | None,
        member_uuids: Iterable[str],
        *,
        lists_members: bool,
    ) -> tuple[Callable[[], set[str]], Callable[[], NamespaceMembers | None] | None]:
        """The departed-uuid step of an erase, and the member relist it excludes from that purge.

        The relist is ``None`` unless the attempt fence lists members. When it does, every uuid it
        lists is recorded as a ``NODE_UUID`` member, so the departed step leaves it out.
        """
        relisted_uuids = set(member_uuids)

        def capture_relisted_members() -> NamespaceMembers | None:
            listed = self._capture_members(group_id, namespace)
            if listed is not None:
                relisted_uuids.update(listed.node_uuids)
            return listed

        relist = capture_relisted_members if lists_members else None
        return partial(self._departed_uuids, group_id, namespace, relisted_uuids), relist

    def _replay_departed_step(
        self,
        group: str | None,
        scope: str | None,
        node_uuids: Iterable[str],
        *,
        namespace_done: bool,
    ) -> Callable[[], set[str]] | None:
        """The departed-uuid step of a replay; none for a namespace whose graph step is recorded."""
        if group is None or namespace_done:
            return None
        return partial(self._departed_uuids, group, scope, node_uuids)

    def _departed_uuids(
        self,
        group_id: str,
        namespace: str | None,
        member_uuids: Iterable[str],
        *,
        dry_run: bool = False,
    ) -> set[str]:
        """Sidecar history uuids for items that already left this namespace (#895)."""
        return departed_for_namespace(
            self.graph_adapter,
            self.journal.db_path,
            group_id,
            namespace,
            member_uuids=member_uuids,
            dry_run=dry_run,
        )


def _membership_failed(
    group_id: str, namespace: str | None, *, error: str | None = None
) -> dict[str, Any]:
    """The abstain reply when namespace membership or departed history could not be read."""
    return {
        "reason": MEMBERSHIP_CAPTURE_FAILED,
        "namespace": group_id,
        "scoped_namespace": namespace,
        "diagnostics": {
            "error": error
            or (
                "namespace membership could not be enumerated; erasure abstained "
                "rather than deleting the graph that is the only source of the subject set"
            )
        },
    }


def _member_subjects(members: NamespaceMembers) -> list[tuple[str, str]]:
    """The durable rows of a member list: every uuid, and every identity hash (``uuid|`` too)."""
    return [("NODE_UUID", u) for u in sorted(members.node_uuids)] + [
        ("GRAPH_MEMBER", h) for h in sorted(members.graph_members)
    ]


def _erase_namespaces(derived: Mapping[str, Any]) -> list[str | None]:
    """The namespaces a memory erase works in: its own (None for no limit), then those followed."""
    scope = derived.get("caller_namespace")
    return [scope, *sorted(derived.get("followed") or ())] if scope else [None]


def _new_derived() -> dict[str, Any]:
    """Mutable accumulator for derived-cleanup results across one erasure's graph deletes."""
    return {
        "entities_deleted": [],
        "entities_flagged": [],
        "edges_deleted": [],
        "edges_flagged": [],
        "unknown_provenance": 0,
        "conflicts_deleted": 0,
        "twin_missing": False,
        "merge_audits_tombstoned": 0,
        "merge_audits_unscrubbed": 0,
        "leftover_views_scrubbed": 0,
        "leftover_notes_deleted": 0,
        "reread_blocked_sources": [],
        "extra_uuids": set(),
        "deletable": set(),
    }


def _bounds_to_dict(bounds: NamespaceBounds) -> dict[str, object]:
    """The wire shape of frozen purge bounds: ``{"ids": {table: int}, "sealed_epoch": int}``."""
    return {
        "ids": {str(table): int(bound) for table, bound in bounds.id_bounds.items()},
        "sealed_epoch": int(bounds.sealed_epoch),
    }


def _lock_owned_row(conn: sqlite3.Connection, op_id: str, owner_token: str) -> None:
    """Start the write transaction, then prove the PREPARED row is still this run's."""
    conn.execute("BEGIN IMMEDIATE")
    owned = conn.execute(
        "SELECT 1 FROM graph_operations "
        "WHERE op_id = ? AND state = 'PREPARED' AND owner_token = ?",
        (op_id, owner_token),
    ).fetchone()
    if owned is None:
        raise ErasureAttemptLostError("owner token no longer owns the PREPARED journal row")


def _clear_own_error(conn: sqlite3.Connection, op_id: str, owner_token: str) -> None:
    """Drop this erase's own error text, which can quote the content being erased.

    The purge skips unresolved rows, so it does not reach this one. Bound to this writer's claim
    (#406): a writer that lost the row must not rewrite evidence its new owner recorded.
    """
    conn.execute(
        "UPDATE graph_operations SET last_error = NULL "
        "WHERE op_id = ? AND state = 'PREPARED' AND owner_token = ?",
        (op_id, owner_token),
    )


def _forget_flagged_subjects(conn: sqlite3.Connection, op_id: str) -> None:
    """Drop this op's FLAGGED_UUID preview rows: the seal refused, so nothing was erased.

    A replay's cascade records the survivors again; NODE_UUID and the other rows stay.
    """
    conn.execute(
        "DELETE FROM erasure_subjects WHERE op_id = ? AND subject_type = 'FLAGGED_UUID'",
        (op_id,),
    )


def _has_valid_record(row: Mapping[str, Any]) -> bool:
    raw = row.get("erasure_graph_step")
    return raw is not None and not graph_step_record_is_invalid(raw)


def _bounds_incomplete(conn: sqlite3.Connection, op_id: str, bounds: NamespaceBounds) -> bool:
    """Whether this op's purge could not reach old rows because its record lacks a table's bound.

    The purge reads a missing bound as 0 and never deletes beyond a known bound, so such a table
    keeps its old rows. Only namespace matches are bounded, so an op with no NAMESPACE subject
    (purged or not) misses nothing. Recomputed on every run; nothing is stored for it.
    """
    is_namespace_erase = conn.execute(
        "SELECT 1 FROM erasure_subjects WHERE op_id = ? AND subject_type = 'NAMESPACE' LIMIT 1",
        (op_id,),
    ).fetchone()
    return is_namespace_erase is not None and bool(namespace_bounds_missing_tables(conn, bounds))


def _fold_derived(derived: dict[str, Any], result: Mapping[str, Any]) -> None:
    for key in ("entities_deleted", "entities_flagged", "edges_deleted", "edges_flagged"):
        for item in result.get(f"derived_{key}_uuids") or []:
            if item and item not in derived[key]:
                derived[key].append(str(item))
    derived["unknown_provenance"] += int(result.get("derived_unknown_provenance") or 0)
    derived["conflicts_deleted"] += int(result.get("derived_conflicts_deleted") or 0)
    for key in ("leftover_views_scrubbed", "leftover_notes_deleted"):
        derived[key] += int(result.get(key) or 0)
    for item in result.get("reread_blocked_sources") or []:
        if item and str(item) not in derived["reread_blocked_sources"]:
            derived["reread_blocked_sources"].append(str(item))
    # Deleted derived items must be in the purge set, whether or not the preview saw them.
    derived["extra_uuids"].update(
        str(u)
        for key in (
            "derived_entities_deleted_uuids",
            "derived_edges_deleted_uuids",
            "sibling_assertion_uuids",
        )
        for u in result.get(key) or []
        if u
    )


def _canonical(payload: dict[str, Any]) -> str:
    import json

    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


__all__ = [
    "DELETION_SUCCEEDED_REASONS",
    "ERASED",
    "ERASED_INCOMPLETE",
    "ERASURE_KIND",
    "ErasureCoordinator",
    "GRAPH_ALREADY_ABSENT",
    "MEMBERSHIP_CAPTURE_FAILED",
    "MembershipCaptureFailedError",
    "NOTHING_TO_ERASE",
    "PREPARE_FAILED",
    "RESIDUAL_CONTENT",
]
