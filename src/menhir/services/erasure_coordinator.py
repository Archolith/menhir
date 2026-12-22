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
import sqlite3
import uuid as uuidlib
from dataclasses import dataclass, field
from typing import Any, Mapping

from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
from menhir.infrastructure.erasure_fence import (
    ErasureFenceRepository,
    SealResult,
)
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.telemetry import connect_telemetry_db
from menhir.infrastructure.telemetry.erasure_purge import (
    ErasureSubjects,
    count_residual_content,
    count_unaddressable_content,
    purge_content,
)
from menhir.services.saga_reconcile_outcomes import (
    DRIFTED,
    REPLAYED,
    SKIP,
    SKIPPED,
    STALE,
    WOULD_NEEDS_REVIEW,
    WOULD_REPLAY,
)
from menhir.services.saga_writer_heartbeat import owned_mutation
from menhir.services.saga_writer_outcomes import (
    COMPLETED_BY_OTHER_OWNER,
    commit_or_settle,
    quarantine_after_graph_work,
)
from menhir.clock import utc_now_iso as _utc_now_iso

logger = logging.getLogger(__name__)

ERASURE_KIND = "EXPLICIT_ERASURE"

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
        twins = [str(t) for t in (twin_lookup(node_uuid) if callable(twin_lookup) else []) if t]
        evidence_lookup = getattr(self.graph_adapter, "erasure_evidence_uuids", None)
        evidence: list[str] = []
        if callable(evidence_lookup):
            for base in [node_uuid, *twins]:
                found = (
                    evidence_lookup(base, caller_namespace=scope)
                    if scope
                    else evidence_lookup(base)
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
        outcome = self._run(
            # DERIVED_UUID is purge-only: replay must never delete a derived node by uuid.
            subjects=[("NODE_UUID", target) for target in targets]
            + [("DERIVED_UUID", u) for u in derived_uuids],
            purge=_subjects_for_uuids(set(targets) | set(derived_uuids)),
            request={"targets": targets, "fence_uuids": fence, "namespace": None,
                     "caller_namespace": caller_namespace},
            target_uuid=node_uuid,
            target_key=None,
            delete_graph=lambda op, closure: self._delete_memory_targets(
                op, list(dict.fromkeys([*targets, *closure])), derived
            ),
            dry_run=dry_run,
            derived=derived,
            seal=(
                lambda op_id: erasure_fence.seal_memory(op_id, targets, caller_namespace=scope)
            ) if erasure_fence is not None else None,
        )
        # A twin linked after the targets were resolved keeps the queue node as a flagged
        # tombstone (B-1). Erase it now; the sweep's pending retry covers a crash before this.
        pending = getattr(self.graph_adapter, "erasure_compensation_pending", None)
        if _follow_late_twin and not dry_run and callable(pending) and pending(node_uuid):
            follow = self.erase_memory(
                node_uuid, caller_namespace=caller_namespace, _follow_late_twin=False
            )
            clear = getattr(self.graph_adapter, "clear_erasure_compensation", None)
            if callable(clear):
                clear(node_uuid)
            outcome = {**outcome, "late_twin_erased": follow.get("reason")}
            # CF-325: a follow-up that is itself erased_incomplete left residue; the outer reply
            # must not stay a success class over it.
            if follow.get("reason") not in DELETION_SUCCEEDED_REASONS:
                outcome["reason"] = ERASED_INCOMPLETE
                outcome["incomplete_reasons"] = list(
                    dict.fromkeys(
                        [
                            *outcome.get("incomplete_reasons", []),
                            "late_twin_erase_failed",
                            *(follow.get("incomplete_reasons") or []),
                        ]
                    )
                )
        return outcome

    def erase_namespace(
        self, group_id: str, *, namespace: str | None = None, dry_run: bool = False
    ) -> dict[str, Any]:
        """Erase a namespace graph partition, TurnEvidence, and addressable sidecar content."""
        group_id = (group_id or "").strip()
        if not group_id:
            return {"reason": NOTHING_TO_ERASE, "subjects": 0}

        member_uuids = self._capture_namespace_uuids(group_id, namespace)
        if member_uuids is None:
            return {
                "reason": MEMBERSHIP_CAPTURE_FAILED,
                "namespace": group_id,
                "scoped_namespace": namespace,
                "diagnostics": {
                    "error": "namespace membership could not be enumerated; erasure abstained "
                    "rather than deleting the graph that is the only source of the subject set"
                },
            }

        subject_rows: list[tuple[str, str]] = [("NAMESPACE", group_id)]
        if namespace and namespace != group_id:
            subject_rows.append(("NAMESPACE", namespace))
        subject_rows.extend(("NODE_UUID", u) for u in member_uuids)
        namespaces = {group_id} | ({namespace} if namespace else set())

        erasure_fence = self._erasure_fence()
        return self._run(
            subjects=subject_rows,
            purge=_subjects_for_uuids(
                set(member_uuids), namespaces=frozenset(n for n in namespaces if n)
            ),
            request={
                "targets": [],
                "namespace": group_id,
                "scoped_namespace": namespace,
                "member_count": len(member_uuids),
            },
            target_uuid=None,
            target_key=f"erasure:namespace:{group_id}",
            delete_graph=lambda _op, closure: self._delete_namespace_graph(
                group_id, namespace=namespace
            ),
            dry_run=dry_run,
            seal=(
                lambda op_id: erasure_fence.seal_namespace(op_id, str(namespace or group_id))
            ) if erasure_fence is not None else None,
        )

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
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s abstained: PREPARE failed: %s", ERASURE_KIND, exc)
            return {
                "reason": PREPARE_FAILED,
                "diagnostics": {"error": f"{type(exc).__name__}: {exc}"},
            }

        with owned_mutation(self.journal, op_id, operation_kind=ERASURE_KIND, owner_token=token):
            return self._erase_and_verify(
                op_id=op_id,
                owner_token=token,
                purge=purge,
                delete_graph=delete_graph,
                derived=derived,
                seal=seal,
            )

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
        deleted, flagged = fence.read_purge_receipt(op_id)
        if deleted or flagged:
            self.subjects.record_subjects(
                op_id,
                [("DERIVED_UUID", u) for u in sorted(deleted)]
                + [("FLAGGED_UUID", u) for u in sorted(flagged)],
            )
            fence.clear_purge_receipt(op_id)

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
    ) -> dict[str, Any]:
        """Seal, delete graph state, release, purge the sidecar, verify, then transition."""
        if derived is None:
            derived = _new_derived()
        incomplete_reasons: list[str] = []
        sealed: SealResult | None = None
        try:
            if seal is not None:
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
                    with contextlib.closing(self._connect()) as conn, conn:
                        self.subjects.record_subjects(
                            op_id, [("NODE_UUID", u) for u in closure], conn=conn
                        )
                        conn.commit()
                    purge = _subjects_for_uuids(
                        set(purge.node_uuids) | set(closure), namespaces=frozenset(purge.namespaces)
                    )
                if sealed.unfenced_inflight:
                    incomplete_reasons.append("unfenced_inflight")
            graph_deleted = int(delete_graph(op_id, closure) or 0)
        except Exception as exc:  # noqa: BLE001
            self.journal.record_attempt(
                op_id,
                error=f"{type(exc).__name__}: {exc}",
                owner_token=owner_token,
            )
            raise
        finally:
            if seal is not None or release_fence:
                fence = self._erasure_fence()
                if fence is not None:
                    if isinstance(fence, ErasureFenceRepository) and not purge.namespaces:
                        # If persistence fails, leave the fence and PREPARED row for replay.
                        self._checkpoint_graph_receipt(fence, op_id)
                    try:
                        fence.release(op_id)
                    except GraphOperationNotImplemented:
                        raise
                    except Exception:  # noqa: BLE001
                        # Markers stay and the orphan sweep releases the epoch later.
                        logger.warning("erasure %s: fence release failed", op_id, exc_info=True)
                        incomplete_reasons.append("fence_release_failed")

        try:
            # #527: a queued observability row for this subject must land before the purge,
            # not after it. Timing out raises, so the erasure stays PREPARED and retryable.
            from menhir.infrastructure.telemetry.async_writer import TELEMETRY_WRITER
            from menhir.infrastructure.telemetry.helpers import _SQLITE_BUSY_TIMEOUT_S

            TELEMETRY_WRITER.drain_strict(_SQLITE_BUSY_TIMEOUT_S * 2)
            with contextlib.closing(self._connect()) as conn, conn:
                # This erasure's own row is still PREPARED (the purge skips unresolved rows), but
                # a recorded attempt's exception text can quote the content being erased.
                # Bound to this writer's claim (#406): a writer that lost the row must not rewrite
                # whatever evidence its new owner recorded.
                conn.execute(
                    "UPDATE graph_operations SET last_error = NULL "
                    "WHERE op_id = ? AND state = 'PREPARED' AND owner_token = ?",
                    (op_id, owner_token),
                )
                # Op-keyed: the purge and census read subjects by subquery over erasure_subjects,
                # never as one bound variable per member (40k-member erases). Rows are blanked,
                # not deleted; secure_delete plus scheduled compaction removes the old bytes.
                op_purge = ErasureSubjects(op_id=op_id)
                result = purge_content(conn, op_purge, dry_run=False)
                leftover = count_residual_content(conn, op_purge)
                if not leftover:
                    self.subjects.mark_purged(op_id, conn=conn)
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            self.journal.record_attempt(
                op_id,
                error=f"{type(exc).__name__}: {exc}",
                owner_token=owner_token,
            )
            raise

        # Best effort: fold the WAL so purged pages do not linger in it.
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
            logger.warning("erasure %s: wal_checkpoint(TRUNCATE) failed: %s", op_id, exc)
        if not wal_checkpoint_complete:
            logger.warning("erasure %s: WAL checkpoint did not complete (busy reader/writer)", op_id)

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

        try:
            # Residuals read zero: the NULL-payload observation rows and their index can go.
            from menhir.infrastructure import graphiti_observation_store as _obs

            with contextlib.closing(self._connect()) as conn, conn:
                _obs.drop_purged(_obs.purged_digests(conn, op_purge), conn=conn)
                conn.commit()
        except Exception:  # noqa: BLE001
            logger.warning("erasure %s: dropping purged observations failed", op_id, exc_info=True)

        try:
            with contextlib.closing(self._connect()) as conn, conn:
                stranded = count_unaddressable_content(conn)
            stranded_known = True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "erasure %s: unaddressable census failed, refusing to report completeness: %s",
                op_id,
                exc,
            )
            stranded, stranded_known = {}, False

        settled = commit_or_settle(
            self.journal,
            op_id,
            owner_token=owner_token,
            after_graph_work=True,
            observed="erasure graph and sidecar purge complete",
        )
        purged_total = sum(result.rows_affected.values())
        if graph_deleted:
            reason = ERASED
        elif purged_total:
            reason = GRAPH_ALREADY_ABSENT
        else:
            reason = NOTHING_TO_ERASE

        derived_summary = {
            "entities_deleted": len(derived["entities_deleted"]),
            "entities_flagged": len(derived["entities_flagged"]),
            "edges_deleted": len(derived["edges_deleted"]),
            "edges_flagged": len(derived["edges_flagged"]),
            "unknown_provenance": int(derived["unknown_provenance"]),
            "conflicts_deleted": int(derived["conflicts_deleted"]),
            "twin_missing": bool(derived["twin_missing"]),
            "merge_audits_tombstoned": int(derived["merge_audits_tombstoned"]),
            "merge_audits_unscrubbed": int(derived["merge_audits_unscrubbed"]),
        }
        for flag, why in (
            (stranded, "unaddressable_content"),
            (not stranded_known, "unaddressable_census_failed"),
            (derived_summary["unknown_provenance"] > 0, "unknown_provenance"),
            # An unparseable merge_audit entry naming the target may still hold its text.
            (derived_summary["merge_audits_unscrubbed"] > 0, "merge_audits_unscrubbed"),
            (derived_summary["twin_missing"], "twin_missing"),
            (not wal_checkpoint_complete, "wal_checkpoint_incomplete"),
        ):
            if flag and reason in (ERASED, GRAPH_ALREADY_ABSENT):
                incomplete_reasons.append(why)
        if incomplete_reasons:
            reason = ERASED_INCOMPLETE

        return {
            **({"completed_by_other_owner": True} if settled == COMPLETED_BY_OTHER_OWNER else {}),
            **({"incomplete_reasons": incomplete_reasons} if reason == ERASED_INCOMPLETE else {}),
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

    # ------------------------------------------------------------------ recovery
    def classify_prepared_row(
        self, row: "Mapping[str, Any]"
    ) -> tuple[str, dict[str, Any]]:
        """Decide what a PREPARED erasure row needs, without mutating anything."""
        op_id = str(row.get("op_id") or "")
        if not op_id:
            return WOULD_NEEDS_REVIEW, {"observed_error": "erasure row has no op_id"}
        try:
            subjects = self.subjects.fetch_subjects(op_id, unpurged_only=True)
        except Exception as exc:  # noqa: BLE001
            # The exception text can quote the content being erased, so only the type name is
            # recorded on the row; the type is logged with the op id for triage.
            logger.warning(
                "erasure %s: subject inventory unreadable: %s", op_id, type(exc).__name__
            )
            return WOULD_NEEDS_REVIEW, {
                "observed_error": f"subject inventory unreadable: {type(exc).__name__}"
            }
        if not subjects:
            return SKIP, {"reason": "no unpurged subjects"}
        return WOULD_REPLAY, {"subjects": len(subjects)}

    def replay_prepared_row(
        self, row: "Mapping[str, Any]", *, owner_token: str
    ) -> tuple[str, dict[str, Any]]:
        """Resume one crashed erasure from its durable subject inventory.

        Graph deletion is part of the same fail-closed replay body as sidecar purge. The old replay
        caught graph-delete exceptions, logged them, and then committed the sidecar purge anyway;
        that could terminally mark an erasure whose graph state was still present.
        """
        op_id = str(row.get("op_id") or "")
        outcome, diagnostics = self.classify_prepared_row(row)
        if outcome == SKIP:
            if commit_or_settle(
                self.journal,
                op_id,
                owner_token=owner_token,
                after_graph_work=False,
                observed="no unpurged subjects remain",
            ) == COMPLETED_BY_OTHER_OWNER:
                return STALE, {"observed_error": "completed by another owner during this claim", "stale": True}
            return SKIPPED, dict(diagnostics)
        if outcome == WOULD_NEEDS_REVIEW:
            observed = str(diagnostics.get("observed_error"))
            self.journal.mark_needs_review(
                op_id, observed_error=observed, owner_token=owner_token
            )
            return DRIFTED, {"observed_error": observed}

        pending = self.subjects.fetch_subjects(op_id, unpurged_only=True)
        node_uuids = {
            str(r["subject_value"])
            for r in pending
            if r["subject_type"] == "NODE_UUID"
        }
        namespaces = {
            str(r["subject_value"])
            for r in pending
            if r["subject_type"] == "NAMESPACE"
        }
        derived_uuids = {
            str(r["subject_value"]) for r in pending if r["subject_type"] == "DERIVED_UUID"
        }
        # CF-334: the seal commits before its closure is recorded here, so a crash in between
        # leaves closure-only twins known only to their markers. Read them back by op id.
        markers = self._sealed_closure_uuids(op_id)
        sealed_closure = markers - node_uuids - derived_uuids
        if sealed_closure:
            self.subjects.record_subjects(
                op_id, [("NODE_UUID", u) for u in sorted(sealed_closure)]
            )
            node_uuids |= sealed_closure
        # CF-335: the cascade's flagged items are known only to the graph once it commits; a
        # crash before the first attempt recorded them leaves their repair nodes, keyed by the
        # erased uuid, as the durable fact.
        repaired = self._rederive_flagged_uuids(node_uuids | derived_uuids)
        if repaired:
            self.subjects.record_subjects(
                op_id, [("FLAGGED_UUID", u) for u in sorted(repaired)]
            )
        purge = _subjects_for_uuids(
            node_uuids | derived_uuids, namespaces=frozenset(namespaces)
        )

        # CF-271/F5: the replay mutates the graph and sidecar exactly as the first attempt does, so it
        # holds the same ownership heartbeat and revocation predicate the dispatcher's claim began.
        derived = _new_derived()
        # Still fenced: the row is PREPARED, so its participant locks (incl. fence_uuids) hold.
        derived["deletable"] = set(_request_fence_uuids(row))
        derived["caller_namespace"] = _request_caller_namespace(row)
        fence = self._erasure_fence()
        group, scope = _replay_namespace_scope(row, namespaces)

        def seal(op: str) -> SealResult | None:
            if fence is None:
                return None
            if group:
                # Namespace seals have no member markers. Reacquire the fence and
                # publish its new floor even if the first attempt already released it.
                return fence.seal_namespace(op, scope or group)
            # Even when all markers are already inventoried, they prove the
            # memory seal committed. Avoid re-expanding a completed closure.
            if markers or not node_uuids:
                return None
            return fence.seal_memory(
                op, sorted(node_uuids), caller_namespace=derived["caller_namespace"]
            )

        def delete_graph(op: str, closure: list[str]) -> int:
            if group:
                return self._delete_namespace_graph(group, namespace=scope)
            targets = sorted(node_uuids.union(closure))
            return self._delete_memory_targets(op, targets, derived) if targets else 0

        with owned_mutation(self.journal, op_id, operation_kind=ERASURE_KIND, owner_token=owner_token):
            if isinstance(fence, ErasureFenceRepository) and not namespaces:
                self._checkpoint_graph_receipt(fence, op_id)
            result = self._erase_and_verify(
                op_id=op_id,
                owner_token=owner_token,
                purge=purge,
                delete_graph=delete_graph,
                derived=derived,
                seal=seal,
                release_fence=True,
            )
        try:
            self.release_orphaned_erasing_ops()
        except GraphOperationNotImplemented:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("orphaned erasing-op release failed", exc_info=True)
        if result.get("reason") == RESIDUAL_CONTENT:
            return DRIFTED, {
                "observed_error": (
                    f"{RESIDUAL_CONTENT}: {sorted(result.get('residual') or {})}"
                )
            }
        if result.get("completed_by_other_owner"):
            return STALE, {"observed_error": "completed by another owner during this claim", "stale": True}
        return REPLAYED, {"purged": result.get("purged", {})}

    # ------------------------------------------------------------------ helpers
    def _delete_namespace_graph(self, group_id: str, *, namespace: str | None) -> int:
        """Delete the graph partition and its raw TurnEvidence inside the durable saga.

        ``MemoryGraphAdapter.delete_namespace`` handles the group_id/scalar/event graph but
        TurnEvidence is keyed by its logical namespace. For every non-default silo the Graphiti
        group id is the namespace itself, so a direct coordinator call that omits the redundant
        ``namespace=`` argument must still purge that same TurnEvidence partition. Running both
        deletes here means a crash after either one leaves this erasure PREPARED and replayable
        instead of leaving raw prompts outside the journal.
        """
        deleted = int(self.graph_adapter.delete_namespace(group_id, namespace=namespace) or 0)
        logical_namespace = str(namespace or group_id).strip()
        purge_turn_evidence = getattr(self.graph_adapter, "purge_turn_evidence", None)
        if logical_namespace and callable(purge_turn_evidence):
            deleted += int(purge_turn_evidence(logical_namespace) or 0)
        return deleted

    def _delete_memory_targets(self, op_id: str, targets: list[str], derived: dict[str, Any]) -> int:
        """Delete each target with the whole erasure's uuids in scope, then scrub merge audits."""
        detailed = getattr(self.graph_adapter, "delete_memory_detailed", None)
        receipt = {"receipt_op": op_id} if isinstance(self._erasure_fence(), ErasureFenceRepository) else {}
        deleted = 0
        # Persist each cascade result before another graph call can fail or the fence releases.
        # Replay uses the op inventory. Flagged items remain live and must not be denylisted.
        known = set(targets)
        flagged: set[str] = set()

        def checkpoint() -> None:
            extra = derived["extra_uuids"] - known
            live = (set(derived["entities_flagged"]) | set(derived["edges_flagged"])) - known - extra - flagged
            if extra or live:
                self.subjects.record_subjects(
                    op_id,
                    [("DERIVED_UUID", u) for u in sorted(extra)]
                    + [("FLAGGED_UUID", u) for u in sorted(live)],
                )
                known.update(extra)
                flagged.update(live)

        for target in targets:
            result = (
                detailed(
                    target,
                    erased_uuids=list(targets),
                    deletable_entity_uuids=sorted(derived.get("deletable") or ()),
                    **receipt,
                    **({"scope_namespace": derived["caller_namespace"]}
                       if derived.get("caller_namespace") else {}),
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
        scrub = getattr(self.graph_adapter, "scrub_merge_audit_for_episodes", None)
        if callable(scrub):
            scrubbed = scrub(
                list(targets),
                sorted(derived["entities_deleted"]),
                **receipt,
                **({"namespace": derived["caller_namespace"]}
                   if derived.get("caller_namespace") else {}),
            )
            if isinstance(scrubbed, dict):
                derived["merge_audits_tombstoned"] += int(
                    scrubbed.get("merge_audits_tombstoned") or 0
                )
                derived["merge_audits_unscrubbed"] += int(
                    scrubbed.get("merge_audits_unscrubbed") or 0
                )
                derived["extra_uuids"].update(
                    str(u) for u in scrubbed.get("merge_absorbed_uuids") or [] if u
                )
                checkpoint()
        return deleted

    def _connect(self) -> sqlite3.Connection:
        """One connection over the shared sidecar file, so intent and inventory are atomic."""
        # The shared seam sets secure_delete=ON, temp_store=MEMORY, WAL and the busy timeout.
        return connect_telemetry_db(self.journal.db_path)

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
        except Exception:  # noqa: BLE001
            logger.warning(
                "erasure: could not capture namespace membership for %s; abstaining before "
                "any graph deletion",
                group_id,
                exc_info=True,
            )
            return None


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
        "extra_uuids": set(),
        "deletable": set(),
    }


def _request_fence_uuids(row: Mapping[str, Any]) -> list[str]:
    """Derived entities this erasure fenced at PREPARE (request_json.fence_uuids)."""
    try:
        request = json.loads(str(row.get("request_json") or "{}"))
    except (TypeError, ValueError):
        return []
    if not isinstance(request, dict):
        return []
    return [str(u) for u in request.get("fence_uuids") or [] if u]


def _replay_namespace_scope(
    row: Mapping[str, Any], namespaces: set[str]
) -> tuple[str | None, str | None]:
    """Return ``(group, scope)`` of a namespace erasure request, or ``(None, None)`` for a memory erasure.

    Group and logical namespace can differ. Only the former is a graph partition.
    Captured members are inventory for the sidecar purge.
    """
    if not namespaces:
        return None, None
    request = json.loads(str(row.get("request_json") or "{}"))
    group = request.get("namespace")
    scope = request.get("scoped_namespace")
    if not group and len(namespaces) == 1:
        group = next(iter(namespaces))
    if not group or {group, scope or group} != namespaces:
        raise ValueError("namespace request does not match erasure inventory")
    return group, scope


def _request_caller_namespace(row: Mapping[str, Any]) -> str | None:
    """The namespace a memory erasure was scoped to (request_json.caller_namespace), if any."""
    try:
        request = json.loads(str(row.get("request_json") or "{}"))
    except (TypeError, ValueError):
        return None
    if not isinstance(request, dict):
        return None
    scope = request.get("caller_namespace")
    return normalize_namespace(scope) if scope is not None else None


def _fold_derived(derived: dict[str, Any], result: Mapping[str, Any]) -> None:
    for key in ("entities_deleted", "entities_flagged", "edges_deleted", "edges_flagged"):
        for item in result.get(f"derived_{key}_uuids") or []:
            if item and item not in derived[key]:
                derived[key].append(str(item))
    derived["unknown_provenance"] += int(result.get("derived_unknown_provenance") or 0)
    derived["conflicts_deleted"] += int(result.get("derived_conflicts_deleted") or 0)
    # Deleted derived items must be in the purge set, whether or not the preview saw them.
    derived["extra_uuids"].update(
        str(u)
        for key in ("derived_entities_deleted_uuids", "derived_edges_deleted_uuids")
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
    "NOTHING_TO_ERASE",
    "PREPARE_FAILED",
    "RESIDUAL_CONTENT",
]
