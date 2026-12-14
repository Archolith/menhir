"""Pending-work reads and commit.

Part of FalkorProjectionLifecycleRepository; composed by menhir.infrastructure.falkor_backend.projection_lifecycle.
"""

from __future__ import annotations

from menhir.domain.projection_lifecycle import (
    ProjectionFreshnessCertificate, ProjectionLifecycleCorruptionError, ProjectionWorkAlreadyCompletedError, ProjectionWorkToken, StaleProjectionWorkError,
)
from menhir.infrastructure.falkor_atomic import compose_atomic_write
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.projection_lifecycle_repository_encoding import (
    MaterializationCallback, _receipt_key, _require_nonblank, _target_json, _work_token_from_row,
)
from menhir.infrastructure.falkor_backend.projection_lifecycle_tx import FalkorTxAdapter

class ProjectionPendingMixin:
    """Pending-work reads and commit."""

    def pending(
        self,
        *,
        definition_id: str | None = None,
        definition_version: int | None = None,
        limit: int = 100,
    ) -> tuple[ProjectionWorkToken, ...]:
        if definition_id is None:
            rows = self._repo.execute(
                """
                MATCH (w:ProjectionWorkState)
                WHERE w.generation > coalesce(w.applied_generation, 0)
                OPTIONAL MATCH (d:ProjectionDefinitionState {definition_id: w.definition_id})
                RETURN w.work_key AS work_key,
                       w.definition_id AS definition_id,
                       w.definition_version AS definition_version,
                       d.current_version AS current_definition_version,
                       w.target_json AS target_json,
                       w.generation AS generation,
                       w.target_present AS target_present,
                       w.reason AS reason,
                       w.review_generation = w.generation
                         AND w.review_definition_version = w.definition_version AS retained_for_review
                ORDER BY w.dirty_at ASC, w.work_key ASC
                LIMIT $limit
                """,
                {"limit": limit},
            )
            return tuple(_work_token_from_row(dict(r)) for r in rows)

        definition_id = _require_nonblank("definition_id", definition_id)
        rows = self._repo.execute(
            """
            MATCH (w:ProjectionWorkState)
            WHERE w.definition_id = $definition_id
              AND ($definition_version IS NULL OR w.definition_version = $definition_version)
              AND w.generation > coalesce(w.applied_generation, 0)
              AND (w.quarantine_generation IS NULL
                   OR w.quarantine_generation <> w.generation)
            OPTIONAL MATCH (d:ProjectionDefinitionState {definition_id: w.definition_id})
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
                   w.review_generation = w.generation
                     AND w.review_definition_version = work_version AS retained_for_review
            ORDER BY w.dirty_at ASC, w.work_key ASC
            LIMIT $limit
            """,
            {
                "definition_id": definition_id,
                "definition_version": definition_version,
                "limit": limit,
            },
        )
        return tuple(_work_token_from_row(dict(r)) for r in rows)

    def commit(
        self,
        token: ProjectionWorkToken,
        *,
        derivation_id: str,
        materialize: MaterializationCallback,
        timeout_s: float | None = None,
    ) -> ProjectionFreshnessCertificate:
        _ = timeout_s
        if not isinstance(token, ProjectionWorkToken):
            raise TypeError("token must be a ProjectionWorkToken")
        derivation_id = _require_nonblank("derivation_id", derivation_id)
        if not callable(materialize):
            raise TypeError("materialize must be callable")
        with self._repo.fence_locks.hold(self._lock_key(token.definition_id)):
            self._require_current_definition(
                definition_id=token.definition_id,
                definition_version=token.definition_version,
                coordinate=False,
            )
            rows = self._repo.execute(
                """
                MATCH (w:ProjectionWorkState {work_key: $work_key})
                RETURN w.work_key AS work_key,
                       w.definition_id AS definition_id,
                       w.definition_version AS definition_version,
                       w.target_json AS target_json,
                       w.generation AS generation,
                       coalesce(w.applied_generation, 0) AS applied_generation,
                       w.quarantine_generation AS quarantine_generation,
                       w.quarantine_definition_version AS quarantine_definition_version,
                       w.target_present AS target_present,
                       w.reason AS reason
                """,
                {"work_key": token.work_key},
            )
            if not rows:
                raise StaleProjectionWorkError("projection work token no longer exists")
            if len(rows) != 1:
                raise ProjectionLifecycleCorruptionError("projection work identity is not unique")
            row = dict(rows[0])
            persisted = _work_token_from_row(row)
            if (
                persisted.definition_id != token.definition_id
                or persisted.definition_version != token.definition_version
                or persisted.target != token.target
            ):
                raise ProjectionLifecycleCorruptionError(
                    "projection work token identity disagrees with persisted work"
                )
            if (
                persisted.generation != token.generation
                or persisted.target_present != token.target_present
            ):
                raise StaleProjectionWorkError(
                    "projection work token no longer names the current generation/state"
                )
            applied_generation = int(row.get("applied_generation", 0) or 0)
            if (
                row.get("quarantine_generation") == token.generation
                and row.get("quarantine_definition_version") == token.definition_version
            ):
                raise ProjectionLifecycleCorruptionError(
                    "cannot certify quarantined projection work generation"
                )
            if applied_generation == token.generation:
                raise ProjectionWorkAlreadyCompletedError(
                    "projection work generation is already completed"
                )
            if applied_generation > token.generation:
                raise StaleProjectionWorkError(
                    "projection work token predates the applied generation"
                )
            receipt_key = _receipt_key(token.work_key, token.generation)
            receipt_identity = {
                "work_key": token.work_key,
                "definition_id": token.definition_id,
                "definition_version": token.definition_version,
                "target_json": _target_json(token.target),
                "target_present": token.target_present,
                "generation": token.generation,
                "derivation_id": derivation_id,
            }
            # Check the known receipt fields before invoking the callback. Its hash is
            # checked in the same statement that applies certification.
            receipts = self._repo.execute(
                """
                MATCH (r:ProjectionDerivationReceipt {receipt_key: $receipt_key})
                RETURN r.work_key AS work_key,
                       r.definition_id AS definition_id,
                       r.definition_version AS definition_version,
                       r.target_json AS target_json,
                       r.target_present AS target_present,
                       r.generation AS generation,
                       r.derivation_id AS derivation_id
                LIMIT 2
                """,
                {"receipt_key": receipt_key},
            )
            if receipts and receipts != [receipt_identity]:
                raise ProjectionLifecycleCorruptionError(
                    "projection derivation receipt/certificate did not match the fenced write"
                )

            tx = FalkorTxAdapter(self._repo)
            projection_hash = _require_nonblank(
                "materialized projection_hash", materialize(tx, token)
            )
            now = falkor_now()
            cert_body = """
                MATCH (d:ProjectionDefinitionState {definition_id: $definition_id})
                WHERE d.current_version = $definition_version
                MATCH (w:ProjectionWorkState {work_key: $work_key})
                WHERE w.definition_id = $definition_id
                  AND w.definition_version = $definition_version
                  AND w.target_json = $target_json
                  AND w.target_present = $target_present
                  AND w.generation = $generation
                  AND coalesce(w.applied_generation, 0) < $generation
                  AND (coalesce(w.quarantine_generation, 0) <> $generation
                       OR coalesce(w.quarantine_definition_version, 0) <> $definition_version)
                OPTIONAL MATCH (existing:ProjectionDerivationReceipt {receipt_key: $receipt_key})
                WITH d, w, collect(existing) AS receipts
                WHERE size(receipts) = 0 OR (size(receipts) = 1 AND all(r IN receipts WHERE
                          r.work_key = $work_key
                      AND r.definition_id = $definition_id
                      AND r.definition_version = $definition_version
                      AND r.target_json = $target_json
                      AND r.target_present = $target_present
                      AND r.generation = $generation
                      AND r.derivation_id = $derivation_id
                      AND r.projection_hash = $projection_hash))
                MERGE (r:ProjectionDerivationReceipt {receipt_key: $receipt_key})
                  ON CREATE SET r.work_key = $work_key,
                                r.definition_id = $definition_id,
                                r.definition_version = $definition_version,
                                r.target_json = $target_json,
                                r.target_present = $target_present,
                                r.generation = $generation,
                                r.derivation_id = $derivation_id,
                                r.projection_hash = $projection_hash,
                                r.created_at = $now
                SET d.coordination_epoch = coalesce(d.coordination_epoch, 0) + 1,
                    w.applied_generation = $generation,
                    w.applied_definition_version = $definition_version,
                    w.applied_projection_hash = $projection_hash,
                    w.certified_definition_version = $definition_version,
                    w.certified_generation = $generation,
                    w.certified_projection_hash = $projection_hash,
                    w.certified_derivation_id = $derivation_id,
                    w.certified_receipt_key = $receipt_key,
                    w.completed_at = $now,
                    w.certified_at = $now
                """
            cert_params = {
                **receipt_identity,
                "projection_hash": projection_hash,
                "receipt_key": receipt_key,
                "now": now,
            }
            if tx.has_staged_writes:
                tx.plan.add_step(cert_body, cert_params, count_expression="1", required=1)
                composed_query, composed_params = compose_atomic_write(
                    tx.plan.steps,
                    tx.plan.reads,
                    max_steps=tx.plan.max_steps,
                    max_reads=tx.plan.max_reads,
                    max_snapshot_rows=tx.plan.max_snapshot_rows,
                )
                try:
                    committed = self._repo.execute(composed_query, params=composed_params)
                except Exception as exc:
                    if "step" in str(exc).lower() and "0" in str(exc):
                        raise ProjectionLifecycleCorruptionError(
                            "projection derivation receipt/certificate did not match the fenced write"
                        ) from exc
                    raise
                if not committed:
                    raise StaleProjectionWorkError(
                        "projection commit rolled back because a snapshotted input changed before commit"
                    )
                return ProjectionFreshnessCertificate(
                    definition_id=token.definition_id,
                    definition_version=token.definition_version,
                    target=token.target,
                    generation=token.generation,
                    target_present=token.target_present,
                    projection_hash=projection_hash,
                    derivation_id=derivation_id,
                )

            certified = self._repo.execute(
                cert_body
                + """
                RETURN w.certified_projection_hash AS projection_hash,
                       w.certified_derivation_id AS derivation_id
                """,
                cert_params,
            )
            if len(certified) != 1:
                raise ProjectionLifecycleCorruptionError(
                    "projection derivation receipt/certificate did not match the fenced write"
                )
            return ProjectionFreshnessCertificate(
                definition_id=token.definition_id,
                definition_version=token.definition_version,
                target=token.target,
                generation=token.generation,
                target_present=token.target_present,
                projection_hash=str(certified[0]["projection_hash"]),
                derivation_id=str(certified[0]["derivation_id"]),
            )
