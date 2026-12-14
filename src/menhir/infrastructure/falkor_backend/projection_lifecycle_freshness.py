"""Freshness assessment and quarantine counts.

Part of FalkorProjectionLifecycleRepository; composed by menhir.infrastructure.falkor_backend.projection_lifecycle.
"""

from __future__ import annotations

from menhir.domain.projection import ProjectionDefinition, ProjectionTarget
from menhir.domain.projection_lifecycle import (
    ProjectionLifecycleCorruptionError,
    ProjectionWorkToken,
)
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.falkor_backend.projection_lifecycle_core import (
    _DEFINITION_GUARD,
    _DIRTY_TARGETS_BODY,
    _DIRTY_TARGETS_COUNT,
)
from menhir.infrastructure.falkor_backend.projection_lifecycle_tx import (
    _DeferredWorkToken,
)
from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
from menhir.infrastructure.graph_tx_types import GraphExecutor
from menhir.infrastructure.projection_lifecycle_repository_encoding import (
    _require_nonblank,
    _target_json,
    _unique_targets,
    _work_key,
)


class ProjectionFreshnessMixin:
    """Freshness assessment and quarantine counts."""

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
