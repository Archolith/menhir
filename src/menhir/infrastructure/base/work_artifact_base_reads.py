"""Artifact reads and the backend abstract surface.

Part of BaseWorkArtifactRepository; composed by menhir.infrastructure.base.work_artifact_base.
"""

from __future__ import annotations

from abc import (
    ABC,
    abstractmethod,
)
from typing import Any

from menhir.domain.namespace import normalize_namespace
from menhir.domain.work_artifact import DEFAULT_ARTIFACT_NAMESPACE
from menhir.infrastructure.erasure_fence_cypher import (
    WITHHELD_REASON,
    episode_erasure_lookup_cypher,
    row_erasure_gate_cypher,
)
from menhir.infrastructure.withheld_memory import withhold_row

#: What an artifact fetched by uuid still says while an erase covers it: which one it is.
_WITHHELD_KEEP = frozenset({
    "artifact_uuid", "artifact_type", "status", "namespace",
    "created_at", "updated_at", "status_changed_at",
})


class ReadMixin(ABC):
    """Artifact reads and the backend abstract surface."""

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def get_artifact(
        self, artifact_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Fetch one artifact with its embodiments and locations."""
        namespaces = (
            [normalize_namespace(namespace), DEFAULT_ARTIFACT_NAMESPACE]
            if namespace
            else None
        )
        rows = self.neo4j.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            WHERE $namespaces IS NULL OR a.namespace IN $namespaces
            """ + episode_erasure_lookup_cypher("a", id_prop="artifact_uuid") + """
            WITH a, """ + WITHHELD_REASON + """ AS withheld
            OPTIONAL MATCH (a)-[:EMBODIED_IN]->(s:ArtifactSource)
            WITH a, withheld, collect(s {.*}) AS embodiments
            OPTIONAL MATCH (a)-[:HAS_LOCATION]->(l:ArtifactLocation)
            WITH a, withheld, embodiments, l ORDER BY l.ordinal ASC
            RETURN
                withheld            AS withheld,
                a.artifact_uuid     AS artifact_uuid,
                a.artifact_type     AS artifact_type,
                a.title             AS title,
                a.status            AS status,
                a.namespace         AS namespace,
                a.created_at        AS created_at,
                a.updated_at        AS updated_at,
                a.status_changed_at AS status_changed_at,
                a.status_raw        AS status_raw,
                a.status_unresolved_reason AS status_unresolved_reason,
                a.shape_status      AS shape_status,
                a.shape_violations  AS shape_violations,
                a.shape_checked_at  AS shape_checked_at,
                embodiments         AS embodiments,
                collect(l {.project, .path, .kind, .line_start, .line_end,
                           .symbol, .ordinal, .resolution_status,
                           .unresolved_reason}) AS locations
            """,
            {"uuid": artifact_uuid, "namespaces": namespaces},
        )
        return withhold_row(rows[0], _WITHHELD_KEEP) if rows else None

    def list_artifacts(
        self,
        *,
        artifact_type: str | None = None,
        status: str | None = None,
        namespace: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List artifacts, newest first, with optional type/status/silo filters.

        ``namespace`` is opt-in and follows the :Todo rule: omitted spans every
        silo, supplied narrows to that silo plus the shared default bucket, so a
        pinned client sees shared artifacts rather than nothing.
        """
        namespaces = (
            [normalize_namespace(namespace), DEFAULT_ARTIFACT_NAMESPACE]
            if namespace
            else None
        )
        return self.neo4j.execute(
            """
            MATCH (a:WorkArtifact)
            WHERE ($artifact_type IS NULL OR a.artifact_type = $artifact_type)
              AND ($status IS NULL OR a.status = $status)
              AND ($namespaces IS NULL OR a.namespace IN $namespaces)
            """ + row_erasure_gate_cypher("a", "a", id_prop="artifact_uuid") + """
            RETURN
                a.artifact_uuid AS artifact_uuid,
                a.artifact_type AS artifact_type,
                a.title         AS title,
                a.status        AS status,
                a.namespace     AS namespace,
                a.updated_at    AS updated_at,
                a.status_raw    AS status_raw,
                a.status_unresolved_reason AS status_unresolved_reason
            ORDER BY a.updated_at DESC
            LIMIT $limit
            """,
            {
                "artifact_type": artifact_type,
                "status": status,
                "namespaces": namespaces,
                "limit": max(1, min(limit, 200)),
            },
        )

    @abstractmethod
    def backfill_source_uuids(self, *, batch_size: int = 500) -> int: ...

    @abstractmethod
    def backfill_current_locator_keys(self, *, batch_size: int = 500) -> int: ...

    @abstractmethod
    def artifact_reconciliation_preflight(self) -> dict[str, Any]: ...

    @abstractmethod
    def activate_artifact_reconciliation_schema(self) -> dict[str, Any]: ...

    @abstractmethod
    def mark_artifact_source_unresolved(
        self,
        *,
        artifact_uuid: str,
        source_uuid: str,
        reason: str,
        resolved_at: str | None = None,
    ) -> dict[str, Any]: ...
