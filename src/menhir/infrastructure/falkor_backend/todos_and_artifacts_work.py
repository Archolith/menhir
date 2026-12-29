"""Falkor work-artifact repository.

Part of menhir.infrastructure.falkor_backend.todos_and_artifacts; re-exported by that facade.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any, TypeVar
from uuid import uuid4
from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.domain.artifact_reconciliation import (
    ARTIFACT_SOURCE_SCHEMA_VERSION,
    INTEGRITY_ALGORITHM,
    ResolutionStatus,
    VersionKind,
    locator_key,
)
from menhir.domain.work_artifact import ArtifactMedium
from menhir.infrastructure.base.work_artifact_base import BaseWorkArtifactRepository
from menhir.infrastructure.erasure_fence_attempts import FenceExecutor
from menhir.infrastructure.falkor_atomic import FalkorWritePlan, compose_atomic_write
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.falkor_backend.todos_and_artifacts_core import (
    RESOLUTION_RESOLVED, RESOLUTION_UNRESOLVED, _ARTIFACT_RECONCILIATION_CONSTRAINTS,
)

_T = TypeVar("_T")


@graph_operations("work_artifacts")
class FalkorWorkArtifactRepository(BaseWorkArtifactRepository):
    """Self-contained FalkorDBLite implementation of WorkArtifact reconciliation storage."""

    def __init__(self, repo: Any) -> None:
        super().__init__(repo)
        self._repo = repo

    def _write_together(
        self, executor: FenceExecutor, writes: Callable[[FenceExecutor], _T]
    ) -> _T:
        """Send the callback's blind writes as ONE native command: FalkorDB cannot roll back.

        Each ``execute`` on the plan only stages a step. Nothing is dispatched when nothing
        is staged, and the callback's own value is returned, never the command's rows.
        """
        plan = FalkorWritePlan()
        result = writes(plan)
        if not plan.steps:
            return result
        query, params = compose_atomic_write(plan.steps)
        executor.execute(query, params)
        return result

    def _is_constraint_error(self, exc: BaseException) -> bool:
        if type(exc).__name__ != "ResponseError":
            return False
        msg = str(exc).lower()
        return "unique" in msg or "constraint" in msg or "already exists" in msg

    def _artifact_constraint_names_online(self) -> set[str]:
        """Canonical names whose UNIQUE tuple Falkor reports OPERATIONAL right now."""
        rows = self._repo.execute("CALL db.constraints()", {})
        online: set[str] = set()
        for name, (label, properties) in _ARTIFACT_RECONCILIATION_CONSTRAINTS.items():
            if any(
                row.get("type") == "UNIQUE"
                and row.get("entitytype") == "NODE"
                and row.get("label") == label
                and set(row.get("properties", [])) == set(properties)
                and row.get("status") == "OPERATIONAL"
                for row in rows or []
            ):
                online.add(name)
        return online

    def _install_missing_artifact_constraints(
        self, missing_tuples: list[tuple[str, tuple[str, ...]]]
    ) -> int:
        """Create the missing UNIQUE constraints natively; 0 when no client is reachable.

        A store without a reachable Falkor client (e.g. a stub) installs nothing and
        the caller honestly reports those constraints missing. Install failures on a
        reachable client propagate.
        """
        if not missing_tuples:
            return 0
        get_db = getattr(self._repo, "_get_db", None)
        client = None
        if callable(get_db):
            try:
                client = get_db().client
            except Exception:  # noqa: BLE001 - reported honestly as not-ready by the caller
                client = None
        if client is None:
            return 0
        installed = 0
        for label, properties in missing_tuples:
            client.execute_command(
                "GRAPH.CONSTRAINT",
                "CREATE",
                self._repo.database,
                "UNIQUE",
                "NODE",
                label,
                "PROPERTIES",
                len(properties),
                *properties,
            )
            installed += 1
        return installed

    def activate_artifact_reconciliation_schema(self) -> dict[str, Any]:
        """Install reconciliation constraints and verify them by introspection (#1256).

        Readiness is earned, not assumed: plain indexes do not enforce uniqueness, so
        after creating the supporting indexes this installs any missing UNIQUE
        constraints (native ``GRAPH.CONSTRAINT CREATE``, the same mechanism
        ``bootstrap_phase_one`` uses) and then re-inspects ``CALL db.constraints()``.
        A store that cannot report a tuple OPERATIONAL is reported missing, and
        ``ready`` stays False -- the service gate in ``prepare_sources`` depends on it.
        """
        ddl = (
            "CREATE INDEX FOR (a:WorkArtifact) ON (a.artifact_uuid)",
            "CREATE INDEX FOR (s:ArtifactSource) ON (s.source_uuid)",
            "CREATE INDEX FOR (s:ArtifactSource) ON (s.current_locator_key)",
            "CREATE INDEX FOR (c:ArtifactReconciliationCursor) ON (c.repository)",
        )
        executed = 0
        for stmt in ddl:
            try:
                self._repo.execute(stmt, {})
                executed += 1
            except Exception as exc:
                if "already indexed" not in str(exc).lower():
                    raise
        required = set(_ARTIFACT_RECONCILIATION_CONSTRAINTS)
        online = self._artifact_constraint_names_online()
        missing_tuples = [
            _ARTIFACT_RECONCILIATION_CONSTRAINTS[name]
            for name in sorted(required - online)
        ]
        installed_count = self._install_missing_artifact_constraints(missing_tuples)
        executed += installed_count
        installed = installed_count > 0
        if installed:
            # Constraints become OPERATIONAL asynchronously; poll briefly like the
            # phase-one bootstrap does, then report whatever introspection shows.
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                online = self._artifact_constraint_names_online()
                if required <= online:
                    break
                time.sleep(0.02)
        else:
            online = self._artifact_constraint_names_online()
        missing = sorted(required - online)
        return {
            "queries_executed": executed,
            "constraints_online": sorted(online),
            "constraints_missing": missing,
            "ready": not missing,
        }

    def backfill_source_uuids(self, *, batch_size: int = 200) -> int:
        updated = 0
        while True:
            rows = self._repo.execute(
                """
                MATCH (s:ArtifactSource)
                WHERE s.source_uuid IS NULL
                RETURN toString(id(s)) AS node_id
                LIMIT $limit
                """,
                {"limit": int(batch_size)},
            )
            if not rows:
                break
            updates = [{"node_id": int(r["node_id"]), "uid": str(uuid4())} for r in rows]
            self._repo.execute(
                """
                UNWIND $updates AS u
                MATCH (s:ArtifactSource)
                WHERE id(s) = u.node_id AND s.source_uuid IS NULL
                SET s.source_uuid = u.uid
                """,
                {"updates": updates},
            )
            updated += len(updates)
        return updated

    def backfill_current_locator_keys(self, *, batch_size: int = 200) -> int:
        """Port of the Neo4j backfill (#1256): one predicate, one atomic SET per row.

        Selects every legacy leg -- pre-v2 schema, unstamped resolution, a ``version``
        without ``version_kind``, an ``integrity`` without ``integrity_algorithm``, or a
        resolved source without a locator key -- and stamps all v2 fields together, so a
        resumed run re-selects only unstamped rows and recomputes the same deterministic
        domain ``locator_key``. An unresolved source's key is cleared, never stamped.
        """
        updated = 0
        while True:
            rows = self._repo.execute(
                """
                MATCH (s:ArtifactSource)
                WHERE coalesce(s.schema_version, 1) < $schema_version
                   OR s.resolution_status IS NULL
                   OR (s.version IS NOT NULL AND s.version_kind IS NULL)
                   OR (s.integrity IS NOT NULL AND s.integrity_algorithm IS NULL)
                   OR (
                        coalesce(s.resolution_status, $resolved) = $resolved
                        AND s.current_locator_key IS NULL
                   )
                RETURN toString(id(s)) AS node_id,
                       s.locator_repository AS repository,
                       s.medium AS medium,
                       s.locator_path AS path,
                       s.version AS version,
                       s.version_kind AS version_kind,
                       s.resolution_status AS resolution_status
                LIMIT $limit
                """,
                {
                    "limit": int(batch_size),
                    "schema_version": ARTIFACT_SOURCE_SCHEMA_VERSION,
                    "resolved": ResolutionStatus.RESOLVED,
                },
            )
            if not rows:
                break
            updates = []
            for r in rows:
                resolution_status = r.get("resolution_status") or ResolutionStatus.RESOLVED
                version_kind = r.get("version_kind")
                if version_kind is None and r.get("version"):
                    version_kind = VersionKind.LEGACY_COMMIT_SHA
                updates.append(
                    {
                        "node_id": int(r["node_id"]),
                        "key": (
                            None
                            if resolution_status == ResolutionStatus.UNRESOLVED
                            else locator_key(
                                r.get("repository"),
                                r.get("medium") or ArtifactMedium.MARKDOWN,
                                r.get("path"),
                            )
                        ),
                        "version_kind": version_kind,
                    }
                )
            self._repo.execute(
                """
                UNWIND $updates AS u
                MATCH (s:ArtifactSource)
                WHERE id(s) = u.node_id
                SET s.current_locator_key = u.key,
                    s.version_kind = coalesce(s.version_kind, u.version_kind),
                    s.resolution_status = coalesce(s.resolution_status, $resolved),
                    s.integrity_algorithm = CASE
                        WHEN s.integrity IS NULL THEN s.integrity_algorithm
                        ELSE coalesce(s.integrity_algorithm, $integrity_algorithm)
                    END,
                    s.schema_version = $schema_version
                """,
                {
                    "updates": updates,
                    "resolved": ResolutionStatus.RESOLVED,
                    "integrity_algorithm": INTEGRITY_ALGORITHM,
                    "schema_version": ARTIFACT_SOURCE_SCHEMA_VERSION,
                },
            )
            updated += len(updates)
        return updated

    def artifact_reconciliation_preflight(self) -> dict[str, int]:
        raw_locator = (
            "("
            + " + ".join([
                "trim(coalesce(toString(s.locator_repository), ''))", "'|'",
                "coalesce(toString(s.medium), 'markdown')", "'|'",
                "trim(coalesce(toString(s.locator_path), ''))",
            ])
            + ")"
        )
        rows = self._repo.execute(
            """
            CALL { MATCH (s:ArtifactSource) RETURN count(s) AS sources }
            CALL {
                MATCH (s:ArtifactSource) WHERE s.source_uuid IS NULL
                RETURN count(s) AS missing_source_uuids
            }
            CALL {
                MATCH (s:ArtifactSource)
                WHERE s.current_locator_key IS NULL
                  AND coalesce(s.resolution_status, 'resolved') <> 'unresolved'
                RETURN count(s) AS missing_locator_keys
            }
            CALL {
                MATCH (a:WorkArtifact) WHERE a.artifact_uuid IS NOT NULL
                WITH a.artifact_uuid AS value, count(*) AS n WHERE n > 1
                RETURN count(*) AS duplicate_artifact_uuids
            }
            CALL {
                MATCH (s:ArtifactSource) WHERE s.source_uuid IS NOT NULL
                WITH s.source_uuid AS value, count(*) AS n WHERE n > 1
                RETURN count(*) AS duplicate_source_uuids
            }
            CALL {
                MATCH (s:ArtifactSource)
                WHERE coalesce(s.resolution_status, 'resolved') <> 'unresolved'
                WITH __RAW_LOCATOR__ AS value,
                     count(*) AS n
                WHERE n > 1
                RETURN count(*) AS duplicate_raw_locators
            }
            CALL {
                MATCH (s:ArtifactSource) WHERE s.current_locator_key IS NOT NULL
                WITH s.current_locator_key AS value, count(*) AS n WHERE n > 1
                RETURN count(*) AS duplicate_locator_keys
            }
            CALL {
                MATCH (c:ArtifactReconciliationCursor)
                WITH c.repository AS value, count(*) AS n WHERE n > 1
                RETURN count(*) AS duplicate_cursor_repositories
            }
            CALL {
                MATCH (s:ArtifactSource)
                WHERE coalesce(s.schema_version, 1) < $schema_version
                RETURN count(s) AS stale_schema_versions
            }
            CALL {
                MATCH (s:ArtifactSource)
                WHERE s.version IS NOT NULL AND s.version_kind IS NULL
                RETURN count(s) AS missing_version_kinds
            }
            CALL {
                MATCH (s:ArtifactSource)
                WHERE s.integrity IS NOT NULL AND s.integrity_algorithm IS NULL
                RETURN count(s) AS missing_integrity_algorithms
            }
            RETURN sources, missing_source_uuids, missing_locator_keys,
                   duplicate_artifact_uuids, duplicate_source_uuids,
                   duplicate_raw_locators, duplicate_locator_keys,
                   duplicate_cursor_repositories, stale_schema_versions,
                   missing_version_kinds, missing_integrity_algorithms
            """.replace("__RAW_LOCATOR__", raw_locator),
            {"schema_version": ARTIFACT_SOURCE_SCHEMA_VERSION},
        )
        keys = (
            "sources",
            "missing_source_uuids",
            "missing_locator_keys",
            "duplicate_artifact_uuids",
            "duplicate_source_uuids",
            "duplicate_raw_locators",
            "duplicate_locator_keys",
            "duplicate_cursor_repositories",
            "stale_schema_versions",
            "missing_version_kinds",
            "missing_integrity_algorithms",
        )
        row = rows[0] if rows else {}
        return {key: int(row.get(key, 0) or 0) for key in keys}

    def mark_artifact_source_unresolved(
        self,
        *,
        source_uuid: str,
        reason: str,
        expected_artifact_uuid: str | None = None,
        expected_locator: Any | None = None,
        expected_repository: str | None = None,
        expected_medium: str | None = None,
        expected_path: str | None = None,
        expected_integrity: str | None = None,
        expected_last_reconciled_at: str | None = None,
        observed_commit: str | None = None,
    ) -> dict[str, Any]:
        if expected_locator is not None:
            expected_repository = expected_locator.get("repository") or ""
            expected_medium = expected_locator.get("medium") or "markdown"
            expected_path = expected_locator.get("path")
        expected_repository = expected_repository or ""
        expected_medium = expected_medium or "markdown"
        rows = self._repo.execute(
            """
            MATCH (a:WorkArtifact)-[:EMBODIED_IN]->(s:ArtifactSource {source_uuid: $source_uuid})
            SET s._reconcile_unresolved_lock = $lock_token
            WITH a, s,
                 (a.artifact_uuid = $expected_artifact_uuid
                  AND coalesce(s.locator_repository, '') = $expected_repository
                  AND coalesce(s.medium, $default_medium) = $expected_medium
                  AND (s.locator_path = $expected_path
                       OR (s.locator_path IS NULL AND $expected_path IS NULL))
                  AND (s.integrity = $expected_integrity
                       OR (s.integrity IS NULL AND $expected_integrity IS NULL))
                  AND (toString(s.last_reconciled_at) = $expected_last_reconciled_at
                       OR (s.last_reconciled_at IS NULL AND $expected_last_reconciled_at IS NULL))
                  AND coalesce(s.resolution_status, '') IN ['', $resolved]) AS fresh
            FOREACH (_ IN CASE WHEN fresh THEN [1] ELSE [] END |
                SET s.resolution_status = $unresolved,
                    s.resolution_reason = $reason,
                    s.observed_commit = coalesce($observed_commit, s.observed_commit),
                    s.last_reconciled_at = $now,
                    s.schema_version = $schema_version
            )
            REMOVE s._reconcile_unresolved_lock
            RETURN a.artifact_uuid AS artifact_uuid, fresh
            """,
            {
                "source_uuid": source_uuid,
                "lock_token": str(uuid4()),
                "expected_artifact_uuid": expected_artifact_uuid,
                "expected_repository": expected_repository,
                "expected_medium": expected_medium,
                "default_medium": "markdown",
                "expected_path": expected_path,
                "expected_integrity": expected_integrity,
                "expected_last_reconciled_at": expected_last_reconciled_at,
                "resolved": RESOLUTION_RESOLVED,
                "unresolved": RESOLUTION_UNRESOLVED,
                "reason": reason,
                "observed_commit": observed_commit,
                "now": falkor_now(),
                "schema_version": ARTIFACT_SOURCE_SCHEMA_VERSION,
            },
        )
        if not rows:
            return {"applied": False, "reason": "source_not_found"}
        if not rows[0].get("fresh"):
            return {"applied": False, "reason": "stale_source_snapshot"}
        return {"applied": True, "artifact_uuid": rows[0].get("artifact_uuid")}
