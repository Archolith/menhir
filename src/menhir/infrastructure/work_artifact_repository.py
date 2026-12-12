"""WorkArtifactRepository — Neo4j implementation for :WorkArtifact nodes."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

try:
    from neo4j.exceptions import ConstraintError as _Neo4jConstraintError
except ModuleNotFoundError:  # pragma: no cover - import guard
    _Neo4jConstraintError = ()  # type: ignore[assignment]

from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.domain.artifact_reconciliation import (
    ARTIFACT_SOURCE_SCHEMA_VERSION,
    INTEGRITY_ALGORITHM,
    ResolutionStatus,
    VersionKind,
    locator_key,
)
from menhir.domain.work_artifact import ArtifactMedium
from menhir.infrastructure.base.work_artifact_base import (
    BaseWorkArtifactRepository,
    _safe_namespace_filter,
)
from menhir.infrastructure.schema import (
    ARTIFACT_RECONCILIATION_REQUIRED_CONSTRAINTS,
    get_artifact_reconciliation_schema_queries,
)

__all__ = ["WorkArtifactRepository", "_safe_namespace_filter"]


@graph_operations("work_artifacts")
class WorkArtifactRepository(BaseWorkArtifactRepository):
    """Direct Neo4j CRUD for :WorkArtifact nodes and their owned subordinates."""

    _CONSTRAINT_ERRORS = (
        (_Neo4jConstraintError,)
        if isinstance(_Neo4jConstraintError, type)
        else ()
    )

    def backfill_source_uuids(self) -> int:
        """Give every existing embodiment a stable handle.

        Addressability for an Owned Record, not semantic identity: a source
        still carries no meaning alone and still dies with its artifact. It has
        to exist before a uniqueness constraint can be created, and before a
        write can be conditioned on "this exact source and no other".
        """
        rows = self.neo4j.execute(
            """
            MATCH (s:ArtifactSource)
            WHERE s.source_uuid IS NULL
            RETURN elementId(s) AS eid
            """,
            {},
        )
        stamped = 0
        for row in rows:
            self.neo4j.execute(
                """
                MATCH (s:ArtifactSource) WHERE elementId(s) = $eid
                SET s.source_uuid = coalesce(s.source_uuid, $uuid)
                """,
                {"eid": row["eid"], "uuid": str(uuid4())},
            )
            stamped += 1
        return stamped

    def backfill_current_locator_keys(self) -> int:
        """Materialize the normalized locator key on every existing source.

        Also retypes the v1 ``version`` leg: a forty-character value written by
        the old migration is a commit SHA, and labelling it as such is the only
        way a later reader can tell it apart from a blob OID. The value is not
        reinterpreted, only described.
        """
        rows = self.neo4j.execute(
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
            RETURN elementId(s)         AS eid,
                   s.locator_repository AS repository,
                   s.medium             AS medium,
                   s.locator_path       AS path,
                   s.version            AS version,
                   s.version_kind       AS version_kind,
                   s.resolution_status  AS resolution_status
            """,
            {
                "schema_version": ARTIFACT_SOURCE_SCHEMA_VERSION,
                "resolved": ResolutionStatus.RESOLVED,
            },
        )
        updated = 0
        for row in rows:
            resolution_status = (
                row.get("resolution_status") or ResolutionStatus.RESOLVED
            )
            key = (
                None
                if resolution_status == ResolutionStatus.UNRESOLVED
                else locator_key(
                    row.get("repository"),
                    row.get("medium") or ArtifactMedium.MARKDOWN,
                    row.get("path"),
                )
            )
            version_kind = row.get("version_kind")
            if version_kind is None and row.get("version"):
                version_kind = VersionKind.LEGACY_COMMIT_SHA
            self.neo4j.execute(
                """
                MATCH (s:ArtifactSource) WHERE elementId(s) = $eid
                SET s.current_locator_key = $key,
                    s.version_kind = coalesce(s.version_kind, $version_kind),
                    s.resolution_status = coalesce(s.resolution_status, $resolved),
                    s.integrity_algorithm = CASE
                        WHEN s.integrity IS NULL THEN s.integrity_algorithm
                        ELSE coalesce(s.integrity_algorithm, $integrity_algorithm)
                    END,
                    s.schema_version = $schema_version
                """,
                {
                    "eid": row["eid"],
                    "key": key,
                    "version_kind": version_kind,
                    "resolved": ResolutionStatus.RESOLVED,
                    "integrity_algorithm": INTEGRITY_ALGORITHM,
                    "schema_version": ARTIFACT_SOURCE_SCHEMA_VERSION,
                },
            )
            updated += 1
        return updated

    def artifact_reconciliation_preflight(self) -> dict[str, int]:
        """Count the graph-wide source-v2 migration surface and blockers."""
        rows = self.neo4j.execute(
            """
            CALL () { MATCH (s:ArtifactSource) RETURN count(s) AS sources }
            CALL () {
                MATCH (s:ArtifactSource) WHERE s.source_uuid IS NULL
                RETURN count(s) AS missing_source_uuids
            }
            CALL () {
                MATCH (s:ArtifactSource)
                WHERE s.current_locator_key IS NULL
                  AND coalesce(s.resolution_status, 'resolved') <> 'unresolved'
                RETURN count(s) AS missing_locator_keys
            }
            CALL () {
                MATCH (a:WorkArtifact) WHERE a.artifact_uuid IS NOT NULL
                WITH a.artifact_uuid AS value, count(*) AS n WHERE n > 1
                RETURN count(*) AS duplicate_artifact_uuids
            }
            CALL () {
                MATCH (s:ArtifactSource) WHERE s.source_uuid IS NOT NULL
                WITH s.source_uuid AS value, count(*) AS n WHERE n > 1
                RETURN count(*) AS duplicate_source_uuids
            }
            CALL () {
                MATCH (s:ArtifactSource)
                WHERE coalesce(s.resolution_status, 'resolved') <> 'unresolved'
                WITH trim(coalesce(s.locator_repository, '')) + '|' +
                     coalesce(s.medium, 'markdown') + '|' +
                     trim(coalesce(s.locator_path, '')) AS value,
                     count(*) AS n
                WHERE n > 1
                RETURN count(*) AS duplicate_raw_locators
            }
            CALL () {
                MATCH (s:ArtifactSource) WHERE s.current_locator_key IS NOT NULL
                WITH s.current_locator_key AS value, count(*) AS n WHERE n > 1
                RETURN count(*) AS duplicate_locator_keys
            }
            CALL () {
                MATCH (c:ArtifactReconciliationCursor)
                WITH c.repository AS value, count(*) AS n WHERE n > 1
                RETURN count(*) AS duplicate_cursor_repositories
            }
            CALL () {
                MATCH (s:ArtifactSource)
                WHERE coalesce(s.schema_version, 1) < $schema_version
                RETURN count(s) AS stale_schema_versions
            }
            CALL () {
                MATCH (s:ArtifactSource)
                WHERE s.version IS NOT NULL AND s.version_kind IS NULL
                RETURN count(s) AS missing_version_kinds
            }
            CALL () {
                MATCH (s:ArtifactSource)
                WHERE s.integrity IS NOT NULL AND s.integrity_algorithm IS NULL
                RETURN count(s) AS missing_integrity_algorithms
            }
            RETURN sources, missing_source_uuids, missing_locator_keys,
                   duplicate_artifact_uuids, duplicate_source_uuids,
                   duplicate_raw_locators, duplicate_locator_keys,
                   duplicate_cursor_repositories, stale_schema_versions,
                   missing_version_kinds, missing_integrity_algorithms
            """,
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

    def activate_artifact_reconciliation_schema(self) -> dict[str, Any]:
        """Install reconciliation constraints and verify them ONLINE (#1256).

        Readiness requires both halves by *constraint name*: the backing index ONLINE
        and the constraint itself present in ``SHOW CONSTRAINTS``. An index alone does
        not enforce uniqueness -- a same-named plain index would otherwise report
        ready while duplicates pass silently.
        """
        queries = get_artifact_reconciliation_schema_queries()
        for query in queries:
            self.neo4j.execute(query, {})
        required = list(ARTIFACT_RECONCILIATION_REQUIRED_CONSTRAINTS)
        index_rows = self.neo4j.execute(
            """
            SHOW INDEXES YIELD name, state
            WHERE name IN $names AND state = 'ONLINE'
            RETURN collect(name) AS names
            """,
            {"names": required},
        )
        constraint_rows = self.neo4j.execute(
            """
            SHOW CONSTRAINTS YIELD name
            WHERE name IN $names
            RETURN collect(name) AS names
            """,
            {"names": required},
        )
        online_indexes = {
            str(name) for name in (index_rows[0].get("names", []) if index_rows else [])
        }
        present_constraints = {
            str(name)
            for name in (constraint_rows[0].get("names", []) if constraint_rows else [])
        }
        online = sorted(online_indexes & present_constraints)
        missing = sorted(set(required) - set(online))
        return {
            "queries_executed": len(queries),
            "constraints_online": online,
            "constraints_missing": missing,
            "ready": not missing,
        }

    def mark_artifact_source_unresolved(
        self,
        *,
        source_uuid: str,
        reason: str,
        expected_artifact_uuid: str | None,
        expected_locator: Mapping[str, str | None],
        expected_integrity: str | None,
        expected_last_reconciled_at: str | None,
        observed_commit: str | None = None,
    ) -> dict[str, Any]:
        """Mark a missing source after verifying the state observed during the audit."""

        rows = self.neo4j.execute(
            """
            MATCH (a:WorkArtifact)-[:EMBODIED_IN]->(s:ArtifactSource {source_uuid: $source_uuid})
            // Lock the source before reading the audit premises. The temporary
            // property is removed in this transaction.
            SET s._reconcile_unresolved_lock = $lock_token
            WITH a, s,
                 (a.artifact_uuid = $expected_artifact_uuid
                  AND EXISTS { MATCH (a)-[:EMBODIED_IN]->(s) }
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
                "reason": reason,
                "observed_commit": observed_commit,
                "unresolved": ResolutionStatus.UNRESOLVED,
                "resolved": ResolutionStatus.RESOLVED,
                "now": datetime.now(timezone.utc).isoformat(),
                "schema_version": ARTIFACT_SOURCE_SCHEMA_VERSION,
                "lock_token": str(uuid4()),
                "expected_artifact_uuid": expected_artifact_uuid,
                "expected_repository": expected_locator.get("repository") or "",
                "expected_path": expected_locator.get("path"),
                "expected_medium": expected_locator.get("medium") or ArtifactMedium.MARKDOWN,
                "default_medium": ArtifactMedium.MARKDOWN,
                "expected_integrity": expected_integrity,
                "expected_last_reconciled_at": expected_last_reconciled_at,
            },
        )
        if not rows:
            return {"applied": False, "reason": "source_not_found"}
        if not rows[0].get("fresh"):
            return {"applied": False, "reason": "stale_source_snapshot"}
        return {"applied": True, "artifact_uuid": rows[0].get("artifact_uuid")}
