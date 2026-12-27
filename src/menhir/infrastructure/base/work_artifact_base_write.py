"""Artifact creation and source writing.

Part of BaseWorkArtifactRepository; composed by menhir.infrastructure.base.work_artifact_base.
"""

from __future__ import annotations

from abc import ABC
from collections.abc import Callable
from dataclasses import dataclass
from datetime import (
    datetime,
    timezone,
)
from typing import Any, TypeVar
from uuid import uuid4

from menhir.domain.artifact_shape import ShapeReport, validate_shape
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
from menhir.infrastructure.erase_refusal import refusing_erased_writes
from menhir.infrastructure.erasure_fence_attempts import FenceExecutor
from menhir.infrastructure.publish_fence import NEW_TEXT, execute_copy_fenced

_T = TypeVar("_T")


@dataclass(frozen=True)
class PreparedArtifactCreate:
    """Everything one artifact create writes, settled before the write admission.

    ``work`` may re-run after a rollback: identifiers and timestamps are minted,
    text scrubbed and locations parsed before admission rather than inside it.
    """

    artifact_uuid: str
    artifact_type: str
    title: str
    status: str
    status_raw: str | None
    status_unresolved_reason: str | None
    namespace: str
    created_at: str
    source_props: dict[str, Any] | None
    source_seen_at: str | None
    location_rows: list[dict[str, Any]]
    shape_report: ShapeReport | None
    shape_checked_at: str | None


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
        prepared = self._prepare_artifact_create(
            artifact_type=artifact_type,
            title=title,
            source=source,
            code_refs=code_refs,
            namespace=namespace,
            status=status,
            status_raw=status_raw,
            status_unresolved_reason=status_unresolved_reason,
            document=document,
            structure_project=structure_project,
            artifact_uuid=artifact_uuid,
        )

        def work(tx: FenceExecutor) -> dict[str, Any]:
            return self._write_together(tx, lambda ex: self._create_artifact_body(ex, prepared))

        # ADR 0028: one erase write admission around the artifact, its embodiment,
        # its locations and its shape verdict. The fence key is the artifact's
        # normalized namespace.
        with refusing_erased_writes():
            return execute_copy_fenced(
                self.neo4j,
                prepared.namespace,
                NEW_TEXT,
                (),
                work,
            )

    def _write_together(
        self, executor: FenceExecutor, writes: Callable[[FenceExecutor], _T]
    ) -> _T:
        """Run ``writes`` on ``executor``; ``writes`` must not use any statement's result.

        A backend without rollback overrides this to send the writes as one command.
        """
        return writes(executor)

    def _prepare_artifact_create(
        self,
        *,
        artifact_type: str,
        title: str,
        source: ArtifactSourceSpec | None,
        code_refs: str | None,
        namespace: str | None,
        status: str | None,
        status_raw: str | None,
        status_unresolved_reason: str | None,
        document: str | None,
        structure_project: str | None,
        artifact_uuid: str | None,
    ) -> PreparedArtifactCreate:
        """Resolve, scrub and mint everything the admitted create will write."""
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

        source_props: dict[str, Any] | None = None
        source_seen_at: str | None = None
        if source is not None:
            require_known_medium(source.medium)  # CF-48
            source_props = source.as_properties()
            source_seen_at = datetime.now(timezone.utc).isoformat()

        # Reuses ``parse_code_ref`` rather than reimplementing it -- the same
        # normalizer that backs :TodoLocation, so multi-path declarations, line
        # ranges, symbols and unresolvable prose all behave identically here.
        location_rows: list[dict[str, Any]] = []
        if code_refs:
            location_rows = [
                loc.as_properties()
                for loc in parse_code_ref(
                    code_refs,
                    structure_project=structure_project,
                    known_projects=self._known_projects(),
                    workspace_marker=default_workspace_marker(),
                )
            ]

        # Ingest validates when it was given the bytes. Passing no document
        # leaves shape_status absent rather than 'conforming', so "not checked"
        # never masquerades as "checked and fine".
        shape_report: ShapeReport | None = None
        shape_checked_at: str | None = None
        if document is not None:
            shape_report = validate_shape(artifact_type, document)
            shape_checked_at = datetime.now(timezone.utc).isoformat()

        return PreparedArtifactCreate(
            artifact_uuid=artifact_uuid,
            artifact_type=artifact_type,
            title=title,
            status=resolved_status,
            status_raw=status_raw,
            status_unresolved_reason=status_unresolved_reason,
            namespace=safe_namespace,
            created_at=now,
            source_props=source_props,
            source_seen_at=source_seen_at,
            location_rows=location_rows,
            shape_report=shape_report,
            shape_checked_at=shape_checked_at,
        )

    def _create_artifact_body(
        self, executor: FenceExecutor, prepared: PreparedArtifactCreate
    ) -> dict[str, Any]:
        """Run every create statement through ``executor`` (the admitted transaction)."""
        executor.execute(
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
                "uuid": prepared.artifact_uuid,
                "artifact_type": prepared.artifact_type,
                "title": prepared.title,
                "status": prepared.status,
                "status_raw": prepared.status_raw,
                "status_unresolved_reason": prepared.status_unresolved_reason,
                "namespace": stamped_namespace(prepared.namespace),
                "now": prepared.created_at,
                "schema_version": ARTIFACT_SCHEMA_VERSION,
            },
        )

        embodiment = self._write_source(
            executor,
            prepared.artifact_uuid,
            prepared.source_props,
            prepared.source_seen_at,
        )
        locations = self._write_locations(
            executor, prepared.artifact_uuid, prepared.location_rows
        )

        if prepared.shape_report is not None:
            self._write_shape(
                executor,
                prepared.artifact_uuid,
                prepared.shape_report,
                prepared.shape_checked_at,
            )

        return {
            "artifact_uuid": prepared.artifact_uuid,
            "artifact_type": prepared.artifact_type,
            "title": prepared.title,
            "status": prepared.status,
            "namespace": prepared.namespace,
            "created_at": prepared.created_at,
            "embodiment": embodiment,
            "locations": locations,
            "shape": (
                prepared.shape_report.as_properties()
                if prepared.shape_report is not None
                else None
            ),
        }

    def _write_source(
        self,
        executor: FenceExecutor,
        artifact_uuid: str,
        props: dict[str, Any] | None,
        seen_at: str | None,
    ) -> dict[str, Any] | None:
        """Attach one embodiment. Several may be attached over time (md, pdf)."""
        if props is None:
            return None
        executor.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            CREATE (a)-[:EMBODIED_IN]->(s:ArtifactSource)
            SET s += $props, s.first_seen_at = $now, s.last_seen_at = $now
            """,
            {
                "uuid": artifact_uuid,
                "props": props,
                "now": seen_at,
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
        self,
        executor: FenceExecutor,
        artifact_uuid: str,
        rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Write the code references pre-normalized into :ArtifactLocation rows."""
        if not rows:
            return []
        executor.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            UNWIND $rows AS row
            CREATE (a)-[:HAS_LOCATION]->(l:ArtifactLocation)
            SET l += row
            """,
            {"uuid": artifact_uuid, "rows": rows},
        )
        return rows

    def _write_shape(
        self,
        executor: FenceExecutor,
        artifact_uuid: str,
        report: ShapeReport,
        checked_at: str | None,
    ) -> None:
        """Store a shape verdict; the same statement ``record_shape`` issues."""
        executor.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            SET a += $props, a.shape_checked_at = $now, a.updated_at = $now
            """,
            {
                "uuid": artifact_uuid,
                "props": report.as_properties(),
                "now": checked_at,
            },
        )
