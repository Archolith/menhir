"""Pending-work reads, fenced commits, and freshness assessment for the projection lifecycle repository.

Mixin of :class:`menhir.infrastructure.projection_lifecycle_repository.ProjectionLifecycleRepository`;
moved verbatim from that module, which still defines and re-exports the composed class.
"""

from __future__ import annotations

import logging
from typing import Any

from menhir.domain.projection import ProjectionTarget
from menhir.domain.projection_lifecycle import (
    ProjectionFreshnessAssessment,
    ProjectionFreshnessCertificate,
    ProjectionLifecycleCorruptionError,
    ProjectionWorkAlreadyCompletedError,
    ProjectionWorkToken,
    StaleProjectionWorkError,
)
from menhir.infrastructure.neo4j import Neo4jTransaction
from menhir.infrastructure.projection_lifecycle_repository_encoding import (
    MaterializationCallback,
    _receipt_key,
    _require_nonblank,
    _target_from_json,
    _target_json,
    _work_key,
    _work_token_from_row,
)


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


class _ProjectionLifecycleReadsMixin:
    """Pending queue reads, atomic fence/materialize/receipt/certify commits, freshness."""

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
        rows = self._neo4j.execute(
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
            rows = self._neo4j.execute(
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
        rows = self._neo4j.execute(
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

        reasons: list[str] = []
        if applied_generation != work_generation:
            reasons.append("pending_generation")
        if certified_version != current_version:
            reasons.append("definition_version_not_certified")
        if certified_generation != work_generation:
            reasons.append("generation_not_certified")
        if certified_hash != current_projection_hash:
            reasons.append("projection_hash_not_certified")
        if not derivation_id:
            reasons.append("derivation_not_certified")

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
