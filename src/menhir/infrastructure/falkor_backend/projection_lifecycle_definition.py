"""Definition publishing and dirty-target computation.

Part of FalkorProjectionLifecycleRepository; composed by menhir.infrastructure.falkor_backend.projection_lifecycle.
"""

from __future__ import annotations

from collections.abc import Sequence
from menhir.domain.projection import ProjectionDefinition, ProjectionTarget
from menhir.domain.projection_lifecycle import (
    ProjectionDefinitionNotPublishedError, ProjectionDefinitionPublication, ProjectionLifecycleCorruptionError, ProjectionWorkToken, StaleProjectionDefinitionError, StaleProjectionWorkError,
)
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.graph_tx_types import GraphExecutor
from menhir.infrastructure.projection_lifecycle_repository_encoding import (
    _require_nonblank, _target_json, _unique_targets, _work_key, _work_token_from_row,
)
from menhir.infrastructure.falkor_backend.projection_lifecycle_core import (
    _DIRTY_TARGETS_BODY, _DIRTY_TARGETS_RETURN,
)

class ProjectionDefinitionMixin:
    """Definition publishing and dirty-target computation."""

    def _require_current_definition(
        self, *, definition_id: str, definition_version: int, coordinate: bool = True,
        reader: GraphExecutor | None = None,
    ) -> None:
        query = "MATCH (d:ProjectionDefinitionState {definition_id: $definition_id}) "
        if coordinate:
            query += "SET d.coordination_epoch = coalesce(d.coordination_epoch, 0) + 1 "
        rows = (reader if reader is not None else self._repo).execute(
            query + "RETURN d.current_version AS current_version",
            {"definition_id": definition_id},
        )
        if not rows:
            raise ProjectionDefinitionNotPublishedError(
                f"projection definition {definition_id!r} is not published"
            )
        if len(rows) != 1:
            raise ProjectionLifecycleCorruptionError("projection definition identity is not unique")
        current_version = int(rows[0].get("current_version", 0) or 0)
        if current_version != definition_version:
            raise StaleProjectionDefinitionError(
                f"projection definition {definition_id!r} current version is "
                f"{current_version}, not {definition_version}"
            )

    def _dirty_targets_locked(
        self,
        tx_or_repo: GraphExecutor,
        *,
        definition_id: str,
        definition_version: int,
        targets: Sequence[ProjectionTarget],
        target_present: bool,
        reason: str,
    ) -> tuple[ProjectionWorkToken, ...]:
        payloads = [
            {"work_key": _work_key(definition_id, target), "target_json": _target_json(target)}
            for target in targets
        ]
        if not payloads:
            return ()
        rows = tx_or_repo.execute(
            _DIRTY_TARGETS_BODY + _DIRTY_TARGETS_RETURN,
            {
                "definition_id": definition_id,
                "definition_version": definition_version,
                "targets": payloads,
                "target_present": target_present,
                "reason": reason,
                "now": falkor_now(),
            },
        )
        if len(rows) != len(payloads):
            raise ProjectionLifecycleCorruptionError(
                "dirty target write did not return every requested work row"
            )
        if any(row.get("retained_for_review") for row in rows):
            raise StaleProjectionWorkError(
                "an older pending projection generation requires version review"
            )
        tokens = tuple(_work_token_from_row(dict(row)) for row in rows)
        return tuple(sorted(tokens, key=lambda token: token.target.sort_key))

    def publish_definition(
        self, definition: ProjectionDefinition, *, semantic_hash: str
    ) -> ProjectionDefinitionPublication:
        if not isinstance(definition, ProjectionDefinition):
            raise TypeError("definition must be a ProjectionDefinition")
        semantic_hash = _require_nonblank("semantic_hash", semantic_hash)
        now = falkor_now()
        with self._repo.fence_locks.hold(self._lock_key(definition.definition_id)):
            rows = self._repo.execute(
                """
                MERGE (d:ProjectionDefinitionState {definition_id: $definition_id})
                  ON CREATE SET d.current_version = 0,
                                d.semantic_hash = '',
                                d.created_at = $now,
                                d.coordination_epoch = 0
                SET d.coordination_epoch = coalesce(d.coordination_epoch, 0) + 1
                RETURN d.current_version AS current_version,
                       d.semantic_hash AS current_semantic_hash
                """,
                {"definition_id": definition.definition_id, "now": now},
            )
            current_version = int(rows[0].get("current_version", 0) or 0)
            current_hash = str(rows[0].get("current_semantic_hash") or "")
            if current_version > definition.version:
                raise StaleProjectionDefinitionError(
                    f"projection definition {definition.definition_id!r} is already at "
                    f"version {current_version}, not {definition.version}"
                )
            if current_version == definition.version:
                if current_hash != semantic_hash:
                    raise ProjectionLifecycleCorruptionError(
                        "projection semantic hash changed without a definition version bump"
                    )
                return ProjectionDefinitionPublication(
                    definition_id=definition.definition_id,
                    version=definition.version,
                    semantic_hash=semantic_hash,
                    changed=False,
                    invalidated_targets=0,
                )
            updated = self._repo.execute(
                """
                MATCH (d:ProjectionDefinitionState {definition_id: $definition_id})
                SET d.current_version = $definition_version,
                    d.semantic_hash = $semantic_hash,
                    d.published_at = $now
                WITH d
                OPTIONAL MATCH (w:ProjectionWorkState {definition_id: $definition_id})
                WHERE w.definition_version = $previous_version
                WITH d, collect(w) AS works
                FOREACH (w IN [item IN works WHERE item.generation > coalesce(item.applied_generation, 0)] |
                    SET w.review_definition_version = w.definition_version,
                        w.review_generation = w.generation
                )
                WITH [item IN works WHERE item.generation = coalesce(item.applied_generation, 0)] AS settled
                FOREACH (w IN settled |
                    SET w.definition_version = $definition_version,
                        w.generation = coalesce(w.generation, 0) + 1,
                        w.reason = 'definition_published',
                        w.dirty_at = $now,
                        w.certified_definition_version = null,
                        w.certified_generation = null,
                        w.certified_projection_hash = null,
                        w.certified_derivation_id = null,
                        w.certified_receipt_key = null,
                        w.certified_at = null
                )
                RETURN size(settled) AS invalidated_targets
                """,
                {
                    "definition_id": definition.definition_id,
                    "previous_version": current_version,
                    "definition_version": definition.version,
                    "semantic_hash": semantic_hash,
                    "now": now,
                },
            )
            return ProjectionDefinitionPublication(
                definition_id=definition.definition_id,
                version=definition.version,
                semantic_hash=semantic_hash,
                changed=True,
                invalidated_targets=int(updated[0].get("invalidated_targets", 0) or 0),
            )

    def dirty_targets(
        self,
        definition: ProjectionDefinition,
        targets: Sequence[ProjectionTarget],
        *,
        reason: str,
    ) -> tuple[ProjectionWorkToken, ...]:
        reason = _require_nonblank("reason", reason)
        unique = _unique_targets(targets)
        if not unique:
            raise ValueError("dirty_targets requires at least one target")
        with self._repo.fence_locks.hold(self._lock_key(definition.definition_id)):
            self._require_current_definition(
                definition_id=definition.definition_id, definition_version=definition.version
            )
            return self._dirty_targets_locked(
                self._repo,
                definition_id=definition.definition_id,
                definition_version=definition.version,
                targets=unique,
                target_present=True,
                reason=reason,
            )

    def retire_targets(
        self,
        definition: ProjectionDefinition,
        targets: Sequence[ProjectionTarget],
        *,
        reason: str,
    ) -> tuple[ProjectionWorkToken, ...]:
        reason = _require_nonblank("reason", reason)
        unique = _unique_targets(targets)
        if not unique:
            raise ValueError("retire_targets requires at least one target")
        with self._repo.fence_locks.hold(self._lock_key(definition.definition_id)):
            self._require_current_definition(
                definition_id=definition.definition_id, definition_version=definition.version
            )
            return self._dirty_targets_locked(
                self._repo,
                definition_id=definition.definition_id,
                definition_version=definition.version,
                targets=unique,
                target_present=False,
                reason=reason,
            )
