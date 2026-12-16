"""Pending-work reads and commit.

Part of FalkorProjectionLifecycleRepository; composed by menhir.infrastructure.falkor_backend.projection_lifecycle.
"""

from __future__ import annotations

import math
from time import monotonic
from typing import Any

from menhir.domain.projection_lifecycle import (
    ProjectionFreshnessCertificate,
    ProjectionLifecycleCorruptionError,
    ProjectionWorkAlreadyCompletedError,
    ProjectionWorkToken,
    StaleProjectionWorkError,
)
from menhir.infrastructure.falkor_atomic import compose_atomic_write
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.falkor_backend.projection_lifecycle_tx import FalkorTxAdapter
from menhir.infrastructure.graph_tx_types import GraphExecutor
from menhir.infrastructure.projection_lifecycle_repository_encoding import (
    MaterializationCallback,
    _receipt_key,
    _require_nonblank,
    _target_json,
    _work_token_from_row,
)
from menhir.infrastructure.projection_queue_reads import ProjectionQueueReads


class _CommitBudget:
    """Share one deadline across preflight, materializer reads and the final atomic command.

    Python callbacks cannot be interrupted. If one overruns, refuse the
    next dispatch, including certification. Never report a timeout after a successful write.
    """

    def __init__(self, repo: GraphExecutor, seconds: float) -> None:
        if isinstance(seconds, bool) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("commit timeout must be positive and finite")
        self._repo = repo
        self.deadline = monotonic() + seconds

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **kwargs: object,
    ) -> list[dict[str, Any]]:
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Falkor projection commit deadline expired")
        return self._repo.execute(query, params=params, timeout_s=remaining)


class ProjectionPendingMixin(ProjectionQueueReads):
    """Pending-work reads and commit."""

    @property
    def _projection_reader(self) -> GraphExecutor:
        return self._repo

    def commit(
        self,
        token: ProjectionWorkToken,
        *,
        derivation_id: str,
        materialize: MaterializationCallback,
        timeout_s: float | None = None,
    ) -> ProjectionFreshnessCertificate:
        seconds = timeout_s if timeout_s is not None else self._commit_timeout_s
        executor = self._repo if seconds is None else _CommitBudget(self._repo, seconds)
        if not isinstance(token, ProjectionWorkToken):
            raise TypeError("token must be a ProjectionWorkToken")
        derivation_id = _require_nonblank("derivation_id", derivation_id)
        if not callable(materialize):
            raise TypeError("materialize must be callable")
        locks = self._repo.fence_locks
        key = self._lock_key(token.definition_id)
        fence = locks.hold(key) if seconds is None else locks.hold(key, deadline=executor.deadline)
        with fence:
            return self._commit_locked(executor, token, derivation_id, materialize)

    def _commit_locked(
        self, executor: GraphExecutor, token: ProjectionWorkToken, derivation_id: str,
        materialize: MaterializationCallback,
    ) -> ProjectionFreshnessCertificate:
        self._require_current_definition(
            definition_id=token.definition_id,
            definition_version=token.definition_version,
            coordinate=False, reader=executor,
        )
        rows = executor.execute(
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
        receipts = executor.execute(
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

        tx = FalkorTxAdapter(executor)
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
                committed = executor.execute(composed_query, params=composed_params)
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

        certified = executor.execute(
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
