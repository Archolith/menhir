"""Self-contained FalkorDBLite implementation of ProjectionLifecycleRepository."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from typing import Any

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
from menhir.infrastructure.falkor_backend.clock import falkor_now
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
    """Read-only transaction-shaped adapter for FalkorProjectionLifecycleRepository.commit().

    FalkorDBLite does not support multi-statement rollback transactions. Allowing arbitrary
    materializer writes before receipt certification would leave uncertified partial writes if
    the callback or certification failed. Fail closed before executing any mutating clause.
    """

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        if _CYPHER_WRITE_RE.search(_strip_cypher_literals_and_comments(query or "")):
            raise NotImplementedError(
                "FalkorProjectionLifecycleRepository.commit() cannot execute arbitrary "
                "mutating Cypher atomically; use a single-statement native command"
            )
        return self._repo.execute(query, params=params)


class FalkorProjectionLifecycleRepository:
    """Self-contained FalkorDBLite implementation of ProjectionLifecycleRepository."""

    def __init__(self, repo: Any, *, commit_timeout_s: float | None = None) -> None:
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
        self, *, definition_id: str, definition_version: int
    ) -> None:
        rows = self._repo.execute(
            """
            MATCH (d:ProjectionDefinitionState {definition_id: $definition_id})
            SET d.coordination_epoch = coalesce(d.coordination_epoch, 0) + 1
            RETURN d.current_version AS current_version
            """,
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
        tx_or_repo: Any,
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
        derivation_id = _require_nonblank("derivation_id", derivation_id)
        with self._repo.fence_locks.hold(self._lock_key(token.definition_id)):
            self._require_current_definition(
                definition_id=token.definition_id, definition_version=token.definition_version
            )
            rows = self._repo.execute(
                """
                MATCH (w:ProjectionWorkState {work_key: $work_key})
                SET w.coordination_epoch = coalesce(w.coordination_epoch, 0) + 1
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
            persisted = _work_token_from_row(dict(rows[0]))
            if (
                persisted.generation != token.generation
                or persisted.target_present != token.target_present
            ):
                raise StaleProjectionWorkError(
                    "projection work token no longer names the current generation/state"
                )
            applied_generation = int(rows[0].get("applied_generation", 0) or 0)
            if applied_generation == token.generation:
                raise ProjectionWorkAlreadyCompletedError(
                    "projection work generation is already completed"
                )
            tx = FalkorTxAdapter(self._repo)
            projection_hash = _require_nonblank(
                "materialized projection_hash", materialize(tx, token)
            )
            receipt_key = _receipt_key(token.work_key, token.generation)
            now = falkor_now()
            certified = self._repo.execute(
                """
                MATCH (w:ProjectionWorkState {work_key: $work_key})
                WHERE w.definition_id = $definition_id
                  AND w.definition_version = $definition_version
                  AND w.generation = $generation
                  AND coalesce(w.applied_generation, 0) < $generation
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
                WITH w, r
                SET w.applied_generation = $generation,
                    w.applied_definition_version = $definition_version,
                    w.applied_projection_hash = $projection_hash,
                    w.certified_definition_version = $definition_version,
                    w.certified_generation = $generation,
                    w.certified_projection_hash = $projection_hash,
                    w.certified_derivation_id = $derivation_id,
                    w.certified_receipt_key = $receipt_key,
                    w.completed_at = $now,
                    w.certified_at = $now
                RETURN w.certified_projection_hash AS projection_hash,
                       w.certified_derivation_id AS derivation_id
                """,
                {
                    "work_key": token.work_key,
                    "definition_id": token.definition_id,
                    "definition_version": token.definition_version,
                    "target_json": _target_json(token.target),
                    "target_present": token.target_present,
                    "generation": token.generation,
                    "derivation_id": derivation_id,
                    "projection_hash": projection_hash,
                    "receipt_key": receipt_key,
                    "now": now,
                },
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
        tx: Any,
        definition: ProjectionDefinition,
        target: ProjectionTarget,
        *,
        reason: str,
    ) -> ProjectionWorkToken:
        _ = (tx, definition, target, reason)
        raise NotImplementedError(
            "FalkorProjectionLifecycleRepository.dirty_target_in_transaction requires "
            "multi-statement transactions unsupported by FalkorDBLite"
        )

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

    def migrate_retained_work(
        self,
        definition: ProjectionDefinition,
        token: ProjectionWorkToken,
        *,
        reason: str,
    ) -> ProjectionWorkToken:
        return self._resolve_retained_work(definition, token, reason=reason, retire=False)

    def retire_retained_work(
        self,
        definition: ProjectionDefinition,
        token: ProjectionWorkToken,
        *,
        reason: str,
    ) -> ProjectionWorkToken:
        return self._resolve_retained_work(definition, token, reason=reason, retire=True)

    def _resolve_retained_work(
        self,
        definition: ProjectionDefinition,
        token: ProjectionWorkToken,
        *,
        reason: str,
        retire: bool,
    ) -> ProjectionWorkToken:
        if not isinstance(definition, ProjectionDefinition):
            raise TypeError("definition must be a ProjectionDefinition")
        if not isinstance(token, ProjectionWorkToken):
            raise TypeError("token must be a ProjectionWorkToken")
        if (
            token.definition_id != definition.definition_id
            or token.definition_version >= definition.version
        ):
            raise ValueError(
                "token must name an older generation of the same projection definition"
            )
        reason = _require_nonblank("reason", reason)
        expected_target_json = _target_json(token.target)
        next_target_present = token.target_present and not retire
        with self._repo.fence_locks.hold(self._lock_key(definition.definition_id)):
            self._require_current_definition(
                definition_id=definition.definition_id,
                definition_version=definition.version,
            )
            # Single atomic statement: verify the exact retained generation and target
            # identity BEFORE removing the review marker and advancing the generation.
            rows = self._repo.execute(
                """
                MATCH (w:ProjectionWorkState {work_key: $work_key})
                SET w.coordination_epoch = coalesce(w.coordination_epoch, 0) + 1
                WITH w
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
                    "new_version": definition.version,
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
