"""Scalar-state/history fold and rebuild.

Part of ScalarStateService; composed by menhir.services.scalar_state_service.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from menhir.domain.assertion_operations import is_counting_occurrence, is_listed_in_history
from menhir.domain.namespace import normalize_namespace
from menhir.domain.scalar_history import HistoryResult, ScalarHistoryProjection, build_history
from menhir.domain.scalar_state_fold import FoldResult, FoldedScalarState
from menhir.infrastructure import consolidation_audit as _audit
from menhir.infrastructure.publish_fence import CopyFenced, GateFence
from menhir.infrastructure.saga_revocation import SagaOwnershipRevoked
from menhir.services.scalar_state_service_core import (
    logger, _slot_of_view, _blank_spellings, _retirement_reason, _blocked_slots, _count_match_audit, _evaluation_time, _projection_complete,
)

def _state_assertion_ids(state: FoldedScalarState, result: FoldResult) -> list[str]:
    """Sorted assertion ids behind one folded state: every claim in its slot, plus the contributors,
    prior anchors and absorbed occurrences (dedup can drop an absorbed one from the slot)."""
    ids: set[str] = set(state.contributor_ids)
    ids.update(dict(result.state_claims).get(state.slot_key, ()))
    for attr in ("superseded_anchor_ids", "absorbed_occurrence_ids"):
        ids.update(getattr(state, attr, ()) or ())
    ids.discard("")
    return sorted(ids)


def _retirement_assertion_ids(
    vslot: tuple[str, str, str, str], result: FoldResult,
) -> list[str] | None:
    """Assertion ids of the expiry or abstention matching `vslot` (the same slot comparison as
    `_retirement_reason`); None when the slot matches neither."""
    for _e in result.expiries:
        if tuple(_e.slot_key[1:]) == vslot:
            return list(_e.assertion_ids)
    for _a in result.abstentions:
        if tuple(_a.slot_key[1:]) == vslot:
            return list(_a.assertion_ids)
    return None


def _audit_rebuild_stale_skipped(
    namespace: str, subject_uuid: str, state: FoldedScalarState, result: FoldResult,
    res: dict[str, object],
) -> None:
    """Record a write the sink rejected as stale (ids only: the folded state's assertion ids plus the
    surviving View's uuid)."""
    _stale_details: dict[str, object] = {"assertion_ids": _state_assertion_ids(state, result)}
    if res.get("uuid"):
        _stale_details["view_uuid"] = res.get("uuid")
    _audit.audit(
        "view_write", "stale_skipped", namespace=namespace,
        subject_uuid=subject_uuid, details=_stale_details,
    )


def _audit_rebuild_retire(
    namespace: str, subject_uuid: str, *, vslot: tuple[str, str, str, str],
    result: FoldResult, still_desired: bool, view: dict[str, object],
) -> None:
    """Record why a current ScalarStateView was retired: ``respelled`` when the slot is still desired
    under another slug, else the load-bearing retirement reason (`expiry` / `abstain` / `vanished`)."""
    _reason = "respelled" if still_desired else _retirement_reason(vslot, result)
    _retire_details: dict[str, object] = {}
    _matched_ids = _retirement_assertion_ids(vslot, result)
    if _matched_ids is not None:
        _retire_details["assertion_ids"] = _matched_ids
    if view.get("uuid") is not None:
        _retire_details["view_uuid"] = view.get("uuid")
    _audit.audit(
        "reconcile_retire", _reason, namespace=namespace,
        subject_uuid=subject_uuid, details=_retire_details,
    )


def _audit_rebuild_fold_outcomes(
    namespace: str, subject_uuid: str, result: FoldResult, *,
    written: int, retired: int, stale_skipped: int,
) -> None:
    """Record the fold's abstentions and expiries, then the rebuild summary (ids and counts only)."""
    for _ab in result.abstentions:
        _audit.audit(
            "fold", "abstain", namespace=namespace, subject_uuid=subject_uuid,
            details={"reason": _ab.reason, "assertion_ids": list(_ab.assertion_ids)},
        )
    for _ex in result.expiries:
        _audit.audit(
            "fold", "expiry", namespace=namespace, subject_uuid=subject_uuid,
            details={"assertion_ids": list(_ex.assertion_ids)},
        )
    _audit.audit(
        "rebuild", "done", namespace=namespace, subject_uuid=subject_uuid,
        details={
            "written": written, "retired": retired,
            "abstained": len(result.abstentions), "expired": len(result.expiries),
            "stale_skipped": stale_skipped,
        },
    )


def _audit_history_reconcile_retire(
    namespace: str, subject_uuid: str, *, vslot: tuple[str, str, str, str],
    result: HistoryResult, still_desired: bool, view: dict[str, object],
) -> None:
    """Record why a current scalar_history View was retired: ``respelled`` when the slot is still
    desired under another slug, else ``vanished``, with the matching abstention's assertion ids."""
    _retire_details: dict[str, object] = {}
    _ab = next((a for a in result.abstentions if tuple(a.slot_key[1:]) == vslot), None)
    if _ab is not None:
        _retire_details["assertion_ids"] = list(_ab.assertion_ids)
    if view.get("uuid") is not None:
        _retire_details["view_uuid"] = view.get("uuid")
    _audit.audit(
        "history_reconcile_retire", "respelled" if still_desired else "vanished",
        namespace=namespace, subject_uuid=subject_uuid, details=_retire_details,
    )


def _audit_history_fold_outcomes(
    namespace: str, subject_uuid: str, result: HistoryResult, *,
    written: int, retired: int, complete: bool, failed_audit: list[dict[str, object]],
) -> None:
    """Record the history fold's abstentions and the rebuild summary (ids and counts only)."""
    for _ab in result.abstentions:
        _audit.audit(
            "history_fold", "abstain", namespace=namespace, subject_uuid=subject_uuid,
            details={
                "reason": _ab.reason, "assertion_ids": list(_ab.assertion_ids),
                "malformed_assertion_ids": list(_ab.malformed_assertion_ids),
            },
        )
    _audit.audit(
        "history_rebuild", "done" if complete else "incomplete",
        namespace=namespace, subject_uuid=subject_uuid,
        details={
            "written": written, "retired": retired,
            "abstained": len(result.abstentions), "failed_slots": failed_audit,
        },
    )


def _record_history_projection_failure(
    failed_slots: list[dict[str, object]], failed_audit: list[dict[str, object]],
    proj: ScalarHistoryProjection, exc: Exception,
) -> None:
    """Record one failed scalar_history projection: the slot receipt and the audit entry, which
    carries only assertion ids and the error class (the message can hold memory text)."""
    failed_slots.append({
        "slot_key": list(proj.slot_key),
        "error": f"{type(exc).__name__}: {exc}",
    })
    failed_audit.append({
        "assertion_ids": sorted(e.assertion_id for e in proj.all_entries),
        "error_type": type(exc).__name__,
    })


class ScalarRebuildMixin:
    """Scalar-state/history fold and rebuild."""

    def _rebuild_gate(self, namespace: str, gate: GateFence | None) -> GateFence:
        """The erase fence a rebuild copies under (ADR 0028), read before any row. Raises
        `CopyFenced` while an erase is listed, so nothing is written or retired."""
        if gate is None:
            gate = self._views.read_gate_fence(namespace)
        if gate.erasing_ops:
            raise CopyFenced("erasing_ops")
        return gate

    def rebuild_scalar_state(
        self, subject_uuid: str, *, namespace: str | None = None, source: str = "scalar-state",
        as_of: datetime | None = None, gate: GateFence | None = None,
    ) -> dict[str, Any]:
        """Rebuild every ScalarStateView for an entity from its durable assertions AND reconcile:
        retire any current View whose slot is absent from the freshly-folded desired set (a slot
        that vanished, moved via a semantic correction, or now abstains). `namespace` scopes BOTH the
        fold read and the View write/retire to one silo (C.4.4), so a scoped rebuild never folds or
        retires another tenant's state; None and blank mean the default silo. `as_of` (Phase B) is the evaluation time, threaded
        through the single fold so live and rebuild are identical for the same (rows, as_of). `None` =
        now(UTC), exactly as the live fold (future-dated assertions are not folded). Returns
        {written, retired, abstained, expired, results}. Idempotent.

        `gate` is the coordinator's fence read; a direct call reads its own. Raises `CopyFenced`
        when an erase forbids the rebuild."""
        namespace = normalize_namespace(namespace)
        gate = self._rebuild_gate(namespace, gate)
        result = self.fold_entity(subject_uuid, namespace=namespace, as_of=_evaluation_time(as_of))

        desired_slots: set[tuple[str, str, str, str]] = set()
        written: list[dict[str, Any]] = []
        stale_skipped: list[dict[str, Any]] = []
        for state in result.states:
            slot = (state.attribute, state.scope, state.value_kind, state.unit)
            audit = {
                "scalar_contributors": list(state.contributor_ids),
                "scalar_effective_tier": state.effective_tier,
                "scalar_anchor_value": str(state.anchor_value),
                "scalar_delta_total": state.delta_total,
            }
            # Counted states carry the key. Stated states pass None: the create path drops None (new
            # stated Views stay byte-identical) and the unchanged-value refresh (`SET n += $refresh`)
            # removes a stale 'counted' mark left by an earlier counted version of the same value.
            audit["scalar_basis"] = state.basis if state.basis != "stated" else None
            if state.basis == "counted" and self._counting_enabled:
                # Unit 4R fields; None outside match mode, so a match on->off rebuild clears them
                # through the refresh path instead of leaving a stale uncertain count.
                audit.update(_count_match_audit(state))
            res = self._views.record_scalar_state(
                subject=state.subject_display, subject_uuid=state.subject_uuid,
                attribute=state.attribute, scope=state.scope, value_kind=state.value_kind,
                unit=state.unit, value=state.value, display=None, namespace=namespace,
                valid_at=state.valid_at, source=source, audit=audit,
                episode_uuids=list(state.episode_uuids), read_epoch=gate.epoch,
            )
            if res.get("stale_skipped"):
                # Authoritative rebuild must never be LWW-rejected; if it somehow is, the slot is NOT
                # correctly materialized, so it must NOT count as written and must NOT protect the
                # (stale) View from retirement — surface it instead of concealing the failure.
                stale_skipped.append({"slot_key": list(slot), "view_key": res.get("view_key")})
                _audit_rebuild_stale_skipped(namespace, subject_uuid, state, result, res)
                continue
            desired_slots.add(slot)
            written.append({
                "view_key": res.get("view_key"), "value": state.value,
                "contributor_ids": list(state.contributor_ids),
                "effective_tier": state.effective_tier,
            })
            # Distinguish every non-stale-skipped outcome: superseded (new current over old),
            # created (first version), deduped (a concurrent worker won ss_view_key_current -> we
            # CONVERGED on its node, which may or may not carry our value), else unchanged (sig match).
            if res.get("superseded"):
                _write_state = "superseded"
            elif res.get("created"):
                _write_state = "created"
            elif res.get("deduped"):
                _write_state = "deduped"
            else:
                _write_state = "unchanged"
            _audit.audit(
                "view_write", _write_state,
                namespace=namespace, subject_uuid=subject_uuid,
                details={"assertion_ids": _state_assertion_ids(state, result),
                         "effective_tier": state.effective_tier,
                         "uuid": res.get("uuid")},
            )

            # Phase 3 (7.D/G11): draw the View's provenance edges from the fold's algebra (anchor +
            # live deltas + excluded prior anchors), atomically rewritten each rebuild so they never
            # lie or double up. Guarded on the View uuid + an anchor; a mid-rebuild crash self-heals on
            # the next rebuild's redraw. Best-effort: an edge-draw failure must not fail the rebuild
            # (the View + its stamped provenance list are already durable).
            # A counted View (basis="counted") has no anchor: its contributing occurrences are drawn
            # as CONTRIBUTED_TO and the absorbed ones (double-count guard) as SUPERSEDED_ANCHOR.
            # Stated Views pass empty occurrence lists, so their edges are unchanged.
            view_uuid = res.get("uuid")
            occurrence_ids = list(getattr(state, "contributed_occurrence_ids", ()) or ())
            if (view_uuid
                    and (state.anchor_id or occurrence_ids or state.basis == "counted")
                    and hasattr(self._views, "draw_scalar_state_provenance_edges")):
                try:
                    self._views.draw_scalar_state_provenance_edges(
                        view_uuid=str(view_uuid), anchor_id=state.anchor_id,
                        contributed_delta_ids=(list(state.contributed_delta_ids)
                                               + occurrence_ids),
                        superseded_anchor_ids=(
                            list(state.superseded_anchor_ids)
                            + list(getattr(state, "absorbed_occurrence_ids", ()) or ())),
                    )
                except SagaOwnershipRevoked:
                    raise
                except Exception as exc:  # noqa: BLE001 - provenance edges are advisory; never fail a rebuild
                    logger.warning(
                        "scalar_state provenance-edge draw failed for view %s (non-fatal): %s",
                        view_uuid, type(exc).__name__)

        # Reconcile: retire current scalar Views whose slot is no longer desired. This covers a
        # vanished slot, an abstaining slot (its fold produced no state), a semantic correction that
        # moved a claim to a different slot (owned -> sold), and an EXPIRED slot ("I used to X": the
        # fold yields an Expiry, not a state, so the slot is absent from desired_slots and its View is
        # retired with NO replacement — expired-with-current-unknown). Idempotent.
        # An older copy of a View just written, under the blank-namespace key, is retired too.
        retired: list[str] = []
        respelled = _blank_spellings(written)
        for view in self._views.list_scalar_state_views(subject_uuid=subject_uuid, namespace=namespace):
            vslot = _slot_of_view(view)
            if vslot not in desired_slots or str(view.get("view_key")) in respelled:
                if self._views.retire_scalar_state(view_key=str(view.get("view_key"))):
                    retired.append(str(view.get("view_key")))
                    # The load-bearing "why did the current View vanish" signal: the slot folded to no
                    # desired state (abstention / expiry / vanished / moved), so its View is retired with
                    # NO replacement. Record the reason class so a replay explains it without log spelunk.
                    _audit_rebuild_retire(
                        namespace, subject_uuid, vslot=vslot, result=result,
                        still_desired=vslot in desired_slots, view=view,
                    )

        _audit_rebuild_fold_outcomes(
            namespace, subject_uuid, result, written=len(written), retired=len(retired),
            stale_skipped=len(stale_skipped),
        )

        return {
            "subject_uuid": subject_uuid,
            "complete": not stale_skipped,
            "written": len(written),
            "retired": len(retired),
            "stale_skipped": stale_skipped,
            "abstained": [{"slot_key": list(a.slot_key), "reason": a.reason} for a in result.abstentions],
            "expired": [
                {"slot_key": list(e.slot_key), "expired_value": e.expired_value, "valid_at": e.valid_at}
                for e in result.expiries
            ],
            "results": written,
        }

    def rebuild_scalar_history(
        self, subject_uuid: str, *, namespace: str | None = None,
        source: str = "scalar-history", as_of: datetime | None = None,
        max_entries: int = 16, gate: GateFence | None = None,
    ) -> dict[str, Any]:
        """Rebuild every scalar_history View for an entity from its durable assertions AND reconcile:
        retire any current history View whose slot is absent from the freshly-projected desired set.

        Advisory: never writes scalar_state, never enters the authority lane.

        Completion is fail-closed: a write, normalization, edge-draw, or exact-count failure
        returns ``complete=False`` and leaves the durable projection work retryable.  Existing
        current Views are not reconciled away when a slot abstains for malformed source time.

        `gate` as for `rebuild_scalar_state`; `CopyFenced` is raised, never reported as a result.
        """
        if not hasattr(self._views, "record_scalar_history"):
            return {
                "subject_uuid": subject_uuid, "skipped": True,
                "complete": False, "reason": "sink_unsupported",
            }

        namespace = normalize_namespace(namespace)
        try:
            gate = self._rebuild_gate(namespace, gate)
            rows = self._assertions.materializable_assertions_for_entity(
                subject_uuid, namespace=namespace)
            if not self._counting_enabled:
                # Counting off: history must not list occurrences either (same rule as fold_entity).
                rows = [r for r in rows if is_listed_in_history(r.get("operation"))
                        and not is_counting_occurrence(r.get("operation"))]
            result = build_history(rows, as_of=_evaluation_time(as_of), max_entries=max_entries,
                                   **({"count_match": True} if self._count_match else {}))
        except (SagaOwnershipRevoked, CopyFenced):
            raise
        except Exception as exc:  # noqa: BLE001 - durable marker must remain retryable
            logger.warning(
                "scalar_history source/build failed for %s: %s", subject_uuid, type(exc).__name__)
            return {
                "subject_uuid": subject_uuid, "complete": False, "error": True,
                "reason": f"{type(exc).__name__}: {exc}", "written": 0, "retired": 0,
                "abstained": [], "results": [],
            }

        desired_slots: set[tuple[str, str, str, str]] = set()
        written: list[dict[str, Any]] = []
        failed_slots: list[dict[str, Any]] = []
        failed_audit: list[dict[str, Any]] = []

        for proj in result.projections:
            slot = (proj.attribute, proj.scope, proj.value_kind, proj.unit)

            audit = {
                "scalar_history_entry_count": proj.entry_count,
                "scalar_history_total_entry_count": proj.total_entry_count,
                "scalar_history_payload_entry_count": proj.payload_entry_count,
                "scalar_history_omitted_entry_count": proj.omitted_entry_count,
                # ViewRepository applies audit_props with ``SET n += $extra``; Neo4j node
                # properties cannot contain maps, so keep this duplicate audit snapshot scalar.
                "scalar_history_ops": json.dumps(proj.operation_counts, sort_keys=True),
            }

            try:
                res = self._views.record_scalar_history(
                    subject=proj.subject_display, subject_uuid=proj.subject_uuid,
                    attribute=proj.attribute, scope=proj.scope, value_kind=proj.value_kind,
                    unit=proj.unit, entries=proj.entries,
                    history_signature=proj.history_signature,
                    operation_counts=proj.operation_counts, entry_count=proj.entry_count,
                    payload_entry_count=proj.payload_entry_count,
                    omitted_entry_count=proj.omitted_entry_count,
                    first_valid_at=proj.first_valid_at, last_valid_at=proj.last_valid_at,
                    namespace=namespace, source=source, audit=audit,
                    recallable=self._scalar_history_enabled,
                    episode_uuids=list(proj.episode_uuids), read_epoch=gate.epoch,
                )

                # Draw HISTORY_ENTRY provenance edges from the FULL entry set (not the bounded
                # recall payload) so truncated entries retain their assertion provenance.
                view_uuid = res.get("uuid")
                if not view_uuid or not hasattr(self._views, "draw_scalar_history_entries"):
                    raise RuntimeError("scalar_history contributor edge sink is unavailable")
                draw_result = self._views.draw_scalar_history_entries(
                    view_uuid=str(view_uuid), entries=proj.all_entries,
                )
                drawn = int(draw_result.get("history_entries", 0)) if draw_result else 0
                if drawn != proj.total_entry_count:
                    raise RuntimeError(
                        f"scalar_history contributor count mismatch: expected "
                        f"{proj.total_entry_count}, drew {drawn}"
                    )
            except (SagaOwnershipRevoked, CopyFenced):
                raise
            except Exception as exc:  # noqa: BLE001 - preserve retryability and receipt markers
                # No slot in the log: its scope can be user text.
                logger.warning(
                    "scalar_history projection incomplete for %s: %s",
                    subject_uuid, type(exc).__name__)
                _record_history_projection_failure(failed_slots, failed_audit, proj, exc)
                continue

            desired_slots.add(slot)
            written.append({
                "view_key": res.get("view_key"),
                "entry_count": proj.entry_count,
                "payload_entry_count": proj.payload_entry_count,
                "omitted_entry_count": proj.omitted_entry_count,
                "total_entry_count": proj.total_entry_count,
                "signature": proj.history_signature,
            })

            _audit.audit(
                "history_write", "created" if res.get("created") else "unchanged",
                namespace=namespace, subject_uuid=subject_uuid,
                details={"assertion_ids": sorted(e.assertion_id for e in proj.all_entries),
                         "entry_count": proj.entry_count,
                         "payload_entry_count": proj.payload_entry_count,
                         "omitted_entry_count": proj.omitted_entry_count,
                         "uuid": res.get("uuid")},
            )

        # A malformed slot is an incomplete source projection, not evidence that an existing
        # known-good View vanished.  Keep it current/stale for observability until the next retry;
        # never delete it while claiming this rebuild complete.
        blocked_slots = _blocked_slots(result)

        # Reconcile only after every desired contributor set was durably written.  A partial
        # failure must not retire unrelated current history while the repair marker is pending.
        retired: list[str] = []
        respelled = _blank_spellings(written)
        if not failed_slots and not blocked_slots and hasattr(self._views, "list_scalar_history_views"):
            for view in self._views.list_scalar_history_views(
                    subject_uuid=subject_uuid, namespace=namespace):
                vslot = _slot_of_view(view)
                if vslot not in desired_slots or str(view.get("view_key")) in respelled:
                    if hasattr(self._views, "retire_scalar_history") and \
                       self._views.retire_scalar_history(view_key=str(view.get("view_key"))):
                        retired.append(str(view.get("view_key")))
                        _audit_history_reconcile_retire(
                            namespace, subject_uuid, vslot=vslot, result=result,
                            still_desired=vslot in desired_slots, view=view,
                        )

        complete = not failed_slots and not blocked_slots

        _audit_history_fold_outcomes(
            namespace, subject_uuid, result, written=len(written), retired=len(retired),
            complete=complete, failed_audit=failed_audit,
        )

        return {
            "subject_uuid": subject_uuid,
            "complete": complete,
            "error": not complete,
            "written": len(written),
            "retired": len(retired),
            "failed_slots": failed_slots,
            "abstained": [{"slot_key": list(a.slot_key), "reason": a.reason}
                          | ({"malformed_assertion_ids": list(a.malformed_assertion_ids)}
                             if a.malformed_assertion_ids else {})
                          for a in result.abstentions],
            "results": written,
        }

    def rebuild_scalar_projections(
        self, subject_uuid: str, *, namespace: str | None = None,
        source: str = "scalar-state", as_of: datetime | None = None,
        history_enabled: bool = False,
    ) -> dict[str, Any]:
        """Coordinator: rebuild both scalar_state and scalar_history (when enabled) for an entity.

        This is the preferred entry point for callers that need all enabled projections rebuilt.
        The individual `rebuild_scalar_state` and `rebuild_scalar_history` methods remain as
        compatibility entrypoints.

        `history_enabled` gates whether scalar_history is built. Callers should thread the
        feature flag value from settings.
        """
        # One evaluation time and one fence read for both projections.
        as_of = _evaluation_time(as_of)
        namespace = normalize_namespace(namespace)
        gate = self._rebuild_gate(namespace, None)
        state_result = self.rebuild_scalar_state(
            subject_uuid, namespace=namespace, source=source, as_of=as_of, gate=gate)

        history_result: dict[str, Any] | None = None
        if history_enabled:
            try:
                history_result = self.rebuild_scalar_history(
                    subject_uuid, namespace=namespace, source="scalar-history", as_of=as_of,
                    gate=gate)
            except (SagaOwnershipRevoked, CopyFenced):
                raise
            except Exception as exc:  # noqa: BLE001 - history is advisory; never fail a state rebuild
                logger.warning(
                    "scalar_history rebuild failed for %s (non-fatal; state projection succeeded): %s",
                    subject_uuid, type(exc).__name__)
                history_result = {
                    "subject_uuid": subject_uuid, "error": True, "complete": False,
                    "reason": "unexpected history rebuild exception",
                }

        return {
            "subject_uuid": subject_uuid,
            "complete": _projection_complete({"history": history_result, **state_result}),
            "state": state_result,
            "history": history_result,
        }
