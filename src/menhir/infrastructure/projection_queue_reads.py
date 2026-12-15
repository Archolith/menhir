"""Projection queue scanning and certification rules shared by Neo4j and FalkorDB."""

from __future__ import annotations

from typing import Any

from menhir.domain.projection import ProjectionTarget
from menhir.domain.projection_lifecycle import (
    ProjectionFreshnessAssessment,
    ProjectionLifecycleCorruptionError,
    ProjectionWorkToken,
)
from menhir.infrastructure.graph_tx_types import GraphExecutor
from menhir.infrastructure.projection_lifecycle_repository_encoding import (
    _require_nonblank,
    _target_from_json,
    _target_json,
    _work_key,
    _work_token_from_row,
)


class ProjectionQueueReads:
    """Backends provide a reader and their own generation-fenced quarantine write."""

    @property
    def _projection_reader(self) -> GraphExecutor:
        raise NotImplementedError

    def pending(
        self,
        *,
        definition_id: str | None = None,
        definition_version: int | None = None,
        limit: int = 100,
    ) -> tuple[ProjectionWorkToken, ...]:
        """Return dirty work. Workers must request their own definition.

        An unscoped diagnostic read remains strict and raises on corruption.
        Scoped reads quarantine malformed generations within their scope and continue scanning
        instead of treating a bad first page as an empty or permanently stuck queue.
        A version-scoped worker reads only work matching its installed version and
        the shared-current definition. Work outside that scope stays pending.
        Diagnostic reads without a version also show retained work that requires review.
        Queue emptiness is never a freshness certificate.
        """

        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be an integer >= 1")
        if definition_version is not None:
            if (
                not isinstance(definition_version, int)
                or isinstance(definition_version, bool)
                or definition_version < 1
            ):
                raise ValueError("definition_version must be an integer >= 1")
            if definition_id is None:
                raise ValueError("definition_version requires a definition_id")
        if definition_id is None:
            return self._pending_unscoped(limit=limit)
        definition_id = _require_nonblank("definition_id", definition_id)
        return self._pending_scoped(
            definition_id=definition_id, definition_version=definition_version, limit=limit,
        )

    @staticmethod
    def _pending_token(row: dict[str, Any]) -> ProjectionWorkToken:
        current_version = row.get("current_definition_version")
        if current_version is None:
            raise ProjectionLifecycleCorruptionError(
                "projection work references a missing definition"
            )
        token = _work_token_from_row(row)
        try:
            current_version = int(current_version)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ProjectionLifecycleCorruptionError(
                "projection work references an invalid definition version"
            ) from exc
        if token.definition_version != current_version and not (
            row.get("retained_for_review") is True and token.definition_version < current_version
        ):
            raise ProjectionLifecycleCorruptionError(
                "projection work version disagrees with shared-current definition"
            )
        return token

    def _pending_unscoped(self, *, limit: int) -> tuple[ProjectionWorkToken, ...]:
        """Preserve strict diagnostics and the original oldest-first order."""
        rows = self._projection_reader.execute(
            """
            MATCH (w:ProjectionWorkState)
            WHERE w.generation > coalesce(w.applied_generation,0)
            OPTIONAL MATCH (d:ProjectionDefinitionState {definition_id:w.definition_id})
            RETURN w.work_key AS work_key,
                   w.definition_id AS definition_id,
                   w.definition_version AS definition_version,
                   d.current_version AS current_definition_version,
                   w.target_json AS target_json,
                   w.generation AS generation,
                   w.target_present AS target_present,
                   w.reason AS reason,
                   w.review_generation=w.generation
                     AND w.review_definition_version=w.definition_version AS retained_for_review
            ORDER BY w.dirty_at ASC, w.work_key ASC
            LIMIT $limit
            """,
            {"limit": limit},
        )
        return tuple(self._pending_token(dict(row)) for row in rows)

    def _pending_scoped(
        self, *, definition_id: str, definition_version: int | None, limit: int
    ) -> tuple[ProjectionWorkToken, ...]:
        """Scan whole pages, skipping and quarantining exact corrupt generations.

        The already-seen keys avoid relying on OFFSET while quarantine and other
        writers change the eligible set. The scan budget raises rather than
        returning a misleading empty result under a pathological corrupt backlog.
        """
        tokens: list[ProjectionWorkToken] = []
        seen_keys: list[str] = []
        scan_budget = max(1_000, limit * 10)
        while len(tokens) < limit:
            page_size = min(100, max(32, limit - len(tokens)))
            rows = self._projection_reader.execute(
                """
                MATCH (w:ProjectionWorkState)
                WHERE w.definition_id = $definition_id
                  AND ($definition_version IS NULL OR w.definition_version = $definition_version)
                  AND w.generation > coalesce(w.applied_generation,0)
                  AND (w.quarantine_generation IS NULL
                       OR w.quarantine_generation <> w.generation)
                  AND (w.work_key IS NULL OR NOT w.work_key IN $seen_keys)
                OPTIONAL MATCH (d:ProjectionDefinitionState {definition_id:w.definition_id})
                WITH w, w.definition_version AS work_version, d.current_version AS current_version
                WHERE $definition_version IS NULL
                   OR (work_version = $definition_version AND current_version = $definition_version)
                RETURN w.work_key AS work_key,
                       w.definition_id AS definition_id,
                       work_version AS definition_version,
                       current_version AS current_definition_version,
                       w.target_json AS target_json,
                       w.generation AS generation,
                       w.target_present AS target_present,
                       w.reason AS reason,
                       w.review_generation=w.generation
                         AND w.review_definition_version=work_version AS retained_for_review
                ORDER BY w.dirty_at ASC, w.work_key ASC
                LIMIT $limit
                """,
                {
                    "definition_id": definition_id,
                    "definition_version": definition_version,
                    "seen_keys": seen_keys.copy(),
                    "limit": page_size,
                },
            )
            if not rows:
                break
            for raw in rows:
                row = dict(raw)
                work_key = row.get("work_key")
                if not isinstance(work_key, str) or not work_key:
                    raise ProjectionLifecycleCorruptionError(
                        "scoped projection work has no usable work_key to quarantine"
                    )
                seen_keys.append(work_key)
                if str(row.get("definition_id") or "") != definition_id:
                    raise ProjectionLifecycleCorruptionError(
                        "scoped pending query returned work from another definition"
                    )
                try:
                    token = self._pending_token(row)
                except ProjectionLifecycleCorruptionError as exc:
                    self._quarantine_pending_generation(row, reason=str(exc))
                else:
                    tokens.append(token)
                if len(tokens) >= limit:
                    break
            if len(seen_keys) >= scan_budget and len(tokens) < limit:
                raise ProjectionLifecycleCorruptionError(
                    "projection pending scan budget exhausted; "
                    "retry after quarantined work is inspected"
                )
        return tuple(tokens)

    def assess_freshness(
        self,
        *,
        definition_id: str,
        target: ProjectionTarget,
        current_projection_hash: str | None,
    ) -> ProjectionFreshnessAssessment:
        """Assess exact current-state freshness; queue emptiness alone is never sufficient."""

        definition_id = _require_nonblank("definition_id", definition_id)
        if not isinstance(target, ProjectionTarget):
            raise TypeError("target must be a ProjectionTarget")
        if current_projection_hash is not None:
            current_projection_hash = _require_nonblank(
                "current_projection_hash",
                current_projection_hash,
            )
        work_key = _work_key(definition_id, target)
        rows = self._projection_reader.execute(
            """
            OPTIONAL MATCH (d:ProjectionDefinitionState {definition_id:$definition_id})
            OPTIONAL MATCH (w:ProjectionWorkState {work_key:$work_key})
            OPTIONAL MATCH (r:ProjectionDerivationReceipt {receipt_key:w.certified_receipt_key})
            RETURN d.current_version AS current_definition_version,
                   w.definition_id AS work_definition_id,
                   w.definition_version AS work_definition_version,
                   w.target_json AS target_json,
                   w.generation AS work_generation,
                   coalesce(w.applied_generation,0) AS applied_generation,
                   w.target_present AS target_present,
                   w.review_generation=w.generation
                     AND w.review_definition_version=w.definition_version AS retained_for_review,
                   w.certified_definition_version AS certified_definition_version,
                   w.certified_generation AS certified_generation,
                   w.certified_projection_hash AS certified_projection_hash,
                   w.certified_derivation_id AS certified_derivation_id,
                   w.certified_receipt_key AS certified_receipt_key,
                   r.receipt_key AS receipt_key,
                   r.definition_id AS receipt_definition_id,
                   r.definition_version AS receipt_definition_version,
                   r.target_json AS receipt_target_json,
                   r.target_present AS receipt_target_present,
                   r.generation AS receipt_generation,
                   r.projection_hash AS receipt_projection_hash,
                   r.derivation_id AS receipt_derivation_id
            """,
            {"definition_id": definition_id, "work_key": work_key},
        )
        if len(rows) != 1:
            raise ProjectionLifecycleCorruptionError(
                "freshness read did not produce exactly one snapshot row"
            )
        row = rows[0]
        current_version_raw = row.get("current_definition_version")
        if current_version_raw is None:
            if row.get("work_definition_id") is not None:
                raise ProjectionLifecycleCorruptionError(
                    "projection work exists without its shared-current definition"
                )
            return self._assessment(
                state="unavailable",
                reason="definition_not_published",
                definition_id=definition_id,
                target=target,
                current_projection_hash=current_projection_hash,
            )
        current_version = int(current_version_raw)

        if row.get("work_definition_id") is None:
            return self._assessment(
                state="unavailable",
                reason="target_not_registered",
                definition_id=definition_id,
                target=target,
                current_definition_version=current_version,
                current_projection_hash=current_projection_hash,
            )
        return self._assess_registered(row, definition_id, target, current_version, current_projection_hash)

    @staticmethod
    def _assess_registered(
        row: dict[str, Any], definition_id: str, target: ProjectionTarget,
        current_version: int, current_projection_hash: str | None,
    ) -> ProjectionFreshnessAssessment:
        if str(row.get("work_definition_id")) != definition_id:
            raise ProjectionLifecycleCorruptionError(
                "freshness work_key resolved to a different definition"
            )
        persisted_target = _target_from_json(row.get("target_json"))
        if persisted_target != target:
            raise ProjectionLifecycleCorruptionError(
                "freshness work_key resolved to a different target"
            )

        work_version = int(row.get("work_definition_version", 0) or 0)
        work_generation = int(row.get("work_generation", 0) or 0)
        applied_generation = int(row.get("applied_generation", 0) or 0)
        retained = (
            row.get("retained_for_review") is True
            and 0 < work_version < current_version
            and applied_generation < work_generation
        )
        if work_version != current_version and not retained:
            raise ProjectionLifecycleCorruptionError(
                "freshness work version disagrees with shared-current definition"
            )
        if work_generation < 1 or applied_generation < 0 or applied_generation > work_generation:
            raise ProjectionLifecycleCorruptionError(
                "freshness work generations are invalid"
            )

        certified_version = (
            None
            if row.get("certified_definition_version") is None
            else int(row["certified_definition_version"])
        )
        certified_generation = (
            None
            if row.get("certified_generation") is None
            else int(row["certified_generation"])
        )
        certified_hash = (
            None
            if row.get("certified_projection_hash") is None
            else str(row["certified_projection_hash"])
        )
        derivation_id = (
            None
            if row.get("certified_derivation_id") is None
            else str(row["certified_derivation_id"])
        )

        base = dict(
            definition_id=definition_id,
            target=target,
            current_definition_version=current_version,
            target_present=row.get("target_present"),
            work_generation=work_generation,
            applied_generation=applied_generation,
            certified_definition_version=certified_version,
            certified_generation=certified_generation,
            certified_projection_hash=certified_hash,
            current_projection_hash=current_projection_hash,
            derivation_id=derivation_id,
        )
        if retained:
            return ProjectionFreshnessAssessment(
                state="stale",
                reason="version_review_required",
                **base,
            )
        if current_projection_hash is None:
            return ProjectionFreshnessAssessment(
                state="unavailable",
                reason="projection_state_unavailable",
                **base,
            )

        reasons = [reason for failed, reason in (
            (applied_generation != work_generation, "pending_generation"),
            (certified_version != current_version, "definition_version_not_certified"),
            (certified_generation != work_generation, "generation_not_certified"),
            (certified_hash != current_projection_hash, "projection_hash_not_certified"),
            (not derivation_id, "derivation_not_certified"),
        ) if failed]
        reasons.extend(_receipt_mismatches(
            row, definition_id, current_version, target, work_generation, current_projection_hash, derivation_id,
        ))
        if reasons:
            return ProjectionFreshnessAssessment(
                state="stale",
                reason=",".join(reasons),
                **base,
            )
        return ProjectionFreshnessAssessment(
            state="fresh",
            reason="certified_current",
            **base,
        )

    @staticmethod
    def _assessment(
        *,
        state: str,
        reason: str,
        definition_id: str,
        target: ProjectionTarget,
        current_definition_version: int | None = None,
        current_projection_hash: str | None = None,
    ) -> ProjectionFreshnessAssessment:
        return ProjectionFreshnessAssessment(
            state=state,  # type: ignore[arg-type]
            reason=reason,
            definition_id=definition_id,
            target=target,
            current_definition_version=current_definition_version,
            target_present=None,
            work_generation=None,
            applied_generation=None,
            certified_definition_version=None,
            certified_generation=None,
            certified_projection_hash=None,
            current_projection_hash=current_projection_hash,
            derivation_id=None,
        )


def _receipt_mismatches(
    row: dict[str, Any], definition_id: str, current_version: int, target: ProjectionTarget,
    work_generation: int, current_projection_hash: str, derivation_id: str | None,
) -> list[str]:
    reasons: list[str] = []
    receipt_key = row.get("certified_receipt_key")
    if not receipt_key or row.get("receipt_key") != receipt_key:
        reasons.append("derivation_receipt_missing")
    else:
        if str(row.get("receipt_definition_id") or "") != definition_id:
            reasons.append("derivation_receipt_definition_mismatch")
        if int(row.get("receipt_definition_version", 0) or 0) != current_version:
            reasons.append("derivation_receipt_version_mismatch")
        if row.get("receipt_target_json") != _target_json(target):
            reasons.append("derivation_receipt_target_mismatch")
        if row.get("receipt_target_present") != row.get("target_present"):
            reasons.append("derivation_receipt_presence_mismatch")
        if int(row.get("receipt_generation", 0) or 0) != work_generation:
            reasons.append("derivation_receipt_generation_mismatch")
        if str(row.get("receipt_projection_hash") or "") != current_projection_hash:
            reasons.append("derivation_receipt_hash_mismatch")
        if str(row.get("receipt_derivation_id") or "") != (derivation_id or ""):
            reasons.append("derivation_receipt_id_mismatch")
    return reasons
