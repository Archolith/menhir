"""Pending-work reads, fenced commits, and freshness assessment for the projection lifecycle repository.

Mixin of :class:`menhir.infrastructure.projection_lifecycle_repository.ProjectionLifecycleRepository`;
moved verbatim from that module, which still defines and re-exports the composed class.
"""

from __future__ import annotations

import logging
from typing import Any

from menhir.domain.projection_lifecycle import (
    ProjectionFreshnessCertificate,
    ProjectionLifecycleCorruptionError,
    ProjectionWorkAlreadyCompletedError,
    ProjectionWorkToken,
    StaleProjectionWorkError,
)
from menhir.infrastructure.graph_tx_types import GraphExecutor
from menhir.infrastructure.neo4j import Neo4jTransaction
from menhir.infrastructure.projection_lifecycle_repository_encoding import (
    MaterializationCallback,
    _receipt_key,
    _require_nonblank,
    _target_json,
    _work_token_from_row,
)
from menhir.infrastructure.projection_queue_reads import ProjectionQueueReads

logger = logging.getLogger(__name__)

#: Pending generations retained for review below ``$below_version``, not quarantined.
_RETAINED_PREDICATE = """w.definition_id = $definition_id
              AND w.definition_version < $below_version
              AND w.generation > coalesce(w.applied_generation,0)
              AND w.review_definition_version = w.definition_version
              AND w.review_generation = w.generation
              AND (w.quarantine_generation IS NULL OR w.quarantine_generation <> w.generation)"""


def _require_retained_version(below_version: object) -> None:
    if not isinstance(below_version, int) or isinstance(below_version, bool) or below_version < 2:
        raise ValueError("below_version must be an integer >= 2")


class _ProjectionLifecycleReadsMixin(ProjectionQueueReads):
    """Pending queue reads, atomic fence/materialize/receipt/certify commits, freshness."""

    @property
    def _projection_reader(self) -> GraphExecutor:
        return self._neo4j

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
            rows = self._neo4j.execute(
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
        rows = self._neo4j.execute(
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
        rows = self._neo4j.execute(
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

        rows = self._neo4j.execute(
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
        rows = self._neo4j.execute(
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
        rows = self._neo4j.execute(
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
        rows = self._neo4j.execute(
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

    def _quarantine_pending_generation(self, row: dict[str, Any], *, reason: str) -> None:
        """Quarantine only if the bad row is *still* the exact generation read.

        The coordination-epoch write acquires the row lock BEFORE the CAS
        predicates are evaluated, so a concurrent re-dirty cannot be hidden.
        Publication may retain a generation without changing its identity. Honor
        a new review hold if the scan did not see it when validating the row.
        """
        params = {
            "work_key": row["work_key"],
            "definition_id": row["definition_id"],
            "definition_version": row.get("definition_version"),
            "generation": row.get("generation"),
            "target_json": row.get("target_json"),
            "retained_when_read": row.get("retained_for_review") is True,
            "reason": reason[:500],
        }

        def quarantine(tx: Neo4jTransaction) -> bool:
            updated = tx.execute(
                """
                MATCH (w:ProjectionWorkState {work_key:$work_key})
                SET w.coordination_epoch=coalesce(w.coordination_epoch,0)+1
                WITH w
                WHERE w.definition_id=$definition_id
                  AND (w.definition_version=$definition_version
                       OR (w.definition_version IS NULL AND $definition_version IS NULL)
                       OR (w.definition_version IS :: FLOAT NOT NULL
                           AND $definition_version IS :: FLOAT NOT NULL
                           AND toString(w.definition_version) = 'NaN'
                           AND toString($definition_version) = 'NaN'))
                  AND w.generation=$generation
                  AND (w.target_json=$target_json
                       OR (w.target_json IS NULL AND $target_json IS NULL))
                  AND w.generation > coalesce(w.applied_generation,0)
                  AND ($retained_when_read OR NOT coalesce(w.review_generation=w.generation
                                      AND w.review_definition_version=w.definition_version, false))
                SET w.quarantine_generation=$generation,
                    w.quarantine_definition_version=$definition_version,
                    w.quarantine_reason=$reason,
                    w.quarantined_at=datetime()
                RETURN w.work_key AS work_key
                """,
                params,
            )
            return len(updated) == 1

        if self._neo4j.execute_write(quarantine):
            logger.warning(
                "Quarantined corrupt projection work %s for definition %s: %s",
                row["work_key"], row["definition_id"], reason,
            )
        else:
            logger.warning(
                "Skipped quarantine of changed projection work %s; "
                "a newer generation may be eligible on the next scan",
                row["work_key"],
            )

    def quarantined_pending_count(self, *, definition_id: str | None = None) -> int:
        """Operational count of currently quarantined, still-dirty work."""
        if definition_id is not None:
            definition_id = _require_nonblank("definition_id", definition_id)
        rows = self._neo4j.execute(
            """
            MATCH (w:ProjectionWorkState)
            WHERE w.generation > coalesce(w.applied_generation,0)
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

    def commit(
        self,
        token: ProjectionWorkToken,
        *,
        derivation_id: str,
        materialize: MaterializationCallback,
        timeout_s: float | None = None,
    ) -> ProjectionFreshnessCertificate:
        """Fence, materialize, receipt, and certify one work generation atomically.

        ``materialize`` must use only the supplied transaction adapter and must return a non-blank
        hash of the exact persisted state it installed. For a retirement, adapters should hash their
        canonical retired/absent state rather than returning ``None``. If any fence check fails, the
        callback is not invoked; if certification fails after the callback, the whole transaction
        rolls back, including the materialization.
        ``timeout_s`` optionally bounds the whole transaction; materializers with statement budgets
        require an equal or narrower transaction bound. Generic callbacks retain the existing default.
        """

        if not isinstance(token, ProjectionWorkToken):
            raise TypeError("token must be a ProjectionWorkToken")
        derivation_id = _require_nonblank("derivation_id", derivation_id)
        if not callable(materialize):
            raise TypeError("materialize must be callable")

        def work(tx: Neo4jTransaction) -> ProjectionFreshnessCertificate:
            self._require_current_definition(
                tx,
                definition_id=token.definition_id,
                definition_version=token.definition_version,
            )
            rows = tx.execute(
                """
                MATCH (w:ProjectionWorkState {work_key:$work_key})
                SET w.coordination_epoch=coalesce(w.coordination_epoch,0)+1
                RETURN w.work_key AS work_key,
                       w.definition_id AS definition_id,
                       w.definition_version AS definition_version,
                       w.target_json AS target_json,
                       w.generation AS generation,
                       coalesce(w.applied_generation,0) AS applied_generation,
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
            persisted = _work_token_from_row(dict(rows[0]))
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
            applied_generation = int(rows[0].get("applied_generation", 0) or 0)
            if (
                rows[0].get("quarantine_generation") == token.generation
                and rows[0].get("quarantine_definition_version") == token.definition_version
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

            projection_hash = materialize(tx, token)
            projection_hash = _require_nonblank("materialized projection_hash", projection_hash)
            receipt_key = _receipt_key(token.work_key, token.generation)

            certified = tx.execute(
                """
                MATCH (w:ProjectionWorkState {work_key:$work_key})
                WHERE w.definition_id=$definition_id
                  AND w.definition_version=$definition_version
                  AND w.generation=$generation
                  AND coalesce(w.applied_generation,0) < $generation
                MERGE (r:ProjectionDerivationReceipt {receipt_key:$receipt_key})
                  ON CREATE SET r.work_key=$work_key,
                                r.definition_id=$definition_id,
                                r.definition_version=$definition_version,
                                r.target_json=$target_json,
                                r.target_present=$target_present,
                                r.generation=$generation,
                                r.derivation_id=$derivation_id,
                                r.projection_hash=$projection_hash,
                                r.created_at=datetime()
                WITH w, r
                WHERE r.work_key=$work_key
                  AND r.definition_id=$definition_id
                  AND r.definition_version=$definition_version
                  AND r.target_json=$target_json
                  AND r.target_present=$target_present
                  AND r.generation=$generation
                  AND r.derivation_id=$derivation_id
                  AND r.projection_hash=$projection_hash
                SET w.applied_generation=$generation,
                    w.applied_definition_version=$definition_version,
                    w.applied_projection_hash=$projection_hash,
                    w.certified_definition_version=$definition_version,
                    w.certified_generation=$generation,
                    w.certified_projection_hash=$projection_hash,
                    w.certified_derivation_id=$derivation_id,
                    w.certified_receipt_key=$receipt_key,
                    w.completed_at=datetime(),
                    w.certified_at=datetime()
                RETURN w.certified_projection_hash AS projection_hash,
                       w.certified_derivation_id AS derivation_id,
                       w.certified_generation AS certified_generation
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

        effective_timeout = timeout_s if timeout_s is not None else self._commit_timeout_s
        if effective_timeout is not None:
            return self._neo4j.execute_write(work, timeout_s=effective_timeout)
        return self._neo4j.execute_write(work)
