"""Self-contained FalkorDBLite implementation of ProjectionLifecycleRepository."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any, NoReturn

from menhir.domain.projection import ProjectionDefinition, ProjectionTarget
from menhir.domain.projection_lifecycle import (
    ProjectionDefinitionNotPublishedError,
    ProjectionDefinitionPublication,
    ProjectionFreshnessAssessment,
    ProjectionFreshnessCertificate,
    ProjectionLifecycleCorruptionError,
    ProjectionWorkAlreadyCompletedError,
    ProjectionWorkToken,
    StaleProjectionDefinitionError,
    StaleProjectionWorkError,
)
from menhir.infrastructure.falkor_atomic import (
    FalkorAtomicWriteUnsupported,
    FalkorWritePlan,
    compose_atomic_write,
)
from menhir.infrastructure.falkor_backend.clock import falkor_cutoff, falkor_now
from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
from menhir.infrastructure.graph_tx_types import GraphExecutor
from menhir.infrastructure.projection_lifecycle_repository_encoding import (
    MaterializationCallback,
    _receipt_key,
    _require_nonblank,
    _target_from_json,
    _target_json,
    _unique_targets,
    _work_key,
    _work_token_from_row,
)

logger = logging.getLogger(__name__)

_FALKOR_INDEX_DDL: tuple[str, ...] = (
    "CREATE INDEX FOR (d:ProjectionDefinitionState) ON (d.definition_id)",
    "CREATE INDEX FOR (w:ProjectionWorkState) ON (w.work_key)",
    "CREATE INDEX FOR (w:ProjectionWorkState) ON (w.definition_id)",
    "CREATE INDEX FOR (r:ProjectionDerivationReceipt) ON (r.receipt_key)",
    "CREATE INDEX FOR (r:ProjectionDerivationReceipt) ON (r.derivation_id)",
    "CREATE INDEX FOR (p:ProjectionPreparationReport) ON (p.report_key)",
)


_CYPHER_LITERAL_OR_COMMENT_RE = re.compile(
    r"//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"",
    re.DOTALL,
)
_CYPHER_WRITE_RE = re.compile(
    r"\b(?:CREATE|MERGE|SET|DELETE|DETACH|REMOVE|FOREACH|DROP|CALL)\b",
    re.IGNORECASE,
)


def _strip_cypher_literals_and_comments(query: str) -> str:
    return _CYPHER_LITERAL_OR_COMMENT_RE.sub(" ", query)


class FalkorTxAdapter:
    """Write-plan adapter for FalkorProjectionLifecycleRepository.commit().

    Supports two modes, both failing closed before dispatching uncertified writes:
    - Read-only callbacks (legacy tests/no-op materializers) may issue reads via ``execute``
      as long as they never stage a write.
    - Writing materializers declare reads via ``snapshot(query, order_by=...)`` and stage
      blind writes via ``execute`` / ``add_step``. Everything is composed with the
      certification receipt into ONE native Falkor command at commit time.
    """

    _is_falkor_write_plan = True

    def __init__(self, repo: GraphExecutor) -> None:
        self._repo = repo
        self.plan = FalkorWritePlan(reader=self._read)
        self._unguarded_read = False

    def _read(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return self._repo.execute(query, params=params)

    @property
    def has_staged_writes(self) -> bool:
        return bool(self.plan.steps)

    def snapshot(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        *,
        order_by: tuple[str, ...] | list[str],
    ) -> list[dict[str, Any]]:
        return self.plan.snapshot(query, params, order_by=order_by)

    def add_step(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        *,
        count_expression: str = "1",
        required: int | None = None,
    ) -> None:
        if self._unguarded_read:
            raise FalkorAtomicWriteUnsupported(
                "cannot stage writes after an unguarded read; use snapshot(query, order_by=...)"
            )
        self.plan.add_step(query, params, count_expression=count_expression, required=required)

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_: object
    ) -> object:
        if _CYPHER_WRITE_RE.search(_strip_cypher_literals_and_comments(query or "")):
            if self._unguarded_read:
                raise FalkorAtomicWriteUnsupported(
                    "cannot stage writes after an unguarded read; use snapshot(query, order_by=...)"
                )
            return self.plan.execute(query, params)
        if self.plan.steps:
            raise FalkorAtomicWriteUnsupported(
                "cannot issue a read via execute after staging writes; declare reads with "
                "snapshot(query, order_by=...) before writing"
            )
        self._unguarded_read = True
        return self._repo.execute(query, params=params)


class _DeferredWorkToken:
    """Work queued inside a composed atomic write, whose generation is assigned server-side.

    Reading it would mean inventing a generation the client never observed, so every
    attribute access fails closed instead.
    """

    __slots__ = ()

    def __getattr__(self, name: str) -> NoReturn:
        raise NotImplementedError(
            f"projection work token attribute {name!r} is unavailable: work queued inside a "
            "composed Falkor atomic write has no client-side generation. Queue through "
            "dirty_targets when the token is needed."
        )


_RETAINED_PREDICATE = """w.definition_id = $definition_id
              AND w.definition_version < $below_version
              AND w.generation > coalesce(w.applied_generation,0)
              AND w.review_definition_version = w.definition_version
              AND w.review_generation = w.generation
              AND (w.quarantine_generation IS NULL OR w.quarantine_generation <> w.generation)"""


def _require_retained_version(below_version: object) -> None:
    if not isinstance(below_version, int) or isinstance(below_version, bool) or below_version < 2:
        raise ValueError("below_version must be an integer >= 2")


_REPORT_FIELDS = (
    "installed_version", "published", "state", "migrated", "retired", "held", "concurrent", "failed", "note",
)

# One statement, shared by the standalone queue write and the composed host write, so both
# bump the generation and clear certification identically. `retained` marks work an older
# pending generation holds for version review; that work must not be requeued.
_DIRTY_TARGETS_BODY = """
            UNWIND $targets AS row
            MERGE (w:ProjectionWorkState {work_key: row.work_key})
              ON CREATE SET w.definition_id = $definition_id,
                            w.target_json = row.target_json,
                            w.generation = 0,
                            w.applied_generation = 0,
                            w.created_at = $now
            WITH w, row, coalesce(w.review_generation = w.generation
                             AND w.review_definition_version = w.definition_version
                             AND w.generation > coalesce(w.applied_generation, 0), false) AS retained
            FOREACH (item IN CASE WHEN retained THEN [] ELSE [w] END |
              SET item.target_json = CASE
                    WHEN w.definition_id = $definition_id AND w.quarantine_generation = w.generation
                    THEN row.target_json
                    ELSE w.target_json
                END,
                item.definition_version = $definition_version,
                item.generation = coalesce(item.generation, 0) + 1,
                item.target_present = $target_present,
                item.reason = $reason,
                item.dirty_at = $now,
                item.certified_definition_version = null,
                item.certified_generation = null,
                item.certified_projection_hash = null,
                item.certified_derivation_id = null,
                item.certified_receipt_key = null,
                item.certified_at = null
            )
"""

_DIRTY_TARGETS_RETURN = """
            RETURN w.work_key AS work_key,
                   w.definition_id AS definition_id,
                   w.definition_version AS definition_version,
                   w.target_json AS target_json,
                   w.generation AS generation,
                   w.target_present AS target_present,
                   w.reason AS reason,
                   retained AS retained_for_review
"""

# The composed host write cannot read rows back, so the same refusal is encoded in the step's
# row count: a retained target contributes 0 and the command's postcondition rolls it back.
_DIRTY_TARGETS_COUNT = "CASE WHEN retained THEN 0 ELSE 1 END"

# Re-check the published version inside the command rather than trusting a prior client read.
_DEFINITION_GUARD = """
            MATCH (d:ProjectionDefinitionState {definition_id: $definition_id})
            WHERE d.current_version = $definition_version
            SET d.coordination_epoch = coalesce(d.coordination_epoch, 0) + 1
"""



class FalkorProjectionLifecycleRepository:
    """Self-contained FalkorDBLite implementation of ProjectionLifecycleRepository."""

    def __init__(self, repo: GraphExecutor, *, commit_timeout_s: float | None = None) -> None:
        self._repo = repo
        self._commit_timeout_s = commit_timeout_s

    @staticmethod
    def work_key(definition_id: str, target: ProjectionTarget) -> str:
        return _work_key(_require_nonblank("definition_id", definition_id), target)

    @staticmethod
    def _lock_key(definition_id: str) -> str:
        return f"projection:{definition_id}"

    def activate(self) -> None:
        for ddl in _FALKOR_INDEX_DDL:
            try:
                self._repo.execute(ddl)
            except Exception as exc:
                if "already indexed" not in str(exc).lower():
                    raise

    def _require_current_definition(
        self, *, definition_id: str, definition_version: int, coordinate: bool = True
    ) -> None:
        query = "MATCH (d:ProjectionDefinitionState {definition_id: $definition_id}) "
        if coordinate:
            query += "SET d.coordination_epoch = coalesce(d.coordination_epoch, 0) + 1 "
        rows = self._repo.execute(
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

    def retained_work(
        self,
        *,
        definition_id: str,
        below_version: int,
        after_work_key: str = "",
        limit: int = 100,
    ) -> tuple[ProjectionWorkToken, ...]:
        """Return pending generations retained for review below ``below_version``, by work key.

        These are the exact generations ``migrate_retained_work`` and ``retire_retained_work``
        accept: still pending, marked for review at their own version, and not quarantined.
        Callers page with ``after_work_key`` (the last key of the previous page), so work a
        caller leaves pending does not hide the rest. A malformed row is quarantined, exactly
        as a scoped pending read does, and the read continues past it (#1146), so this read
        writes when it meets one; a page shorter than ``limit`` still means the retained set is
        exhausted. After more than ``max(1000, 10 * limit)`` quarantines in one call it raises,
        and a retry continues past what it quarantined.
        """

        definition_id = _require_nonblank("definition_id", definition_id)
        _require_retained_version(below_version)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be an integer >= 1")
        if not isinstance(after_work_key, str):
            raise TypeError("after_work_key must be a string")
        tokens: list[ProjectionWorkToken] = []
        quarantined = 0
        quarantine_budget = max(1_000, limit * 10)
        after = after_work_key
        while len(tokens) < limit:
            requested = limit - len(tokens)
            rows = self._repo.execute(
                f"""
                MATCH (w:ProjectionWorkState)
                WHERE {_RETAINED_PREDICATE}
                  AND w.work_key > $after_work_key
                RETURN w.work_key AS work_key,
                       w.definition_id AS definition_id,
                       w.definition_version AS definition_version,
                       w.target_json AS target_json,
                       w.generation AS generation,
                       w.target_present AS target_present,
                       w.reason AS reason
                ORDER BY w.work_key ASC
                LIMIT $limit
                """,
                {
                    "definition_id": definition_id,
                    "below_version": below_version,
                    "after_work_key": after,
                    "limit": requested,
                },
            )
            for raw in rows:
                row = dict(raw)
                work_key = row.get("work_key")
                if not isinstance(work_key, str) or not work_key:
                    raise ProjectionLifecycleCorruptionError(
                        "retained projection work has no usable work_key to quarantine"
                    )
                after = work_key
                try:
                    tokens.append(_work_token_from_row(row))
                except ProjectionLifecycleCorruptionError as exc:
                    quarantined += 1
                    self._quarantine_pending_generation({**row, "retained_for_review": True}, reason=str(exc))
            if len(rows) < requested:
                break
            if quarantined >= quarantine_budget:
                raise ProjectionLifecycleCorruptionError(
                    "projection retained scan budget exhausted; "
                    "retry after quarantined work is inspected"
                )
        return tuple(tokens)

    def retained_count(self, *, definition_id: str, below_version: int) -> int:
        """How many generations ``retained_work`` would page through, in one query.

        Parses nothing, so a malformed row that no read has quarantined yet is counted too.
        """

        definition_id = _require_nonblank("definition_id", definition_id)
        _require_retained_version(below_version)
        rows = self._repo.execute(
            f"MATCH (w:ProjectionWorkState) WHERE {_RETAINED_PREDICATE} RETURN count(w) AS retained",
            {"definition_id": definition_id, "below_version": below_version},
        )
        if len(rows) != 1:
            raise ProjectionLifecycleCorruptionError("retained count did not return exactly one row")
        return int(rows[0]["retained"])

    def quarantined_work(
        self, *, definition_id: str, after_work_key: str = "", limit: int = 100,
    ) -> tuple[dict[str, Any], ...]:
        """Quarantined, still-pending work of one definition, by work key, as stored. Read-only.

        Rows are returned raw (the target as stored, cut to 200 characters) because a
        quarantined row may not parse. ``retained`` says whether it was held for review.
        """

        definition_id = _require_nonblank("definition_id", definition_id)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be an integer >= 1")
        if not isinstance(after_work_key, str):
            raise TypeError("after_work_key must be a string")
        rows = self._repo.execute(
            """
            MATCH (w:ProjectionWorkState)
            WHERE w.definition_id = $definition_id
              AND w.generation > coalesce(w.applied_generation,0)
              AND w.quarantine_generation = w.generation
              AND w.work_key > $after_work_key
            RETURN w.work_key AS work_key,
                   w.definition_version AS definition_version,
                   w.generation AS generation,
                   coalesce(w.review_generation = w.generation
                            AND w.review_definition_version = w.definition_version, false) AS retained,
                   w.quarantine_reason AS reason,
                   toString(w.quarantined_at) AS quarantined_at,
                   left(toString(w.target_json), 200) AS target_json
            ORDER BY w.work_key ASC
            LIMIT $limit
            """,
            {"definition_id": definition_id, "after_work_key": after_work_key, "limit": limit},
        )
        return tuple(dict(row) for row in rows)

    def preparation_reports(self, *, definition_id: str | None = None) -> tuple[dict[str, Any], ...]:
        """The latest retained-work pass report each host recorded, per definition. Read-only."""

        rows = self._repo.execute(
            """
            MATCH (p:ProjectionPreparationReport)
            WHERE $definition_id IS NULL OR p.definition_id = $definition_id
            RETURN p.definition_id AS definition_id, p.host AS host,
                   p.installed_version AS installed_version, p.published AS published,
                   p.state AS state, p.migrated AS migrated, p.retired AS retired,
                   p.held AS held, p.concurrent AS concurrent, p.failed AS failed,
                   p.note AS note, toString(p.updated_at) AS updated_at
            ORDER BY definition_id, host
            """,
            {"definition_id": definition_id},
        )
        return tuple(dict(row) for row in rows)

    def retained_token(self, work_key: str) -> ProjectionWorkToken | None:
        """Return the retained generation stored under ``work_key``, or None if it is not retained.

        Retained means what ``retained_work`` returns: pending, marked for review at its own
        version, not quarantined, and older than the shared-current definition.
        """
        work_key = _require_nonblank("work_key", work_key)
        rows = self._repo.execute(
            """
            MATCH (w:ProjectionWorkState {work_key:$work_key})
            MATCH (d:ProjectionDefinitionState {definition_id:w.definition_id})
            WHERE w.definition_version < d.current_version
              AND w.generation > coalesce(w.applied_generation,0)
              AND w.review_definition_version = w.definition_version
              AND w.review_generation = w.generation
              AND (w.quarantine_generation IS NULL OR w.quarantine_generation <> w.generation)
            RETURN w.work_key AS work_key,
                   w.definition_id AS definition_id,
                   w.definition_version AS definition_version,
                   w.target_json AS target_json,
                   w.generation AS generation,
                   w.target_present AS target_present,
                   w.reason AS reason
            """,
            {"work_key": work_key},
        )
        if len(rows) > 1:
            raise ProjectionLifecycleCorruptionError("projection work identity is not unique")
        return _work_token_from_row(dict(rows[0])) if rows else None

    def definition_current_version(self, definition_id: str) -> int | None:
        """The shared-current version of one definition, or None when it is not published."""
        rows = self._repo.execute(
            "MATCH (d:ProjectionDefinitionState {definition_id:$definition_id}) "
            "RETURN d.current_version AS current_version",
            {"definition_id": definition_id},
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise ProjectionLifecycleCorruptionError("projection definition identity is not unique")
        return int(rows[0].get("current_version", 0) or 0)

    def definition_summaries(self) -> tuple[dict[str, Any], ...]:
        """Per published definition: shared-current version and pending, held and quarantined counts.

        ``pending`` is work at the shared-current version a worker can drain; ``held`` is work
        retained for review at an older version; ``quarantined`` is pending work set aside as
        corrupt. Read-only.
        """
        rows = self._repo.execute(
            """
            MATCH (d:ProjectionDefinitionState)
            OPTIONAL MATCH (w:ProjectionWorkState {definition_id:d.definition_id})
              WHERE w.generation > coalesce(w.applied_generation,0)
            WITH d, w,
                 (w IS NOT NULL AND coalesce(w.quarantine_generation = w.generation, false)) AS quarantined
            WITH d,
                 sum(CASE WHEN w IS NOT NULL AND NOT quarantined
                           AND w.definition_version = d.current_version THEN 1 ELSE 0 END) AS pending,
                 sum(CASE WHEN w IS NOT NULL AND NOT quarantined
                           AND w.definition_version < d.current_version
                           AND w.review_definition_version = w.definition_version
                           AND w.review_generation = w.generation THEN 1 ELSE 0 END) AS held,
                 sum(CASE WHEN quarantined THEN 1 ELSE 0 END) AS quarantined
            RETURN d.definition_id AS definition_id,
                   d.current_version AS current_version,
                   pending, held, quarantined
            ORDER BY definition_id
            """
        )
        return tuple(
            {
                "definition_id": str(row["definition_id"]),
                "current_version": int(row.get("current_version") or 0),
                "pending": int(row.get("pending") or 0),
                "held": int(row.get("held") or 0),
                "quarantined": int(row.get("quarantined") or 0),
            }
            for row in rows
        )

    def record_preparation_report(self, report: Mapping[str, Any], *, host: str) -> None:
        """Store one host's latest publication/retained-work report for a definition (#1154).

        One node per definition and host, read through ``preparation_reports`` and
        ``menhir projections list``. A report that is not ``done`` never overwrites a ``done``
        one at the same version, so a standby or restarted host does not erase a finished pass
        it has not redone. Reports of the definition untouched for 30 days are removed.
        """

        definition_id = _require_nonblank("definition_id", str(report.get("definition_id") or ""))
        host = _require_nonblank("host", host)
        self._repo.execute(
            """
            MERGE (p:ProjectionPreparationReport {report_key:$report_key})
            WITH p
            WHERE p.state IS NULL OR $state = 'done' OR p.state <> 'done'
               OR p.installed_version <> $installed_version
            SET p.definition_id=$definition_id, p.host=$host,
                p.installed_version=$installed_version, p.published=$published, p.state=$state,
                p.migrated=$migrated, p.retired=$retired, p.held=$held,
                p.concurrent=$concurrent, p.failed=$failed, p.note=$note, p.updated_at=$now
            WITH count(p) AS written
            MATCH (old:ProjectionPreparationReport {definition_id:$definition_id})
            WHERE old.updated_at < $cutoff
            DETACH DELETE old
            """,
            {
                "report_key": f"{definition_id}\x1f{host}",
                "definition_id": definition_id,
                "host": host,
                "now": falkor_now(),
                "cutoff": falkor_cutoff(days=30),
                **{name: report.get(name) for name in _REPORT_FIELDS},
            },
        )

    def _quarantine_pending_generation(self, row: dict[str, Any], *, reason: str) -> None:
        self._repo.execute(
            """
            MATCH (w:ProjectionWorkState {work_key: $work_key})
            WHERE w.definition_id = $definition_id
              AND w.definition_version = $version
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
                                 AND w.generation > coalesce(w.applied_generation, 0), false) AS retained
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
