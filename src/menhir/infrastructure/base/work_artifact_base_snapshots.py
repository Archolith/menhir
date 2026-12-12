"""Artifact source snapshots, identities, and reconciliation cursors.

Part of BaseWorkArtifactRepository; composed by menhir.infrastructure.base.work_artifact_base.
"""

from __future__ import annotations

from abc import ABC
from typing import (
    Any,
    Sequence,
)
from uuid import uuid4

from menhir.domain.artifact_reconciliation import (
    ArtifactSourceSnapshot,
    ResolutionStatus,
    WorkArtifactIdentitySnapshot,
)
from menhir.domain.work_artifact import ArtifactMedium
from menhir.infrastructure.base.work_artifact_base_core import _safe_namespace_filter


class SnapshotMixin(ABC):
    """Artifact source snapshots, identities, and reconciliation cursors."""

    # ------------------------------------------------------------------
    # Source reconciliation (v2)
    #
    # Every write here is conditional on the state the audit read: the source
    # UUID, the old locator, and the integrity that was current when the plan
    # was computed. A stale action is refused rather than applied over newer
    # state -- an approved ledger must not be able to overwrite a change that
    # happened after it was approved.
    # ------------------------------------------------------------------

    def list_artifact_source_snapshots(
        self, *, repository: str | None = None, namespace: str | None = None
    ) -> list[ArtifactSourceSnapshot]:
        """Every embodiment as the graph holds it, for the read-only audit.

        ``namespace`` is opt-in: ``None``/empty does not filter. A repository is NOT a tenancy
        boundary -- `a.namespace` is -- so two silos holding artifacts for the same repository
        were previously visible to each other through this read.
        """
        rows = self.neo4j.execute(
            """
            MATCH (a:WorkArtifact)-[:EMBODIED_IN]->(s:ArtifactSource)
            WHERE ($repository IS NULL OR s.locator_repository = $repository)
              AND ($namespace IS NULL OR a.namespace = $namespace)
            RETURN a.artifact_uuid       AS artifact_uuid,
                   a.artifact_type       AS artifact_type,
                   a.title               AS title,
                   a.status              AS status,
                   s.source_uuid         AS source_uuid,
                   s.medium              AS medium,
                   s.locator_repository  AS repository,
                   s.locator_path        AS path,
                   s.integrity           AS integrity,
                   s.version             AS version,
                   s.version_kind        AS version_kind,
                   s.corpus_lane         AS corpus_lane,
                   s.resolution_status   AS resolution_status,
                   s.schema_version      AS schema_version,
                   toString(s.last_reconciled_at) AS last_reconciled_at
            ORDER BY s.locator_path, a.artifact_uuid
            """,
            {"repository": repository, "namespace": _safe_namespace_filter(namespace)},
        )
        return [
            ArtifactSourceSnapshot(
                artifact_uuid=row.get("artifact_uuid"),
                medium=row.get("medium") or ArtifactMedium.MARKDOWN,
                source_uuid=row.get("source_uuid"),
                artifact_type=row.get("artifact_type"),
                repository=row.get("repository"),
                path=row.get("path"),
                integrity=row.get("integrity"),
                version=row.get("version"),
                version_kind=row.get("version_kind"),
                lane=row.get("corpus_lane"),
                resolution_status=row.get("resolution_status")
                or ResolutionStatus.RESOLVED,
                title=row.get("title"),
                status=row.get("status"),
                schema_version=row.get("schema_version"),
                last_reconciled_at=row.get("last_reconciled_at"),
            )
            for row in rows
            if row.get("artifact_uuid")
        ]

    def list_unscoped_artifact_source_snapshots(
        self, *, paths: Sequence[str], artifact_uuids: Sequence[str],
        namespace: str | None = None,
    ) -> list[ArtifactSourceSnapshot]:
        """Relevant legacy sources whose repository locator was never recorded."""
        if not paths and not artifact_uuids:
            return []
        rows = self.neo4j.execute(
            """
            MATCH (a:WorkArtifact)-[:EMBODIED_IN]->(s:ArtifactSource)
            WHERE coalesce(trim(s.locator_repository), '') = ''
              AND (s.locator_path IN $paths OR a.artifact_uuid IN $artifact_uuids)
              AND ($namespace IS NULL OR a.namespace = $namespace)
            RETURN a.artifact_uuid       AS artifact_uuid,
                   a.artifact_type       AS artifact_type,
                   a.title               AS title,
                   a.status              AS status,
                   s.source_uuid         AS source_uuid,
                   s.medium              AS medium,
                   s.locator_repository  AS repository,
                   s.locator_path        AS path,
                   s.integrity           AS integrity,
                   s.version             AS version,
                   s.version_kind        AS version_kind,
                   s.corpus_lane         AS corpus_lane,
                   s.resolution_status   AS resolution_status,
                   s.schema_version      AS schema_version
            ORDER BY s.locator_path, a.artifact_uuid
            """,
            {
                "paths": sorted(set(paths)),
                "artifact_uuids": sorted(set(artifact_uuids)),
                "namespace": _safe_namespace_filter(namespace),
            },
        )
        return [
            ArtifactSourceSnapshot(
                artifact_uuid=row["artifact_uuid"],
                medium=row.get("medium") or ArtifactMedium.MARKDOWN,
                source_uuid=row.get("source_uuid"),
                artifact_type=row.get("artifact_type"),
                repository=row.get("repository"),
                path=row.get("path"),
                integrity=row.get("integrity"),
                version=row.get("version"),
                version_kind=row.get("version_kind"),
                lane=row.get("corpus_lane"),
                resolution_status=(
                    row.get("resolution_status") or ResolutionStatus.RESOLVED
                ),
                title=row.get("title"),
                status=row.get("status"),
                schema_version=row.get("schema_version"),
            )
            for row in rows
            if row.get("artifact_uuid")
        ]

    def get_artifact_reconciliation_cursor(self, *, repository: str) -> str | None:
        """Return the last commit cleanly reconciled for one repository."""
        rows = self.neo4j.execute(
            """
            MATCH (c:ArtifactReconciliationCursor {repository: $repository})
            RETURN c.commit AS commit
            """,
            {"repository": repository},
        )
        return rows[0].get("commit") if rows else None

    def list_work_artifact_identities(
        self, *, artifact_uuids: Sequence[str], namespace: str | None = None
    ) -> list[WorkArtifactIdentitySnapshot]:
        """Identity state for declared UUIDs, including artifacts with no source.

        The UUIDs come from files in the caller's own worktree, but a UUID is not proof of
        ownership -- a declared UUID that resolves to another silo's artifact would otherwise
        return that artifact's title and status.
        """
        if not artifact_uuids:
            return []
        rows = self.neo4j.execute(
            """
            UNWIND $artifact_uuids AS artifact_uuid
            MATCH (a:WorkArtifact {artifact_uuid: artifact_uuid})
            WHERE $namespace IS NULL OR a.namespace = $namespace
            OPTIONAL MATCH (a)-[:EMBODIED_IN]->(s:ArtifactSource)
            RETURN a.artifact_uuid AS artifact_uuid,
                   a.artifact_type AS artifact_type,
                   a.title AS title,
                   a.status AS status,
                   count(s) AS source_count
            ORDER BY a.artifact_uuid
            """,
            {
                "artifact_uuids": sorted(set(artifact_uuids)),
                "namespace": _safe_namespace_filter(namespace),
            },
        )
        return [
            WorkArtifactIdentitySnapshot(
                artifact_uuid=row["artifact_uuid"],
                artifact_type=row.get("artifact_type"),
                title=row.get("title"),
                status=row.get("status"),
                source_count=int(row.get("source_count", 0) or 0),
            )
            for row in rows
            if row.get("artifact_uuid")
        ]

    def advance_artifact_reconciliation_cursor(
        self,
        *,
        repository: str,
        expected_commit: str | None,
        observed_commit: str,
        observed_at: str,
    ) -> dict[str, Any]:
        """Compare-and-set a repository cursor after a clean reconciliation.

        The conditional CREATE/SET is one Cypher statement. A missing cursor is
        created only when the caller also observed it missing; an existing
        cursor moves only when its commit still equals the audit premise.
        """
        params = {
            "repository": repository,
            "expected_commit": expected_commit,
            "observed_commit": observed_commit,
            "observed_at": observed_at,
        }
        if expected_commit is None:
            # MERGE plus a private token makes first creation atomic under the
            # repository uniqueness constraint. A concurrent loser sees the
            # winner's token/commit and reports advanced=false.
            params["cas_token"] = str(uuid4())
            rows = self.neo4j.execute(
                """
                MERGE (c:ArtifactReconciliationCursor {repository: $repository})
                ON CREATE SET c.commit = $observed_commit,
                              c.created_at = $observed_at,
                              c.updated_at = $observed_at,
                              c._cas_token = $cas_token
                WITH c, c._cas_token = $cas_token AS advanced
                FOREACH (_ IN CASE WHEN advanced THEN [1] ELSE [] END |
                    REMOVE c._cas_token
                )
                RETURN advanced, c.commit AS current_commit
                """,
                params,
            )
        else:
            rows = self.neo4j.execute(
                """
                MATCH (c:ArtifactReconciliationCursor {
                    repository: $repository,
                    commit: $expected_commit
                })
                SET c.commit = $observed_commit,
                    c.updated_at = $observed_at
                RETURN true AS advanced, c.commit AS current_commit
                """,
                params,
            )
        if not rows:
            return {"advanced": False, "current_commit": None}
        return {
            "advanced": bool(rows[0].get("advanced")),
            "current_commit": rows[0].get("current_commit"),
        }
