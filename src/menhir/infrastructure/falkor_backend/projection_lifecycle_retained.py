"""Retained/quarantined work reads and preparation reports.

Part of FalkorProjectionLifecycleRepository; composed by menhir.infrastructure.falkor_backend.projection_lifecycle.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from menhir.domain.projection_lifecycle import (
    ProjectionLifecycleCorruptionError, ProjectionWorkToken,
)
from menhir.infrastructure.falkor_backend.clock import falkor_cutoff, falkor_now
from menhir.infrastructure.projection_lifecycle_repository_encoding import (
    _require_nonblank, _work_token_from_row,
)
from menhir.infrastructure.falkor_backend.projection_lifecycle_core import (
    _RETAINED_PREDICATE, _REPORT_FIELDS,
)
from menhir.infrastructure.falkor_backend.projection_lifecycle_tx import _require_retained_version

class ProjectionRetainedMixin:
    """Retained/quarantined work reads and preparation reports."""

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
                  AND toString(w.work_key) > $after_work_key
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
              AND toString(w.work_key) > $after_work_key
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
            WHERE toString(old.updated_at) < $cutoff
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
