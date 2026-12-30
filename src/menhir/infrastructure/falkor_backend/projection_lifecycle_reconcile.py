"""Retained-work resolution and whole-target reconciliation.

Part of FalkorProjectionLifecycleRepository; composed by menhir.infrastructure.falkor_backend.projection_lifecycle.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from menhir.domain.projection import ProjectionDefinition, ProjectionTarget
from menhir.domain.projection_lifecycle import (
    ProjectionLifecycleCorruptionError, ProjectionWorkToken, StaleProjectionWorkError,
)
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.projection_lifecycle_repository_encoding import (
    _require_nonblank, _target_json, _unique_targets, _work_key, _work_token_from_row,
)

class ProjectionReconcileMixin:
    """Retained-work resolution and whole-target reconciliation."""

    def _quarantine_pending_generation(self, row: dict[str, Any], *, reason: str) -> None:
        self._repo.execute(
            """
            MATCH (w:ProjectionWorkState {work_key: $work_key})
            WHERE w.definition_id = $definition_id
              AND (w.definition_version = $version OR (w.definition_version IS NULL AND $version IS NULL))
              AND w.generation = $generation
              AND w.generation > coalesce(w.applied_generation, 0)
              AND (w.target_json = $target_json OR (w.target_json IS NULL AND $target_json IS NULL))
              AND ($retained_when_read OR NOT coalesce(w.review_generation = w.generation
                    AND w.review_definition_version = w.definition_version, false))
            SET w.quarantine_generation = $generation,
                w.quarantine_definition_version = $version,
                w.quarantine_reason = $reason,
                w.quarantined_at = $now
            """,
            params={
                "work_key": row["work_key"],
                "definition_id": row["definition_id"],
                "version": row.get("definition_version"),
                "generation": row.get("generation"),
                "target_json": row.get("target_json"),
                "retained_when_read": row.get("retained_for_review") is True,
                "reason": reason[:500],
                "now": falkor_now(),
            },
        )

    def resolve_retained_work_at_version(
        self, token: ProjectionWorkToken, *, current_version: int, retire: bool, reason: str,
    ) -> ProjectionWorkToken:
        """Migrate or retire one retained generation under ``current_version``.

        For an operator who has no extension code loaded: only the definition id and the version
        the operator inspected are needed. ``current_version`` is checked against the shared
        definition under its lock, so if any other version is current by then (a publication
        after the operator looked), ``StaleProjectionDefinitionError`` is raised and nothing
        changes. The operator never resolves work under a version they did not see.
        """
        if type(current_version) is not int or current_version < 2:
            raise ValueError("current_version must be an integer >= 2")
        return self._resolve_retained_work(
            token.definition_id if isinstance(token, ProjectionWorkToken) else "",
            current_version, token, reason=reason, retire=retire,
        )

    def migrate_retained_work(
        self,
        definition: ProjectionDefinition,
        token: ProjectionWorkToken,
        *,
        reason: str,
    ) -> ProjectionWorkToken:
        if not isinstance(definition, ProjectionDefinition):
            raise TypeError("definition must be a ProjectionDefinition")
        return self._resolve_retained_work(definition.definition_id, definition.version, token, reason=reason, retire=False)

    def retire_retained_work(
        self,
        definition: ProjectionDefinition,
        token: ProjectionWorkToken,
        *,
        reason: str,
    ) -> ProjectionWorkToken:
        if not isinstance(definition, ProjectionDefinition):
            raise TypeError("definition must be a ProjectionDefinition")
        return self._resolve_retained_work(definition.definition_id, definition.version, token, reason=reason, retire=True)

    def _resolve_retained_work(
        self,
        definition_id: str,
        definition_version: int,
        token: ProjectionWorkToken,
        *,
        reason: str,
        retire: bool,
    ) -> ProjectionWorkToken:
        if not isinstance(token, ProjectionWorkToken):
            raise TypeError("token must be a ProjectionWorkToken")
        if (
            token.definition_id != definition_id
            or token.definition_version >= definition_version
        ):
            raise ValueError(
                "token must name an older generation of the same projection definition"
            )
        reason = _require_nonblank("reason", reason)
        expected_target_json = _target_json(token.target)
        next_target_present = token.target_present and not retire
        with self._repo.fence_locks.hold(self._lock_key(definition_id)):
            self._require_current_definition(
                definition_id=definition_id,
                definition_version=definition_version,
            )
            # Single atomic statement: verify the exact retained generation and target
            # identity BEFORE removing the review marker and advancing the generation.
            rows = self._repo.execute(
                """
                MATCH (w:ProjectionWorkState {work_key: $work_key})
                WHERE w.definition_id = $definition_id
                  AND w.definition_version = $older_version
                  AND w.generation = $generation
                  AND w.target_present = $target_present
                  AND w.target_json = $expected_target_json
                  AND w.review_definition_version = $older_version
                  AND w.review_generation = $generation
                  AND w.generation > coalesce(w.applied_generation, 0)
                  AND (w.quarantine_generation IS NULL OR w.quarantine_generation <> w.generation)
                REMOVE w.review_definition_version, w.review_generation
                SET w.definition_version = $new_version,
                    w.generation = coalesce(w.generation, 0) + 1,
                    w.target_present = $next_target_present,
                    w.reason = $reason,
                    w.dirty_at = $now,
                    w.certified_definition_version = null,
                    w.certified_generation = null,
                    w.certified_projection_hash = null,
                    w.certified_derivation_id = null,
                    w.certified_receipt_key = null,
                    w.certified_at = null
                RETURN w.work_key AS work_key,
                       w.definition_id AS definition_id,
                       w.definition_version AS definition_version,
                       w.target_json AS target_json,
                       w.generation AS generation,
                       w.target_present AS target_present,
                       w.reason AS reason
                """,
                {
                    "work_key": token.work_key,
                    "definition_id": token.definition_id,
                    "older_version": token.definition_version,
                    "new_version": definition_version,
                    "generation": token.generation,
                    "target_present": token.target_present,
                    "expected_target_json": expected_target_json,
                    "next_target_present": next_target_present,
                    "reason": reason,
                    "now": falkor_now(),
                },
            )
            if not rows:
                raise StaleProjectionWorkError(
                    "the exact retained generation is no longer eligible for resolution"
                )
            if len(rows) != 1:
                raise ProjectionLifecycleCorruptionError("retained work identity is not unique")
            return _work_token_from_row(dict(rows[0]))

    def reconcile_all_targets(
        self,
        definition: ProjectionDefinition,
        desired_targets: Sequence[ProjectionTarget],
        *,
        reason: str = "target_set_reconciled",
    ) -> tuple[ProjectionWorkToken, ...]:
        if not isinstance(definition, ProjectionDefinition):
            raise TypeError("definition must be a ProjectionDefinition")
        reason = _require_nonblank("reason", reason)
        desired_targets = _unique_targets(desired_targets)
        with self._repo.fence_locks.hold(self._lock_key(definition.definition_id)):
            self._require_current_definition(
                definition_id=definition.definition_id,
                definition_version=definition.version,
            )
            existing_rows = self._repo.execute(
                """
                MATCH (w:ProjectionWorkState {definition_id: $definition_id})
                RETURN w.work_key AS work_key,
                       w.definition_id AS definition_id,
                       w.definition_version AS definition_version,
                       w.target_json AS target_json,
                       w.generation AS generation,
                       w.target_present AS target_present,
                       w.reason AS reason,
                       w.review_generation = w.generation
                         AND w.review_definition_version = w.definition_version
                         AND w.generation > coalesce(w.applied_generation, 0) AS retained_for_review
                """,
                {"definition_id": definition.definition_id},
            )
            existing: dict[str, ProjectionWorkToken] = {}
            for row in existing_rows:
                token = _work_token_from_row(dict(row))
                if token.definition_version != definition.version and not (
                    row.get("retained_for_review") is True
                    and token.definition_version < definition.version
                ):
                    raise ProjectionLifecycleCorruptionError(
                        "target index contains work from a non-current definition version"
                    )
                encoded = _target_json(token.target)
                if encoded in existing:
                    raise ProjectionLifecycleCorruptionError(
                        "target index contains duplicate projection identities"
                    )
                existing[encoded] = token
            desired = {_target_json(t): t for t in desired_targets}
            make_present = [
                desired[k]
                for k in sorted(desired)
                if k not in existing or not existing[k].target_present
            ]
            make_absent = [
                tok.target
                for k, tok in sorted(existing.items())
                if tok.target_present and k not in desired
            ]
            combined_payloads = [
                {
                    "work_key": _work_key(definition.definition_id, target),
                    "target_json": _target_json(target),
                    "target_present": True,
                }
                for target in make_present
            ] + [
                {
                    "work_key": _work_key(definition.definition_id, target),
                    "target_json": _target_json(target),
                    "target_present": False,
                }
                for target in make_absent
            ]
            if not combined_payloads:
                return ()
            # Single atomic native statement covering BOTH additions and removals so a
            # failure cannot leave replacement targets partially applied.
            # A quarantined hold is corrupt, not reviewable (#1146).
            rows = self._repo.execute(
                """
                UNWIND $targets AS row
                MERGE (w:ProjectionWorkState {work_key: row.work_key})
                  ON CREATE SET w.definition_id = $definition_id,
                                w.target_json = row.target_json,
                                w.generation = 0,
                                w.applied_generation = 0,
                                w.created_at = $now
                WITH w, row, coalesce(w.review_generation = w.generation
                                 AND w.review_definition_version = w.definition_version
                                 AND w.generation > coalesce(w.applied_generation, 0)
                                 AND NOT coalesce(w.quarantine_generation = w.generation, false), false) AS retained
                FOREACH (item IN CASE WHEN retained THEN [] ELSE [w] END |
                  SET item.target_json = CASE
                        WHEN w.definition_id = $definition_id AND w.quarantine_generation = w.generation
                        THEN row.target_json
                        ELSE w.target_json
                    END,
                    item.definition_version = $definition_version,
                    item.generation = coalesce(item.generation, 0) + 1,
                    item.target_present = row.target_present,
                    item.reason = $reason,
                    item.dirty_at = $now,
                    item.certified_definition_version = null,
                    item.certified_generation = null,
                    item.certified_projection_hash = null,
                    item.certified_derivation_id = null,
                    item.certified_receipt_key = null,
                    item.certified_at = null
                )
                RETURN w.work_key AS work_key,
                       w.definition_id AS definition_id,
                       w.definition_version AS definition_version,
                       w.target_json AS target_json,
                       w.generation AS generation,
                       w.target_present AS target_present,
                       w.reason AS reason,
                       retained AS retained_for_review
                """,
                {
                    "definition_id": definition.definition_id,
                    "definition_version": definition.version,
                    "targets": combined_payloads,
                    "reason": reason,
                    "now": falkor_now(),
                },
            )
            if len(rows) != len(combined_payloads):
                raise ProjectionLifecycleCorruptionError(
                    "reconcile_all_targets did not return every requested work row"
                )
            if any(row.get("retained_for_review") for row in rows):
                raise StaleProjectionWorkError(
                    "an older pending projection generation requires version review"
                )
            tokens = tuple(_work_token_from_row(dict(row)) for row in rows)
            return tuple(sorted(tokens, key=lambda tok: tok.target.sort_key))
