"""WorkArtifactRepository — direct Neo4j reads/writes for :WorkArtifact nodes.

Like :Todo, these bypass the Graphiti enrichment pipeline and are managed
directly via Cypher. Unlike :Todo, a :WorkArtifact is a *semantic* object: it
carries meaning and is referenced by other semantic objects.

Graph shape:
  (:WorkArtifact)-[:EMBODIED_IN]->(:ArtifactSource)     — where the doc itself lives
  (:WorkArtifact)-[:HAS_LOCATION]->(:ArtifactLocation)  — code the doc discusses

There is deliberately NO location->file edge. `(:ArtifactLocation)-[:RESOLVES_TO]->(:Entity)` was
written on every create and read by nothing -- removed in CF-143. Consumers reach files through
`:HAS_LOCATION` and match on `l.path` / `l.project`, which is what `structure_queries` already
does; that is also why it resolves todos the old edge missed.

EMBODIED_IN and HAS_LOCATION answer different questions and must never be
merged: the first is what the artifact IS, the second is what it talks about.

Both subordinates are Owned Records (`model.owned_record`): own label, never
:Entity, no namespace copy, per-record resolution, deleted with the owner.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Sequence
from uuid import uuid4

try:
    from neo4j.exceptions import ConstraintError as _Neo4jConstraintError
except ModuleNotFoundError:  # pragma: no cover - import guard
    _Neo4jConstraintError = ()  # type: ignore[assignment]

from menhir.domain.artifact_shape import ShapeReport, ShapeStatus, validate_shape
from menhir.domain.namespace import normalize_namespace
from menhir.domain.todo_location import parse_code_ref
from menhir.infrastructure.paths import default_workspace_marker
from menhir.domain.artifact_reconciliation import (
    ARTIFACT_SOURCE_SCHEMA_VERSION,
    ArtifactSourceSnapshot,
    INTEGRITY_ALGORITHM,
    ResolutionStatus,
    SourceObservation,
    VersionKind,
    WorkArtifactIdentitySnapshot,
    locator_key,
)
from menhir.domain.work_artifact import (
    ABOUT_EDGE,
    ANSWERS_QUESTION_EDGE,
    ARTIFACT_MEDIA,
    ARTIFACT_RELATIONS,
    ARTIFACT_SCHEMA_VERSION,
    ARTIFACT_TYPES,
    DEFAULT_ARTIFACT_NAMESPACE,
    NAMESPACE_COMPATIBILITY_PARAMS,
    REFERENCES_TODO_EDGE,
    SUPERSEDES_EDGE,
    SUPERSESSION_PARAMS,
    TERMINAL_ANY,
    ArtifactMedium,
    ArtifactSourceSpec,
    ArtifactStatus,
    DeclarationKind,
    DeclarationStatus,
    QuestionStatus,
    can_transition,
    legal_next_statuses,
    namespace_compatibility_cypher,
    namespaces_are_compatible,
    question_statuses_allowing,
    require_known_medium,
    resolve_registration,
    supersession_cypher,
    normalize_declarations,
    relation_is_legal,
)
from menhir.infrastructure.schema import (
    ARTIFACT_RECONCILIATION_REQUIRED_CONSTRAINTS,
    get_artifact_reconciliation_schema_queries,
)




def _safe_namespace_filter(namespace: str | None) -> str | None:
    """The READ counterpart of `_safe_namespace`.

    `_safe_namespace` is for WRITES, where an unspecified namespace must still land somewhere,
    so it substitutes the default. A read must not do that: substituting the default would turn
    "caller did not ask to be scoped" into "show only the default silo", silently hiding data
    from every existing unscoped caller. Isolation is opt-in, so absent means no filter.
    """
    value = (namespace or "").strip()
    return value or None


class WorkArtifactRepository:
    """Direct Neo4j CRUD for :WorkArtifact nodes and their owned subordinates."""

    neo4j: Any  # Neo4jRepository

    def __init__(self, neo4j: Any) -> None:
        self.neo4j = neo4j
        self._known_projects_cache: frozenset[str] | None = None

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
                "namespace": safe_namespace,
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
            RETURN sources, missing_source_uuids, missing_locator_keys,
                   duplicate_artifact_uuids, duplicate_source_uuids,
                   duplicate_raw_locators, duplicate_locator_keys,
                   duplicate_cursor_repositories
            """,
            {},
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
        )
        row = rows[0] if rows else {}
        return {key: int(row.get(key, 0) or 0) for key in keys}

    def activate_artifact_reconciliation_schema(self) -> dict[str, Any]:
        """Install reconciliation constraints and verify their indexes ONLINE."""
        queries = get_artifact_reconciliation_schema_queries()
        for query in queries:
            self.neo4j.execute(query, {})
        required = list(ARTIFACT_RECONCILIATION_REQUIRED_CONSTRAINTS)
        rows = self.neo4j.execute(
            """
            SHOW INDEXES YIELD name, state
            WHERE name IN $names AND state = 'ONLINE'
            RETURN collect(name) AS names
            """,
            {"names": required},
        )
        online = sorted(str(name) for name in (rows[0].get("names", []) if rows else []))
        missing = sorted(set(required) - set(online))
        return {
            "queries_executed": len(queries),
            "constraints_online": online,
            "constraints_missing": missing,
            "ready": not missing,
        }

    def _source_write_props(self, observation: SourceObservation) -> dict[str, Any]:
        """Observation properties, with absent legs left alone rather than nulled.

        A scan that could not reach Git still knows the raw bytes. Writing None
        over a previously known blob OID would turn "not observed this time"
        into "does not exist", which is the same class of error as treating a
        missing file as a deleted artifact.

        ``resolution_reason`` is the one exception and is written back as null.
        Observing a source resolves it, and carrying "source_not_observed" on a
        source we just read leaves a record that contradicts itself.
        """
        props = {k: v for k, v in observation.as_properties().items() if v is not None}
        props["resolution_reason"] = None
        return props

    def refresh_artifact_source(
        self,
        *,
        source_uuid: str,
        observation: SourceObservation,
        expected_integrity: str | None = None,
    ) -> dict[str, Any]:
        """Update integrity and provenance for a source that has not moved."""
        rows = self.neo4j.execute(
            """
            MATCH (a:WorkArtifact)-[:EMBODIED_IN]->(s:ArtifactSource {source_uuid: $source_uuid})
            WITH a, s,
                 ($expected IS NULL OR coalesce(s.integrity, '') = $expected) AS fresh
            FOREACH (_ IN CASE WHEN fresh THEN [1] ELSE [] END | SET s += $props)
            RETURN fresh AS fresh, a.artifact_uuid AS artifact_uuid
            """,
            {
                "source_uuid": source_uuid,
                "expected": expected_integrity,
                "props": self._source_write_props(observation),
            },
        )
        if not rows:
            return {"applied": False, "reason": "source_not_found"}
        row = rows[0]
        if not row.get("fresh"):
            return {"applied": False, "reason": "stale_expected_integrity"}
        return {
            "applied": True,
            "artifact_uuid": row.get("artifact_uuid"),
            "source_uuid": source_uuid,
        }

    def relocate_artifact_source(
        self,
        *,
        source_uuid: str,
        old_locator: dict[str, str],
        new_locator: dict[str, str],
        observation: SourceObservation,
        expected_integrity: str | None = None,
    ) -> dict[str, Any]:
        """Move one source's locator in place, preserving identity and edges.

        The destination is checked inside the same statement that changes the
        key. Checking first and writing second would leave a window in which two
        relocations both saw an empty destination -- and the uniqueness
        constraint on the key is the backstop if one still slips through.
        """
        medium = str(
            new_locator.get("medium")
            or old_locator.get("medium")
            or ArtifactMedium.MARKDOWN
        )
        repository = new_locator.get("repository") or old_locator.get("repository")
        new_key = locator_key(repository, medium, new_locator.get("path"))
        old_key = locator_key(
            old_locator.get("repository"), medium, old_locator.get("path")
        )
        props = self._source_write_props(observation)
        props["locator_repository"] = repository
        props["locator_path"] = new_locator.get("path")
        props["current_locator_key"] = new_key

        rows = self.neo4j.execute(
            """
            MATCH (a:WorkArtifact)-[:EMBODIED_IN]->(s:ArtifactSource {source_uuid: $source_uuid})
            OPTIONAL MATCH (other:ArtifactSource)
            WHERE (coalesce(other.current_locator_key,
                            coalesce(other.locator_repository, '') + '|'
                            + coalesce(other.medium, '') + '|'
                            + coalesce(other.locator_path, '')) = $new_key
                   OR (coalesce(trim(other.locator_repository), '') = ''
                       AND other.medium = $medium
                       AND other.locator_path = $new_path))
              AND coalesce(other.source_uuid, '') <> $source_uuid
            WITH a, s, count(other) AS blockers,
                 count(CASE WHEN other IS NOT NULL
                                 AND coalesce(trim(other.locator_repository), '') = ''
                            THEN 1 END) AS unscoped_blockers,
                 (coalesce(s.current_locator_key,
                           coalesce(s.locator_repository, '') + '|'
                           + coalesce(s.medium, '') + '|'
                           + coalesce(s.locator_path, '')) = $old_key
                  OR ($old_repository_unscoped
                      AND coalesce(trim(s.locator_repository), '') = ''
                      AND s.medium = $medium
                      AND s.locator_path = $old_path)) AS at_old,
                 ($expected IS NULL OR coalesce(s.integrity, '') = $expected) AS fresh
            FOREACH (_ IN CASE WHEN blockers = 0 AND at_old AND fresh THEN [1] ELSE [] END |
                SET s += $props)
            RETURN blockers AS blockers, unscoped_blockers AS unscoped_blockers,
                   at_old AS at_old, fresh AS fresh,
                   a.artifact_uuid AS artifact_uuid
            """,
            {
                "source_uuid": source_uuid,
                "new_key": new_key,
                "medium": medium,
                "new_path": new_locator.get("path"),
                "old_key": old_key,
                "old_repository_unscoped": not str(
                    old_locator.get("repository") or ""
                ).strip(),
                "old_path": old_locator.get("path"),
                "expected": expected_integrity,
                "props": props,
            },
        )
        if not rows:
            return {"applied": False, "reason": "source_not_found"}
        row = rows[0]
        if int(row.get("unscoped_blockers") or 0) > 0:
            return {"applied": False, "reason": "unscoped_source_claims_destination"}
        if int(row.get("blockers") or 0) > 0:
            return {"applied": False, "reason": "destination_already_claimed"}
        if not row.get("at_old"):
            return {"applied": False, "reason": "stale_old_locator"}
        if not row.get("fresh"):
            return {"applied": False, "reason": "stale_expected_integrity"}
        return {
            "applied": True,
            "artifact_uuid": row.get("artifact_uuid"),
            "source_uuid": source_uuid,
            "path": new_locator.get("path"),
        }

    def _source_uuid_at_locator(
        self, repository: str, medium: str, path: str
    ) -> tuple[str | None, str | None]:
        """Resolve one locator to one source UUID, or say why it could not.

        Returns ``(source_uuid, reason)``. Ambiguity is a refusal: an old path
        that identifies two sources is exactly the case where picking one does
        the most damage.
        """
        key = locator_key(repository, medium, path)
        rows = self.neo4j.execute(
            """
            MATCH (:WorkArtifact)-[:EMBODIED_IN]->(s:ArtifactSource)
            WHERE coalesce(s.current_locator_key,
                           coalesce(s.locator_repository, '') + '|' + coalesce(s.medium, '')
                           + '|' + coalesce(s.locator_path, '')) = $key
            RETURN s.source_uuid AS source_uuid
            """,
            {"key": key},
        )
        if not rows:
            return None, "locator_not_found"
        if len(rows) > 1:
            return None, "locator_is_ambiguous"
        source_uuid = rows[0].get("source_uuid")
        if not source_uuid:
            return None, "source_uuid_not_backfilled"
        return str(source_uuid), None

    def relocate_artifact_source_by_locator(
        self,
        *,
        repository: str,
        medium: str,
        old_path: str,
        new_path: str,
        observation: SourceObservation,
    ) -> dict[str, Any]:
        """Relocate by old locator, for callers with no source UUID in hand.

        The immediate hook detector knows two paths and nothing else, which is
        enough for an unambiguous move and deliberately not enough for anything
        else.
        """
        source_uuid, reason = self._source_uuid_at_locator(repository, medium, old_path)
        if source_uuid is None:
            return {"applied": False, "reason": reason}
        return self.relocate_artifact_source(
            source_uuid=source_uuid,
            old_locator={"repository": repository, "path": old_path, "medium": medium},
            new_locator={"repository": repository, "path": new_path, "medium": medium},
            observation=observation,
        )

    def refresh_artifact_source_by_locator(
        self, *, repository: str, medium: str, path: str, observation: SourceObservation
    ) -> dict[str, Any]:
        """Refresh integrity for an unmoved path. One source or nothing."""
        source_uuid, reason = self._source_uuid_at_locator(repository, medium, path)
        if source_uuid is None:
            return {"applied": False, "reason": reason}
        return self.refresh_artifact_source(
            source_uuid=source_uuid, observation=observation
        )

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

    def register_work_artifact(
        self,
        *,
        artifact_type: str,
        title: str,
        repository: str,
        path: str,
        medium: str,
        observation: SourceObservation,
        namespace: str | None = None,
        status: str | None = None,
        status_raw: str | None = None,
        status_unresolved_reason: str | None = None,
        artifact_uuid: str | None = None,
        structure_project: str | None = None,
    ) -> dict[str, Any]:
        """Create one artifact for one newly discovered source.

        Idempotent on both keys that could already identify it: a declared UUID
        already in the graph, and a locator already claimed. Re-running a
        reconcile must not mint a second identity for a document that has one.

        ``status_unresolved_reason`` is carried through to ``create_artifact``
        rather than dropped here. This is the only path reconciliation uses to
        register a document, so a reason lost at this hop is a reason that never
        reaches the graph, and every read surface is gated on it being stored.
        """
        if artifact_uuid:
            existing = self.neo4j.execute(
                "MATCH (a:WorkArtifact {artifact_uuid: $uuid}) RETURN a.artifact_uuid AS uuid",
                {"uuid": artifact_uuid},
            )
            if existing:
                return {
                    "applied": False,
                    "reason": "declared_uuid_already_registered",
                    "artifact_uuid": artifact_uuid,
                }

        key = locator_key(repository, medium, path)
        claimed = self.neo4j.execute(
            """
            MATCH (s:ArtifactSource)
            WHERE coalesce(s.current_locator_key,
                           coalesce(s.locator_repository, '') + '|'
                           + coalesce(s.medium, '') + '|'
                           + coalesce(s.locator_path, '')) = $key
               OR (coalesce(trim(s.locator_repository), '') = ''
                   AND s.medium = $medium AND s.locator_path = $path)
            RETURN count(s) AS n,
                   count(CASE WHEN coalesce(trim(s.locator_repository), '') = ''
                              THEN 1 END) AS unscoped
            """,
            {"key": key, "medium": medium, "path": path},
        )
        if claimed and int(claimed[0].get("n", 0) or 0) > 0:
            if int(claimed[0].get("unscoped", 0) or 0) > 0:
                return {
                    "applied": False,
                    "reason": "unscoped_source_claims_destination",
                }
            return {"applied": False, "reason": "destination_already_claimed"}

        created = self.create_artifact(
            artifact_type=artifact_type,
            title=title,
            source=ArtifactSourceSpec(
                medium=medium,
                locator={"repository": repository, "path": path},
                version=observation.version,
                integrity=observation.integrity,
            ),
            namespace=namespace,
            status=status,
            status_raw=status_raw,
            status_unresolved_reason=status_unresolved_reason,
            structure_project=structure_project,
            artifact_uuid=artifact_uuid,
        )
        props = self._source_write_props(observation)
        props["current_locator_key"] = key
        props["source_uuid"] = str(uuid4())
        self.neo4j.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})-[:EMBODIED_IN]->(s:ArtifactSource)
            WHERE s.locator_path = $path
            SET s += $props
            """,
            {"uuid": created["artifact_uuid"], "path": path, "props": props},
        )
        created["applied"] = True
        created["source_uuid"] = props["source_uuid"]
        return created

    def attach_artifact_source(
        self,
        *,
        artifact_uuid: str,
        expected_artifact_type: str,
        repository: str,
        path: str,
        medium: str,
        observation: SourceObservation,
    ) -> dict[str, Any]:
        """Attach the first embodiment to an existing semantic artifact.

        A temporary property write locks the artifact before source state is
        read, so concurrent attachment attempts serialize. The property is
        removed in the same transaction and never becomes committed state.
        """
        if medium not in ARTIFACT_MEDIA:
            raise ValueError(f"unknown medium: {medium!r}")

        source_uuid = str(uuid4())
        observed_at = observation.observed_at or datetime.now(timezone.utc).isoformat()
        key = locator_key(repository, medium, path)
        props = self._source_write_props(observation)
        props.update(
            {
                "source_uuid": source_uuid,
                "medium": medium,
                "locator_repository": repository,
                "locator_path": path,
                "current_locator_key": key,
                "first_seen_at": observed_at,
            }
        )
        try:
            rows = self.neo4j.execute(
                """
                MATCH (a:WorkArtifact {artifact_uuid: $artifact_uuid})
                SET a._reconcile_attach_lock = $lock_token
                WITH a
                OPTIONAL MATCH (a)-[:EMBODIED_IN]->(existing:ArtifactSource)
                WITH a, count(existing) AS source_count
                OPTIONAL MATCH (occupied:ArtifactSource)
                WHERE coalesce(occupied.current_locator_key,
                               coalesce(occupied.locator_repository, '') + '|'
                               + coalesce(occupied.medium, '') + '|'
                               + coalesce(occupied.locator_path, '')) = $key
                   OR (coalesce(trim(occupied.locator_repository), '') = ''
                       AND occupied.medium = $medium
                       AND occupied.locator_path = $path)
                WITH a, source_count, count(occupied) AS blockers,
                     count(CASE WHEN occupied IS NOT NULL
                                     AND coalesce(trim(occupied.locator_repository), '') = ''
                                THEN 1 END) AS unscoped_blockers,
                     a.artifact_type = $expected_artifact_type AS type_matches
                FOREACH (_ IN CASE WHEN source_count = 0 AND blockers = 0 AND type_matches
                                   THEN [1] ELSE [] END |
                    CREATE (a)-[:EMBODIED_IN]->(s:ArtifactSource)
                    SET s += $props
                )
                REMOVE a._reconcile_attach_lock
                WITH a, source_count, blockers, unscoped_blockers, type_matches
                OPTIONAL MATCH (a)-[:EMBODIED_IN]->(
                    created:ArtifactSource {source_uuid: $source_uuid}
                )
                RETURN a.artifact_type AS artifact_type,
                       source_count,
                       blockers,
                       unscoped_blockers,
                       type_matches,
                       count(created) = 1 AS attached
                """,
                {
                    "artifact_uuid": artifact_uuid,
                    "expected_artifact_type": expected_artifact_type,
                    "key": key,
                    "medium": medium,
                    "path": path,
                    "source_uuid": source_uuid,
                    "lock_token": str(uuid4()),
                    "props": props,
                },
            )
        except _Neo4jConstraintError:
            # The locator uniqueness constraint is the final race fence when a
            # different artifact claims the destination concurrently.
            return {"applied": False, "reason": "destination_already_claimed"}

        if not rows:
            return {"applied": False, "reason": "artifact_not_found"}
        row = rows[0]
        if not row.get("type_matches"):
            return {
                "applied": False,
                "reason": "artifact_type_changed",
                "artifact_type": row.get("artifact_type"),
            }
        if int(row.get("source_count", 0) or 0) > 0:
            return {"applied": False, "reason": "artifact_already_has_source"}
        if int(row.get("unscoped_blockers", 0) or 0) > 0:
            return {"applied": False, "reason": "unscoped_source_claims_destination"}
        if int(row.get("blockers", 0) or 0) > 0:
            return {"applied": False, "reason": "destination_already_claimed"}
        if not row.get("attached"):
            return {"applied": False, "reason": "source_attach_not_confirmed"}
        return {
            "applied": True,
            "artifact_uuid": artifact_uuid,
            "source_uuid": source_uuid,
        }

    def _known_projects(self) -> frozenset[str]:
        if self._known_projects_cache is None:
            rows = self.neo4j.execute(
                """
                MATCH (e:Entity)
                WHERE e.structure_project IS NOT NULL
                RETURN DISTINCT e.structure_project AS p
                """,
                {},
            )
            self._known_projects_cache = frozenset(
                str(r["p"]) for r in rows if r.get("p")
            )
        return self._known_projects_cache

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

    def transition_status(
        self, artifact_uuid: str, to_status: str, *, namespace: str | None = None
    ) -> dict[str, Any]:
        """Move an artifact to a new status, if the transition is legal.

        Legality is decided in the domain against the artifact's *current*
        stored status, so the check cannot be bypassed by a caller asserting
        what it thinks the current state is. Refusals report a reason rather
        than raising -- an illegal transition is a caller mistake to surface,
        not a crash.
        """
        # Scoped EXACTLY, not requested-plus-default. The read idiom elsewhere in this file
        # widens to the default namespace as a convenience; this is a lifecycle MUTATION, so a
        # caller scoped to one silo must not move an artifact in the shared bucket.
        scoped = bool((namespace or "").strip())
        ns_filter = "AND a.namespace = $namespace" if scoped else ""
        params: dict[str, Any] = {"uuid": artifact_uuid}
        if scoped:
            params["namespace"] = normalize_namespace(namespace)

        rows = self.neo4j.execute(
            f"""
            MATCH (a:WorkArtifact {{artifact_uuid: $uuid}})
            WHERE true {ns_filter}
            RETURN a.artifact_type AS artifact_type, a.status AS status,
                   a.namespace AS namespace
            """,
            params,
        )
        if not rows:
            return {"applied": False, "reason": "artifact_not_found"}

        artifact_type = rows[0].get("artifact_type")
        from_status = rows[0].get("status")
        if to_status == ArtifactStatus.SUPERSEDED:
            return {
                "applied": False,
                "reason": "supersession_requires_replacement",
                "from_status": from_status,
                "to_status": to_status,
                "artifact_type": artifact_type,
                "valid_transitions": sorted(legal_next_statuses(artifact_type, from_status)),
            }
        if not can_transition(artifact_type, from_status, to_status):
            return {
                "applied": False,
                "reason": "illegal_transition",
                "from_status": from_status,
                "to_status": to_status,
                "artifact_type": artifact_type,
                # Naming what IS legal, so a refusal does not send the caller
                # probing states one at a time.
                "valid_transitions": sorted(
                    legal_next_statuses(artifact_type, from_status)
                ),
            }

        now = datetime.now(timezone.utc).isoformat()
        # Acquiring the node's write lock precedes the CAS predicate. The revision is
        # deliberately additive: old rows need no migration, and a failed CAS may
        # increment it without changing the artifact lifecycle.
        write_params: dict[str, Any] = {
            "uuid": artifact_uuid, "to_status": to_status, "now": now,
            "from_status": from_status, "artifact_type": artifact_type,
            "observed_namespace": rows[0].get("namespace"),
        }
        if scoped:
            write_params["namespace"] = normalize_namespace(namespace)
        updated = self.neo4j.execute(
            f"""
            MATCH (a:WorkArtifact {{artifact_uuid: $uuid}})
            WHERE true {ns_filter}
            SET a.lifecycle_revision = coalesce(a.lifecycle_revision, 0) + 1
            WITH a
            WHERE a.artifact_type = $artifact_type AND a.status = $from_status
              AND coalesce(a.namespace, '') = coalesce($observed_namespace, '')
            SET a.status = $to_status, a.status_changed_at = $now, a.updated_at = $now
            RETURN count(a) AS applied
            """,
            write_params,
        )
        if not updated or int(updated[0].get("applied", 0)) == 0:
            return {
                "applied": False, "reason": "stale_transition",
                "from_status": from_status, "to_status": to_status,
                "artifact_type": artifact_type,
            }
        return {"applied": True, "from_status": from_status, "to_status": to_status}

    # ------------------------------------------------------------------
    # Declared relationships
    # ------------------------------------------------------------------

    def link_artifacts(
        self, source_uuid: str, target_uuid: str, relation: str
    ) -> dict[str, Any]:
        """Declare an artifact-to-artifact relationship.

        Never inferred. Type legality is decided against the *stored* types of
        both artifacts, so a caller cannot assert its way past the constraint.
        Refusals return a reason rather than raising -- a rejected declaration
        is a data-quality signal about the caller's input.
        """
        if relation not in ARTIFACT_RELATIONS:
            return {
                "linked": False,
                "reason": "unsupported_relation",
                "relation": relation,
            }

        rows = self.neo4j.execute(
            """
            MATCH (s:WorkArtifact {artifact_uuid: $source_uuid})
            MATCH (t:WorkArtifact {artifact_uuid: $target_uuid})
            RETURN s.artifact_type AS source_type, t.artifact_type AS target_type,
                   s.namespace AS source_ns, t.namespace AS target_ns
            """,
            {"source_uuid": source_uuid, "target_uuid": target_uuid},
        )
        if not rows:
            return {
                "linked": False,
                "reason": "artifact_not_found",
                "relation": relation,
            }

        row = rows[0]
        ok, reason = relation_is_legal(relation, row["source_type"], row["target_type"])
        if not ok:
            return {"linked": False, "reason": reason, "relation": relation}

        # CF-48: the rule lives in the domain beside `supersession_cypher`, which enforces the
        # same namespace compatibility for the one relation this method refuses.
        if not namespaces_are_compatible(row["source_ns"], row["target_ns"]):
            return {
                "linked": False,
                "reason": "namespace_incompatible",
                "relation": relation,
            }

        edge_type = ARTIFACT_RELATIONS[relation][0]
        self.neo4j.execute(
            f"""
            MATCH (s:WorkArtifact {{artifact_uuid: $source_uuid}})
            MATCH (t:WorkArtifact {{artifact_uuid: $target_uuid}})
            MERGE (s)-[:{edge_type}]->(t)
            """,
            {"source_uuid": source_uuid, "target_uuid": target_uuid},
        )
        return {"linked": True, "relation": relation, "edge_type": edge_type}

    def supersede_artifact(self, new_uuid: str, old_uuid: str) -> dict[str, Any]:
        """Supersede one artifact with another, atomically.

        One Cypher statement, for the same reason ``resolve_todo`` is: the edge
        and the status move together or neither does. Two calls would allow a
        SUPERSEDES edge pointing at an artifact still marked APPROVED, or a
        SUPERSEDED artifact with no record of what replaced it.

        This is the only path that creates SUPERSEDES; ``link_artifacts``
        refuses the relation so an edge can never imply a status change it did
        not make. Same-type only, and an already-superseded artifact is refused
        rather than re-superseded, so the recorded replacement stays the one
        that applied. A terminal replacement is refused too, which keeps
        SUPERSEDES acyclic (#678); chains must therefore be recorded oldest first.
        """
        now = datetime.now(timezone.utc).isoformat()
        first_uuid, second_uuid = sorted((new_uuid, old_uuid))
        rows = self.neo4j.execute(
            """
            MATCH (first:WorkArtifact {artifact_uuid: $first_uuid})
            SET first.lifecycle_revision = coalesce(first.lifecycle_revision, 0) + 1
            WITH first
            MATCH (second:WorkArtifact {artifact_uuid: $second_uuid})
            SET second.lifecycle_revision = coalesce(second.lifecycle_revision, 0) + 1
            WITH first, second
            WITH CASE WHEN first.artifact_uuid = $new_uuid THEN first ELSE second END AS new,
                 CASE WHEN first.artifact_uuid = $old_uuid THEN first ELSE second END AS old
            WHERE """
            + supersession_cypher()
            + f"""
            MERGE (new)-[:{SUPERSEDES_EDGE}]->(old)
            SET old.status = $superseded, old.status_changed_at = $now, old.updated_at = $now
            RETURN count(old) AS applied
            """,
            {
                "new_uuid": new_uuid,
                "old_uuid": old_uuid,
                "first_uuid": first_uuid,
                "second_uuid": second_uuid,
                # CF-48: bound by the domain's own `supersession_cypher`, from `TERMINAL_ANY`.
                **SUPERSESSION_PARAMS,
                "known_types": sorted(ARTIFACT_TYPES),
                "superseded": ArtifactStatus.SUPERSEDED,
                "default_ns": DEFAULT_ARTIFACT_NAMESPACE,
                "now": now,
            },
        )
        if rows and int(rows[0].get("applied", 0)) > 0:
            return {"applied": True, "status": ArtifactStatus.SUPERSEDED}
        # Diagnostic read after the refusal, outside the write; it only names the reason.
        replacement = self.neo4j.execute(
            "MATCH (new:WorkArtifact {artifact_uuid: $uuid}) RETURN new.status AS status",
            {"uuid": new_uuid},
        )
        if replacement and replacement[0].get("status") in TERMINAL_ANY:
            return {"applied": False, "reason": "replacement_terminal"}
        return {
            "applied": False,
            "reason": "type_mismatch_already_terminal_or_namespace_incompatible",
        }

    def link_subject(self, artifact_uuid: str, entity_uuid: str) -> dict[str, Any]:
        """Declare what an artifact is ABOUT.

        Targets an existing durable semantic :Entity rather than a bespoke
        subject label: "OAuth" already exists as one, and a second identity for
        the same concept is exactly the duplication the modeling primitives
        forbid. Structural nodes are ineligible -- a file is not a subject.
        """
        rows = self.neo4j.execute(
            f"""
            MATCH (a:WorkArtifact {{artifact_uuid: $artifact_uuid}})
            MATCH (e:Entity {{uuid: $entity_uuid}})
            WHERE e.scope = 'PERSISTENT' AND e.structure_role IS NULL
            MERGE (a)-[:{ABOUT_EDGE}]->(e)
            RETURN count(e) AS linked
            """,
            {"artifact_uuid": artifact_uuid, "entity_uuid": entity_uuid},
        )
        if rows and int(rows[0].get("linked", 0)) > 0:
            return {"linked": True, "edge_type": ABOUT_EDGE}
        return {"linked": False, "reason": "entity_ineligible_or_not_found"}

    def link_todo(self, artifact_uuid: str, todo_uuid: str) -> dict[str, Any]:
        """Declare that an artifact references an operational todo.

        Named distinctly from a generic REFERENCES because a graph accumulating
        several referent classes should not overload one edge type, and
        traversals are type-specific.
        """
        rows = self.neo4j.execute(
            f"""
            MATCH (a:WorkArtifact {{artifact_uuid: $artifact_uuid}})
            MATCH (t:Todo {{uuid: $todo_uuid}})
            WHERE {namespace_compatibility_cypher()}
            MERGE (a)-[:{REFERENCES_TODO_EDGE}]->(t)
            RETURN count(t) AS linked
            """,
            {
                "artifact_uuid": artifact_uuid,
                "todo_uuid": todo_uuid,
                # CF-48: bound by the domain's own `namespace_compatibility_cypher`.
                **NAMESPACE_COMPATIBILITY_PARAMS,
            },
        )
        if rows and int(rows[0].get("linked", 0)) > 0:
            return {"linked": True, "edge_type": REFERENCES_TODO_EDGE}
        return {"linked": False, "reason": "todo_not_found_or_namespace_incompatible"}

    def artifact_relationships(
        self, artifact_uuid: str
    ) -> dict[str, list[dict[str, Any]]]:
        """Declared relationships in both directions, plus subjects and todos."""
        edge_types = [spec[0] for spec in ARTIFACT_RELATIONS.values()] + [
            SUPERSEDES_EDGE
        ]
        outgoing = self.neo4j.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})-[r]->(t:WorkArtifact)
            WHERE type(r) IN $edge_types AND t.artifact_uuid IS NOT NULL
            RETURN type(r) AS relation, t.artifact_uuid AS target_uuid,
                   t.title AS target_title, t.artifact_type AS target_type
            """,
            {"uuid": artifact_uuid, "edge_types": edge_types},
        )
        incoming = self.neo4j.execute(
            """
            MATCH (s:WorkArtifact)-[r]->(a:WorkArtifact {artifact_uuid: $uuid})
            WHERE type(r) IN $edge_types AND s.artifact_uuid IS NOT NULL
            RETURN type(r) AS relation, s.artifact_uuid AS source_uuid,
                   s.title AS source_title, s.artifact_type AS source_type
            """,
            {"uuid": artifact_uuid, "edge_types": edge_types},
        )
        subjects = self.neo4j.execute(
            f"""
            MATCH (a:WorkArtifact {{artifact_uuid: $uuid}})-[:{ABOUT_EDGE}]->(e:Entity)
            WHERE e.uuid IS NOT NULL
            RETURN e.uuid AS entity_uuid, e.name AS name
            """,
            {"uuid": artifact_uuid},
        )
        todos = self.neo4j.execute(
            f"""
            MATCH (a:WorkArtifact {{artifact_uuid: $uuid}})-[:{REFERENCES_TODO_EDGE}]->(t:Todo)
            WHERE t.uuid IS NOT NULL
            RETURN t.uuid AS todo_uuid, t.status AS status
            """,
            {"uuid": artifact_uuid},
        )
        return {
            "outgoing": [r for r in outgoing if r.get("relation")],
            "incoming": incoming,
            "subjects": subjects,
            "todos": todos,
        }

    # ------------------------------------------------------------------
    # Open questions
    # ------------------------------------------------------------------

    def add_open_questions(
        self, artifact_uuid: str, texts: list[str]
    ) -> list[dict[str, Any]]:
        """Attach declared open questions, preserving the author's ordering.

        Every artifact in this corpus ends with an "Open Questions" list. As
        prose it is re-parsed by every reader; as owned records it answers
        "what design questions remain?" without reading markdown.

        Each question gets a uuid so it can be *addressed* -- a review must be
        able to say which question it answered. That does not promote it to a
        semantic object: it still never recalls and still dies with its artifact.
        """
        rows: list[dict[str, Any]] = []
        for ordinal, text in enumerate(t for t in texts if t and t.strip()):
            rows.append(
                {
                    "question_uuid": str(uuid4()),
                    "ordinal": ordinal,
                    "text": text.strip(),
                    "raw_segment": text,
                    "status": QuestionStatus.OPEN,
                    "schema_version": ARTIFACT_SCHEMA_VERSION,
                }
            )
        if not rows:
            return []

        self.neo4j.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            UNWIND $rows AS row
            CREATE (a)-[:HAS_OPEN_QUESTION]->(q:OpenQuestion)
            SET q += row
            """,
            {"uuid": artifact_uuid, "rows": rows},
        )
        return rows

    def answer_question(
        self, question_uuid: str, answering_artifact_uuid: str
    ) -> dict[str, Any]:
        """Mark a question answered and record what answered it, atomically.

        One statement, for the reason ``resolve_todo`` is: an answered question
        with no answering artifact is a claim without evidence, and a dangling
        ANSWERS_QUESTION edge beside a still-open question is equally wrong.

        Only an open question may be answered -- re-answering would overwrite
        which artifact actually resolved it.
        """
        now = datetime.now(timezone.utc).isoformat()
        rows = self.neo4j.execute(
            f"""
            MATCH (q:OpenQuestion {{question_uuid: $question_uuid}})
            WHERE q.status IN $answerable
            MATCH (a:WorkArtifact {{artifact_uuid: $answering_uuid}})
            MERGE (a)-[:{ANSWERS_QUESTION_EDGE}]->(q)
            SET q.status = $answered, q.answered_at = $now
            RETURN count(q) AS applied
            """,
            {
                "question_uuid": question_uuid,
                "answering_uuid": answering_artifact_uuid,
                # CF-48: which statuses may be answered is the domain's question, not this
                # statement's. The compare-and-set stays here because the guard and the edge
                # must land together; the RULE does not.
                "answerable": sorted(question_statuses_allowing(QuestionStatus.ANSWERED)),
                "answered": QuestionStatus.ANSWERED,
                "now": now,
            },
        )
        if rows and int(rows[0].get("applied", 0)) > 0:
            return {"applied": True, "status": QuestionStatus.ANSWERED}
        return {"applied": False, "reason": "question_not_open_or_artifact_missing"}

    def defer_question(self, question_uuid: str) -> dict[str, Any]:
        """Mark a question deliberately deferred.

        Needs no answering artifact: deferring is a decision, not an answer, so
        requiring evidence would be requiring evidence of a non-event.
        """
        rows = self.neo4j.execute(
            """
            MATCH (q:OpenQuestion {question_uuid: $question_uuid})
            WHERE q.status IN $deferrable
            SET q.status = $deferred, q.deferred_at = $now
            RETURN count(q) AS applied
            """,
            {
                "question_uuid": question_uuid,
                # CF-48: see `answer_question`.
                "deferrable": sorted(question_statuses_allowing(QuestionStatus.DEFERRED)),
                "deferred": QuestionStatus.DEFERRED,
                "now": datetime.now(timezone.utc).isoformat(),
            },
        )
        if rows and int(rows[0].get("applied", 0)) > 0:
            return {"applied": True, "status": QuestionStatus.DEFERRED}
        return {"applied": False, "reason": "question_not_open"}

    def open_questions(
        self,
        *,
        artifact_uuid: str | None = None,
        status: str | None = QuestionStatus.OPEN,
        namespace: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Questions across artifacts, or within one.

        Answers "what design questions remain?" and "which plans are blocked?"
        without parsing markdown. Namespace is read off the owning artifact --
        questions carry no copy of it.
        """
        namespaces = (
            [normalize_namespace(namespace), DEFAULT_ARTIFACT_NAMESPACE]
            if namespace
            else None
        )
        return self.neo4j.execute(
            """
            MATCH (a:WorkArtifact)-[:HAS_OPEN_QUESTION]->(q:OpenQuestion)
            WHERE ($artifact_uuid IS NULL OR a.artifact_uuid = $artifact_uuid)
              AND ($status IS NULL OR q.status = $status)
              AND ($namespaces IS NULL OR a.namespace IN $namespaces)
            OPTIONAL MATCH (answering:WorkArtifact)-[:ANSWERS_QUESTION]->(q)
            RETURN q.question_uuid AS question_uuid,
                   q.ordinal       AS ordinal,
                   q.text          AS text,
                   q.status        AS status,
                   a.artifact_uuid AS artifact_uuid,
                   a.title         AS artifact_title,
                   answering.artifact_uuid AS answered_by
            ORDER BY a.title ASC, q.ordinal ASC
            LIMIT $limit
            """,
            {
                "artifact_uuid": artifact_uuid,
                "status": status,
                "namespaces": namespaces,
                "limit": max(1, min(limit, 500)),
            },
        )

    # ------------------------------------------------------------------
    # Shape validation
    # ------------------------------------------------------------------

    def record_shape(
        self, artifact_uuid: str, artifact_type: str, document: str | None
    ) -> ShapeReport:
        """Validate a document against its type's shape and store the verdict.

        Called on ingest and on update, so the stored verdict always describes
        the document as it is now rather than as it was when first seen.

        A failing document is recorded, never rejected. Refusing the write
        would leave the graph unaware of a document that exists on disk, which
        is worse than knowing about it and knowing it is malformed -- the same
        reasoning that keeps an unresolved declaration instead of dropping it.
        """
        report = validate_shape(artifact_type, document)
        self.neo4j.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            SET a += $props, a.shape_checked_at = $now, a.updated_at = $now
            """,
            {
                "uuid": artifact_uuid,
                "props": report.as_properties(),
                "now": datetime.now(timezone.utc).isoformat(),
            },
        )
        return report

    def nonconforming_artifacts(
        self, *, namespace: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Artifacts whose documents failed their shape contract.

        Separated from 'never checked': an artifact with no verdict is a gap in
        coverage, not a clean bill of health, and conflating them would let
        unchecked documents pass for valid ones.
        """
        namespaces = (
            [normalize_namespace(namespace), DEFAULT_ARTIFACT_NAMESPACE]
            if namespace
            else None
        )
        return self.neo4j.execute(
            """
            MATCH (a:WorkArtifact)
            WHERE a.shape_status = $nonconforming
              AND ($namespaces IS NULL OR a.namespace IN $namespaces)
            RETURN a.artifact_uuid AS artifact_uuid, a.title AS title,
                   a.artifact_type AS artifact_type, a.namespace AS namespace,
                   a.shape_violations AS violations
            ORDER BY size(a.shape_violations) DESC
            LIMIT $limit
            """,
            {
                "nonconforming": ShapeStatus.NONCONFORMING,
                "namespaces": namespaces,
                "limit": max(1, min(limit, 500)),
            },
        )

    # ------------------------------------------------------------------
    # Declarations
    # ------------------------------------------------------------------

    def declare_from_frontmatter(
        self, artifact_uuid: str, declarations: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Record structured frontmatter declarations and try to honor them.

        The declaration is the durable record; the edge is a *consequence* of a
        successful resolution. Frontmatter names targets by human-readable name
        while identity is a uuid, so resolution can fail -- a renamed target, a
        typo, a plan not yet ingested. Every declaration is stored verbatim
        first and resolved second, so a failure leaves evidence instead of
        silently deleting a relationship the author asked for.

        Declarations only ever *add*. A target dropped from frontmatter does not
        retract an existing edge: removal is an explicit act, and a document
        losing a line should not quietly rewrite the graph. (This settles the
        design's open question 2 in the only direction that is safe to
        automate.)
        """
        references, ignored = normalize_declarations(declarations)
        if not references:
            return {"declared": 0, "ignored": ignored, "results": []}

        now = datetime.now(timezone.utc).isoformat()
        rows = [
            {
                "declaration_uuid": str(uuid4()),
                "key": ref.key,
                "kind": ref.kind,
                "raw_target": ref.raw_target,
                "ordinal": ref.ordinal,
                "declared_at": now,
                "schema_version": ARTIFACT_SCHEMA_VERSION,
            }
            for ref in references
        ]

        # MERGE on (owner, key, raw_target): re-ingesting unchanged frontmatter
        # must not accumulate duplicate declarations, and an existing record
        # keeps its uuid so anything referring to it stays valid.
        self.neo4j.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            UNWIND $rows AS row
            MERGE (a)-[:DECLARES]->(d:ArtifactDeclaration {
                key: row.key, raw_target: row.raw_target
            })
            ON CREATE SET d.declaration_uuid = row.declaration_uuid,
                          d.kind             = row.kind,
                          d.declared_at      = row.declared_at,
                          d.resolution_status = $unresolved,
                          d.unresolved_reason = 'not_yet_resolved',
                          d.schema_version   = row.schema_version
            SET d.ordinal = row.ordinal, d.last_seen_at = row.declared_at
            """,
            {
                "uuid": artifact_uuid,
                "rows": rows,
                "unresolved": DeclarationStatus.UNRESOLVED,
            },
        )

        results = self.resolve_declarations(artifact_uuid)
        return {"declared": len(rows), "ignored": ignored, "results": results}

    def resolve_declarations(self, artifact_uuid: str) -> list[dict[str, Any]]:
        """Attempt resolution for every unresolved declaration on an artifact.

        Re-runnable by design: a declaration naming a plan that had not been
        ingested yet resolves on a later pass without the author touching the
        document. Already-resolved declarations are left alone so a successful
        resolution is never re-litigated against a graph that has since changed.
        """
        pending = self.neo4j.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})-[:DECLARES]->(d:ArtifactDeclaration)
            WHERE d.resolution_status <> $resolved
            RETURN d.declaration_uuid AS declaration_uuid, d.key AS key,
                   d.kind AS kind, d.raw_target AS raw_target
            ORDER BY d.ordinal ASC
            """,
            {"uuid": artifact_uuid, "resolved": DeclarationStatus.RESOLVED},
        )

        results: list[dict[str, Any]] = []
        for row in pending:
            outcome = self._resolve_one(artifact_uuid, row)
            self._stamp_declaration(row["declaration_uuid"], outcome)
            results.append(
                {**outcome, "raw_target": row["raw_target"], "key": row["key"]}
            )
        return results

    def _resolve_one(self, artifact_uuid: str, row: dict[str, Any]) -> dict[str, Any]:
        kind = row["kind"]
        raw_target = row["raw_target"]

        if kind == DeclarationKind.SUBJECT:
            return self._resolve_subject(artifact_uuid, raw_target)
        if kind == DeclarationKind.TODO:
            return self._resolve_todo(artifact_uuid, raw_target)

        target_uuid, reason = self._match_artifact(artifact_uuid, raw_target)
        if target_uuid is None:
            return {"status": DeclarationStatus.UNRESOLVED, "reason": reason}

        if kind == DeclarationKind.SUPERSESSION:
            # Routed through supersede_artifact, never link_artifacts: the
            # document declaring "supersedes X" is the authority for X being
            # superseded, and the edge and status must move together.
            applied = self.supersede_artifact(artifact_uuid, target_uuid)
            if applied.get("applied"):
                return {
                    "status": DeclarationStatus.RESOLVED,
                    "target_uuid": target_uuid,
                }
            return {
                "status": DeclarationStatus.REJECTED,
                "reason": applied.get("reason"),
                "target_uuid": target_uuid,
            }

        linked = self.link_artifacts(artifact_uuid, target_uuid, row["key"])
        if linked.get("linked"):
            return {"status": DeclarationStatus.RESOLVED, "target_uuid": target_uuid}
        return {
            "status": DeclarationStatus.REJECTED,
            "reason": linked.get("reason"),
            "target_uuid": target_uuid,
        }

    def _match_artifact(
        self, artifact_uuid: str, raw_target: str
    ) -> tuple[str | None, str | None]:
        """Resolve a declared name to exactly one artifact uuid.

        Authors write either a title or the filename stem, so both are matched,
        case-insensitively. Ambiguity is a refusal rather than a first-match
        pick: choosing arbitrarily between two candidates would write a
        confident edge from an uncertain input, and the author is the only one
        who can say which was meant.
        """
        needle = raw_target.strip().lower()
        rows = self.neo4j.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            MATCH (t:WorkArtifact)
            WHERE t.artifact_uuid <> $uuid
              AND """
            + namespace_compatibility_cypher()
            + """
            OPTIONAL MATCH (t)-[:EMBODIED_IN]->(s:ArtifactSource)
            WITH t, collect(toLower(coalesce(s.locator_path, ''))) AS paths
            WHERE toLower(t.title) = $needle
               OR any(p IN paths WHERE p = $needle
                      OR p ENDS WITH ('/' + $needle + '.md')
                      OR p = ($needle + '.md'))
            RETURN DISTINCT t.artifact_uuid AS artifact_uuid
            LIMIT 5
            """,
            {
                "uuid": artifact_uuid,
                "needle": needle,
                "default_ns": DEFAULT_ARTIFACT_NAMESPACE,
            },
        )
        if not rows:
            return None, "target_not_found"
        if len(rows) > 1:
            return None, "ambiguous_target"
        return rows[0]["artifact_uuid"], None

    def _resolve_subject(self, artifact_uuid: str, raw_target: str) -> dict[str, Any]:
        """Resolve an ``about:`` declaration to an existing semantic entity.

        Deliberately does not mint a missing entity, despite the design allowing
        it. An :Entity created here would carry no name embedding and would be
        silently invisible to recall -- a worse outcome than an honest
        unresolved declaration, because it looks like it worked. Entity creation
        belongs to the ingest path that stamps embeddings.
        """
        needle = raw_target.strip().lower()
        rows = self.neo4j.execute(
            """
            MATCH (e:Entity)
            WHERE toLower(e.name) = $needle
              AND e.scope = 'PERSISTENT'
              AND e.structure_role IS NULL
            RETURN e.uuid AS entity_uuid
            LIMIT 5
            """,
            {"needle": needle},
        )
        if not rows:
            return {
                "status": DeclarationStatus.UNRESOLVED,
                "reason": "subject_not_found",
            }
        if len(rows) > 1:
            return {
                "status": DeclarationStatus.UNRESOLVED,
                "reason": "ambiguous_subject",
            }

        entity_uuid = rows[0]["entity_uuid"]
        linked = self.link_subject(artifact_uuid, entity_uuid)
        if linked.get("linked"):
            return {"status": DeclarationStatus.RESOLVED, "target_uuid": entity_uuid}
        return {
            "status": DeclarationStatus.REJECTED,
            "reason": linked.get("reason"),
            "target_uuid": entity_uuid,
        }

    def _resolve_todo(self, artifact_uuid: str, raw_target: str) -> dict[str, Any]:
        """Resolve a ``todos:`` declaration.

        Todos have no titles, only content, so the declared value must be a uuid
        or an unambiguous uuid prefix -- the short form that already appears in
        every todo listing. Matching on content would be inference.
        """
        needle = raw_target.strip()
        rows = self.neo4j.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            MATCH (t:Todo)
            WHERE (t.uuid = $needle OR t.uuid STARTS WITH $needle)
              AND """
            + namespace_compatibility_cypher()
            + """
            RETURN t.uuid AS todo_uuid
            LIMIT 5
            """,
            {
                "uuid": artifact_uuid,
                "needle": needle,
                "default_ns": DEFAULT_ARTIFACT_NAMESPACE,
            },
        )
        if not rows:
            return {"status": DeclarationStatus.UNRESOLVED, "reason": "todo_not_found"}
        if len(rows) > 1:
            return {"status": DeclarationStatus.UNRESOLVED, "reason": "ambiguous_todo"}

        todo_uuid = rows[0]["todo_uuid"]
        linked = self.link_todo(artifact_uuid, todo_uuid)
        if linked.get("linked"):
            return {"status": DeclarationStatus.RESOLVED, "target_uuid": todo_uuid}
        return {
            "status": DeclarationStatus.REJECTED,
            "reason": linked.get("reason"),
            "target_uuid": todo_uuid,
        }

    def _stamp_declaration(
        self, declaration_uuid: str, outcome: dict[str, Any]
    ) -> None:
        self.neo4j.execute(
            """
            MATCH (d:ArtifactDeclaration {declaration_uuid: $uuid})
            SET d.resolution_status = $status,
                d.unresolved_reason = $reason,
                d.resolved_uuid     = $target_uuid,
                d.resolved_at       = $now
            """,
            {
                "uuid": declaration_uuid,
                "status": outcome["status"],
                "reason": outcome.get("reason"),
                "target_uuid": outcome.get("target_uuid"),
                "now": datetime.now(timezone.utc).isoformat(),
            },
        )

    def declarations(self, artifact_uuid: str) -> list[dict[str, Any]]:
        """Every declaration on an artifact, resolved or not, in author order."""
        return self.neo4j.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})-[:DECLARES]->(d:ArtifactDeclaration)
            RETURN d.declaration_uuid  AS declaration_uuid,
                   d.key               AS key,
                   d.kind              AS kind,
                   d.raw_target        AS raw_target,
                   d.ordinal           AS ordinal,
                   d.resolution_status AS resolution_status,
                   d.unresolved_reason AS unresolved_reason,
                   d.resolved_uuid     AS resolved_uuid
            ORDER BY d.ordinal ASC
            """,
            {"uuid": artifact_uuid},
        )

    def delete_artifact(self, artifact_uuid: str) -> bool:
        """Hard-delete an artifact and every subordinate it owns."""
        rows = self.neo4j.execute(
            """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            OPTIONAL MATCH (a)-[:EMBODIED_IN]->(s:ArtifactSource)
            OPTIONAL MATCH (a)-[:HAS_LOCATION]->(l:ArtifactLocation)
            OPTIONAL MATCH (a)-[:HAS_OPEN_QUESTION]->(q:OpenQuestion)
            OPTIONAL MATCH (a)-[:DECLARES]->(d:ArtifactDeclaration)
            WITH a, s, l, q, d, count(a) AS found
            DETACH DELETE a, s, l, q, d
            RETURN found
            """,
            {"uuid": artifact_uuid},
        )
        return bool(rows and int(rows[0].get("found", 0)) > 0)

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
            OPTIONAL MATCH (a)-[:EMBODIED_IN]->(s:ArtifactSource)
            WITH a, collect(s {.*}) AS embodiments
            OPTIONAL MATCH (a)-[:HAS_LOCATION]->(l:ArtifactLocation)
            WITH a, embodiments, l ORDER BY l.ordinal ASC
            RETURN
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
        return rows[0] if rows else None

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
