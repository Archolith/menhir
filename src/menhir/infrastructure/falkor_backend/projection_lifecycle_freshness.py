"""Freshness assessment and quarantine counts.

Part of FalkorProjectionLifecycleRepository; composed by menhir.infrastructure.falkor_backend.projection_lifecycle.
"""

from __future__ import annotations

from menhir.domain.projection import ProjectionDefinition, ProjectionTarget
from menhir.domain.projection_lifecycle import (
    ProjectionFreshnessAssessment, ProjectionLifecycleCorruptionError, ProjectionWorkToken,
)
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
from menhir.infrastructure.graph_tx_types import GraphExecutor
from menhir.infrastructure.projection_lifecycle_repository_encoding import (
    _require_nonblank, _target_from_json, _target_json, _unique_targets, _work_key,
)
from menhir.infrastructure.falkor_backend.projection_lifecycle_core import (
    _DIRTY_TARGETS_BODY, _DIRTY_TARGETS_COUNT, _DEFINITION_GUARD,
)
from menhir.infrastructure.falkor_backend.projection_lifecycle_tx import _DeferredWorkToken

class ProjectionFreshnessMixin:
    """Freshness assessment and quarantine counts."""

    def assess_freshness(
        self,
        *,
        definition_id: str,
        target: ProjectionTarget,
        current_projection_hash: str | None,
    ) -> ProjectionFreshnessAssessment:
        definition_id = _require_nonblank("definition_id", definition_id)
        work_key = _work_key(definition_id, target)
        rows = self._repo.execute(
            """
            OPTIONAL MATCH (d:ProjectionDefinitionState {definition_id: $definition_id})
            OPTIONAL MATCH (w:ProjectionWorkState {work_key: $work_key})
            OPTIONAL MATCH (r:ProjectionDerivationReceipt {receipt_key: w.certified_receipt_key})
            RETURN d.current_version AS current_definition_version,
                   w.definition_id AS work_definition_id,
                   w.definition_version AS work_definition_version,
                   w.target_json AS target_json,
                   w.generation AS work_generation,
                   coalesce(w.applied_generation, 0) AS applied_generation,
                   w.target_present AS target_present,
                   w.certified_definition_version AS certified_definition_version,
                   w.certified_generation AS certified_generation,
                   w.certified_projection_hash AS certified_projection_hash,
                   w.certified_derivation_id AS certified_derivation_id,
                   w.certified_receipt_key AS certified_receipt_key,
                   r.receipt_key AS receipt_key,
                   r.projection_hash AS receipt_projection_hash,
                   r.derivation_id AS receipt_derivation_id
            """,
            {"definition_id": definition_id, "work_key": work_key},
        )
        row = rows[0] if rows else {}
        current_version_raw = row.get("current_definition_version")
        if current_version_raw is None or row.get("work_definition_id") is None:
            return ProjectionFreshnessAssessment(
                state="unavailable",
                reason="definition_not_published" if current_version_raw is None else "target_not_registered",
                definition_id=definition_id,
                target=target,
                current_definition_version=(
                    int(current_version_raw) if current_version_raw is not None else None
                ),
                target_present=None,
                work_generation=None,
                applied_generation=None,
                certified_definition_version=None,
                certified_generation=None,
                certified_projection_hash=None,
                current_projection_hash=current_projection_hash,
                derivation_id=None,
            )
        _ = _target_from_json(row.get("target_json"))
        current_version = int(current_version_raw)
        work_gen = int(row.get("work_generation", 0) or 0)
        applied_gen = int(row.get("applied_generation", 0) or 0)
        cert_ver = row.get("certified_definition_version")
        cert_gen = row.get("certified_generation")
        cert_hash = row.get("certified_projection_hash")
        deriv_id = row.get("certified_derivation_id")
        is_fresh = (
            current_projection_hash is not None
            and applied_gen == work_gen
            and cert_ver == current_version
            and cert_gen == work_gen
            and cert_hash == current_projection_hash
            and bool(deriv_id)
            and row.get("receipt_key") == row.get("certified_receipt_key")
            and row.get("receipt_projection_hash") == current_projection_hash
        )
        return ProjectionFreshnessAssessment(
            state="fresh" if is_fresh else "stale",
            reason="certified_current" if is_fresh else "stale_or_uncertified",
            definition_id=definition_id,
            target=target,
            current_definition_version=current_version,
            target_present=row.get("target_present"),
            work_generation=work_gen,
            applied_generation=applied_gen,
            certified_definition_version=int(cert_ver) if cert_ver is not None else None,
            certified_generation=int(cert_gen) if cert_gen is not None else None,
            certified_projection_hash=str(cert_hash) if cert_hash is not None else None,
            current_projection_hash=current_projection_hash,
            derivation_id=str(deriv_id) if deriv_id is not None else None,
        )

    def dirty_target_in_transaction(
        self,
        tx: GraphExecutor,
        definition: ProjectionDefinition,
        target: ProjectionTarget,
        *,
        reason: str,
    ) -> ProjectionWorkToken:
        """Queue a target in the same atomic command as the host's input change.

        ``tx`` must be the capture ``FalkorLiteRepository.execute_write`` hands its callback.
        The queue write and the host's edits are composed into one native command, so an
        erased or edited source row can never be committed without its queued fold, or the
        reverse. Like the Neo4j path, call this before changing input rows so producers and
        materializers take the definition lock in the same order.

        The generation is only assigned server-side, so the returned token is deferred: it
        raises if read. Hosts that need the token must queue through ``dirty_targets``.
        """
        from menhir.infrastructure.falkor_atomic import FalkorWritePlan

        if not isinstance(tx, FalkorWritePlan):
            # Named missing-operation error (#1254) so capability-gap handling upstream
            # can distinguish it from transient failures.
            raise GraphOperationNotImplemented(
                "falkor", "projection_lifecycle.dirty_target_in_transaction"
            )
        if not isinstance(definition, ProjectionDefinition):
            raise TypeError("definition must be a ProjectionDefinition")
        reason = _require_nonblank("reason", reason)
        (unique,) = _unique_targets((target,))
        definition_id = definition.definition_id
        tx.hold(self._lock_key(definition_id))
        tx.add_step(
            _DEFINITION_GUARD,
            {"definition_id": definition_id, "definition_version": definition.version},
            required=1,
        )
        tx.add_step(
            _DIRTY_TARGETS_BODY,
            {
                "definition_id": definition_id,
                "definition_version": definition.version,
                "targets": [
                    {"work_key": _work_key(definition_id, unique), "target_json": _target_json(unique)}
                ],
                "target_present": True,
                "reason": reason,
                "now": falkor_now(),
            },
            count_expression=_DIRTY_TARGETS_COUNT,
            required=1,
        )
        return _DeferredWorkToken()

    def quarantined_pending_count(self, *, definition_id: str | None = None) -> int:
        if definition_id is not None:
            definition_id = _require_nonblank("definition_id", definition_id)
        rows = self._repo.execute(
            """
            MATCH (w:ProjectionWorkState)
            WHERE w.generation > coalesce(w.applied_generation, 0)
              AND w.quarantine_generation = w.generation
              AND ($definition_id IS NULL OR w.definition_id = $definition_id)
            RETURN count(w) AS quarantined
            """,
            {"definition_id": definition_id},
        )
        if len(rows) != 1:
            raise ProjectionLifecycleCorruptionError(
                "quarantine count did not return exactly one row"
            )
        return int(rows[0]["quarantined"])
