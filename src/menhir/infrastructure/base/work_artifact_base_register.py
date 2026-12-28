"""Artifact registration, source attachment, and status transitions.

Part of BaseWorkArtifactRepository; composed by menhir.infrastructure.base.work_artifact_base.
"""

from __future__ import annotations

from abc import ABC
from collections.abc import Callable
from datetime import (
    datetime,
    timezone,
)
from typing import Any, TypeVar
from uuid import uuid4

from menhir.domain.artifact_reconciliation import (
    SourceObservation,
    locator_key,
)
from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.namespace import normalize_namespace
from menhir.domain.work_artifact import (
    ARTIFACT_MEDIA,
    ArtifactSourceSpec,
    ArtifactStatus,
    can_transition,
    legal_next_statuses,
)
from menhir.infrastructure.base.work_artifact_base_write import PreparedArtifactCreate
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
from menhir.infrastructure.erase_refusal import refusing_erased_writes
from menhir.infrastructure.erasure_fence_attempts import FenceExecutor
from menhir.infrastructure.publish_fence import NEW_TEXT, execute_copy_fenced

_T = TypeVar("_T")


class RegisterMixin(ABC):
    """Artifact registration, source attachment, and status transitions."""

    @property
    def _dialect(self) -> CypherDialect:
        return dialect_for(self.neo4j)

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
        key = locator_key(repository, medium, path)
        fence_key = normalize_namespace(namespace)
        # Minted and prepared before admission: the admitted body may run again after a
        # rollback, so it must not mint a fresh source identity or timestamp on each run.
        props: dict[str, Any] | None = None
        prepared: PreparedArtifactCreate | None = None
        preparation_error: Exception | None = None
        try:
            props = self._source_write_props(observation)
            props["current_locator_key"] = key
            props["source_uuid"] = str(uuid4())
            prepared = self._prepare_artifact_create(
                artifact_type=artifact_type,
                title=title,
                source=ArtifactSourceSpec(
                    medium=medium,
                    locator={"repository": repository, "path": path},
                    version=observation.version,
                    integrity=observation.integrity,
                ),
                code_refs=None,
                namespace=namespace,
                status=status,
                status_raw=status_raw,
                status_unresolved_reason=status_unresolved_reason,
                document=None,
                structure_project=structure_project,
                artifact_uuid=artifact_uuid,
            )
        except Exception as exc:
            preparation_error = exc

        def work(tx: FenceExecutor) -> dict[str, Any]:
            return self._register_body(
                tx,
                artifact_uuid=artifact_uuid,
                key=key,
                medium=medium,
                path=path,
                props=props,
                prepared=prepared,
                preparation_error=preparation_error,
            )

        # ADR 0028: one erase write admission for both idempotency lookups, the artifact and
        # its embodiment/locations, and the source observation write. The fence key is the
        # artifact's normalized namespace. The create body, not the public create_artifact,
        # runs inside: a nested admission would re-enter the non-reentrant Falkor fence lock.
        with refusing_erased_writes():
            return execute_copy_fenced(
                self.neo4j,
                fence_key,
                NEW_TEXT,
                (),
                work,
            )

    def _register_body(
        self,
        tx: FenceExecutor,
        *,
        artifact_uuid: str | None,
        key: str,
        medium: str,
        path: str,
        props: dict[str, Any] | None,
        prepared: PreparedArtifactCreate | None,
        preparation_error: Exception | None,
    ) -> dict[str, Any]:
        """The admitted body of ``register_work_artifact``: lookups, create and source write."""
        if artifact_uuid:
            existing = tx.execute(
                "MATCH (a:WorkArtifact {artifact_uuid: $uuid}) RETURN a.artifact_uuid AS uuid",
                {"uuid": artifact_uuid},
            )
            if existing:
                return {
                    "applied": False,
                    "reason": "declared_uuid_already_registered",
                    "artifact_uuid": artifact_uuid,
                }

        locator = self._dialect.join_text([
            "coalesce(toString(s.locator_repository), '')", "'|'",
            "coalesce(toString(s.medium), '')", "'|'",
            "coalesce(toString(s.locator_path), '')",
        ])
        claimed = tx.execute(
            """
            MATCH (s:ArtifactSource)
            WHERE coalesce(s.current_locator_key,
                           __LOCATOR__) = $key
               OR (coalesce(trim(s.locator_repository), '') = ''
                   AND s.medium = $medium AND s.locator_path = $path)
            RETURN count(s) AS n,
                   count(CASE WHEN coalesce(trim(s.locator_repository), '') = ''
                              THEN 1 END) AS unscoped
            """.replace("__LOCATOR__", locator),
            {"key": key, "medium": medium, "path": path},
        )
        if claimed and int(claimed[0].get("n", 0) or 0) > 0:
            if int(claimed[0].get("unscoped", 0) or 0) > 0:
                return {
                    "applied": False,
                    "reason": "unscoped_source_claims_destination",
                }
            return {"applied": False, "reason": "destination_already_claimed"}

        if preparation_error is not None:
            raise preparation_error
        if prepared is None or props is None:
            raise RuntimeError("register_work_artifact was not prepared")

        def writes(ex: FenceExecutor) -> dict[str, Any]:
            created = self._create_artifact_body(ex, prepared)
            ex.execute(
                """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})-[:EMBODIED_IN]->(s:ArtifactSource)
            WHERE s.locator_path = $path
            SET s += $props
            """,
                {"uuid": created["artifact_uuid"], "path": path, "props": props},
            )
            return created

        created = self._write_together(tx, writes)
        created["applied"] = True
        created["source_uuid"] = props["source_uuid"]
        return created

    def _admit_artifact_write(
        self, artifact_uuid: str, work: Callable[[FenceExecutor], _T]
    ) -> tuple[bool, _T | None]:
        """Run ``work`` under the ADR 0028 write admission for the artifact's own silo.

        The fence key is the artifact's stored namespace, read before the admission and
        normalized (null or blank is the default): these writers name an artifact, never a
        namespace, so the caller has no silo to hand in. Returns ``(False, None)``, writing
        nothing, when the artifact does not exist -- none of them creates one.
        """
        found = self.neo4j.execute(
            "MATCH (a:WorkArtifact {artifact_uuid: $uuid}) RETURN a.namespace AS namespace",
            {"uuid": artifact_uuid},
        )
        if not found:
            return False, None
        key = normalize_namespace(found[0].get("namespace"))
        with refusing_erased_writes():
            return True, execute_copy_fenced(self.neo4j, key, NEW_TEXT, (), work)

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

        def work(tx: FenceExecutor) -> list[dict[str, Any]]:
            locator = self._dialect.join_text([
                "coalesce(toString(occupied.locator_repository), '')", "'|'",
                "coalesce(toString(occupied.medium), '')", "'|'",
                "coalesce(toString(occupied.locator_path), '')",
            ])
            return tx.execute(
                """
                MATCH (a:WorkArtifact {artifact_uuid: $artifact_uuid})
                SET a._reconcile_attach_lock = $lock_token
                WITH a
                OPTIONAL MATCH (a)-[:EMBODIED_IN]->(existing:ArtifactSource)
                WITH a, count(existing) AS source_count
                OPTIONAL MATCH (occupied:ArtifactSource)
                WHERE coalesce(occupied.current_locator_key,
                               __LOCATOR__) = $key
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
                """.replace("__LOCATOR__", locator),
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

        # ADR 0028: the attach is one admission for the artifact's own silo. The
        # uniqueness-constraint catch stays outside it, and an erase refusal is re-raised
        # before that check so it can never be mistaken for a constraint race.
        try:
            found, rows = self._admit_artifact_write(artifact_uuid, work)
        except ErasedWriteRefusedError:
            raise
        except Exception as exc:
            if not self._is_constraint_error(exc):
                raise
            # The locator uniqueness constraint is the final race fence when a
            # different artifact claims the destination concurrently.
            return {"applied": False, "reason": "destination_already_claimed"}

        if not found or not rows:
            return {"applied": False, "reason": "artifact_not_found"}
        return self._attach_outcome(artifact_uuid, source_uuid, rows[0])

    @staticmethod
    def _attach_outcome(
        artifact_uuid: str, source_uuid: str, row: dict[str, Any]
    ) -> dict[str, Any]:
        """The result of ``attach_artifact_source`` for the row its admitted write returned."""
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
