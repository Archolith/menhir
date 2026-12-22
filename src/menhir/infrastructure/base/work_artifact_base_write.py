"""Artifact creation and source writing.

Part of BaseWorkArtifactRepository; composed by menhir.infrastructure.base.work_artifact_base.
"""

from __future__ import annotations

from abc import ABC
from datetime import (
    datetime,
    timezone,
)
from typing import Any
from uuid import uuid4

from menhir.domain.namespace import normalize_namespace, stamped_namespace
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.domain.todo_location import parse_code_ref
from menhir.infrastructure.paths import default_workspace_marker
from menhir.domain.work_artifact import (
    ARTIFACT_SCHEMA_VERSION,
    ArtifactSourceSpec,
    require_known_medium,
    resolve_registration,
)


class WriteMixin(ABC):
    """Artifact creation and source writing."""

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def create_artifact(
        self,
        *,
        artifact_type: str,
        title: str,
        source: ArtifactSourceSpec | None = None,
        code_refs: str | None = None,
        namespace: str | None = None,
        status: str | None = None,
        status_raw: str | None = None,
        status_unresolved_reason: str | None = None,
        document: str | None = None,
        structure_project: str | None = None,
        artifact_uuid: str | None = None,
    ) -> dict[str, Any]:
        """Create a :WorkArtifact with its embodiment and any code references.

        ``status`` defaults to the type's initial state. An explicit status is
        accepted (migration needs to land an artifact already IMPLEMENTED) but
        must be legal for the type. SUPERSEDED is refused here: only the paired
        supersession operation may create that status and its replacement edge.

        ``status_raw`` keeps whatever the document actually said, and
        ``status_unresolved_reason`` records why it could not be mapped. The
        same discipline as a declaration: an artifact sitting in its initial
        state because nobody could read its header is distinguishable from one
        that genuinely is in that state, which makes the gap findable instead of
        invisible.
        """
        # CF-48: the domain decides registration legality, matching how `can_transition` is
        # already delegated a few methods down. The repository gathers and writes; it does not rule.
        resolved_status = resolve_registration(artifact_type, status)
        title = str(ensure_scrubbed(title))
        status_raw = ensure_scrubbed(status_raw)
        status_unresolved_reason = ensure_scrubbed(status_unresolved_reason)
        code_refs = ensure_scrubbed(code_refs)

        # A caller may supply the UUID the document already declares, so a
        # clean-clone registration reuses the author's identity instead of
        # minting a second one for the same record.
        artifact_uuid = artifact_uuid or str(uuid4())
        now = datetime.now(timezone.utc).isoformat()
        safe_namespace = normalize_namespace(namespace)

        self.neo4j.execute(
            """
            CREATE (a:WorkArtifact {
                artifact_uuid:     $uuid,
                artifact_type:     $artifact_type,
                title:             $title,
                status:            $status,
                status_raw:        $status_raw,
                status_unresolved_reason: $status_unresolved_reason,
                namespace:         $namespace,
                created_at:        $now,
                updated_at:        $now,
                status_changed_at: $now,
                schema_version:    $schema_version
            })
            """,
            {
                "uuid": artifact_uuid,
                "artifact_type": artifact_type,
                "title": title,
                "status": resolved_status,
                "status_raw": status_raw,
                "status_unresolved_reason": status_unresolved_reason,
                "namespace": stamped_namespace(safe_namespace),
                "now": now,
                "schema_version": ARTIFACT_SCHEMA_VERSION,
            },
        )

        embodiment = self._write_source(artifact_uuid, source)
        locations = self._write_locations(artifact_uuid, code_refs, structure_project)

        # Ingest validates when it was given the bytes. Passing no document
        # leaves shape_status absent rather than 'conforming', so "not checked"
        # never masquerades as "checked and fine".
        shape = (
            self.record_shape(artifact_uuid, artifact_type, document)
            if document is not None
            else None
        )

        return {
            "artifact_uuid": artifact_uuid,
            "artifact_type": artifact_type,
            "title": title,
            "status": resolved_status,
            "namespace": safe_namespace,
            "created_at": now,
            "embodiment": embodiment,
            "locations": locations,
            "shape": shape.as_properties() if shape else None,
        }

    def _write_source(
        self, artifact_uuid: str, source: ArtifactSourceSpec | None
    ) -> dict[str, Any] | None:
        """Attach one embodiment. Several may be attached over time (md, pdf)."""
        if source is None:
            return None
        require_known_medium(source.medium)  # CF-48

        props = source.as_properties()
        self.neo4j.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            CREATE (a)-[:EMBODIED_IN]->(s:ArtifactSource)
            SET s += $props, s.first_seen_at = $now, s.last_seen_at = $now
            """,
            {
                "uuid": artifact_uuid,
                "props": props,
                "now": datetime.now(timezone.utc).isoformat(),
            },
        )
        return props

    def relocate_source(
        self,
        artifact_uuid: str,
        medium: str,
        locator: dict[str, str],
        version: str | None = None,
    ) -> bool:
        """Update an embodiment's locator after a rename, move, or archive.

        This is an *update*, never a new embodiment: identity and embodiment are
        unchanged, only the locator moved (`model.embodiment_invariant`). Every
        relationship pointing at the artifact survives, which is the entire
        reason identity is not the path.
        """
        props = {f"locator_{k}": v for k, v in (locator or {}).items()}
        rows = self.neo4j.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})-[:EMBODIED_IN]->(s:ArtifactSource)
            WHERE s.medium = $medium
            SET s += $props, s.last_seen_at = $now,
                s.version = coalesce($version, s.version)
            RETURN count(s) AS updated
            """,
            {
                "uuid": artifact_uuid,
                "medium": medium,
                "props": props,
                "version": version,
                "now": datetime.now(timezone.utc).isoformat(),
            },
        )
        return bool(rows and int(rows[0].get("updated", 0)) > 0)

    def _write_locations(
        self, artifact_uuid: str, code_refs: str | None, structure_project: str | None
    ) -> list[dict[str, Any]]:
        """Normalize code references the artifact discusses into :ArtifactLocation.

        Reuses ``parse_code_ref`` rather than reimplementing it -- the same
        normalizer that backs :TodoLocation, so multi-path declarations, line
        ranges, symbols and unresolvable prose all behave identically here.
        """
        if not code_refs:
            return []

        locations = parse_code_ref(
            code_refs,
            structure_project=structure_project,
            known_projects=self._known_projects(),
            workspace_marker=default_workspace_marker(),
        )
        if not locations:
            return []

        rows = [loc.as_properties() for loc in locations]
        self.neo4j.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            UNWIND $rows AS row
            CREATE (a)-[:HAS_LOCATION]->(l:ArtifactLocation)
            SET l += row
            """,
            {"uuid": artifact_uuid, "rows": rows},
        )
        return rows
