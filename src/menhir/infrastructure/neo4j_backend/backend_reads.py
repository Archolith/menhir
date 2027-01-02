"""Backend repository factories, namespace counts, and remaining reads.

Part of Neo4jBackend; composed by menhir.infrastructure.neo4j_backend.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any
from menhir.infrastructure.graph_repository_contracts import TypedAssertionRepositoryContract
from menhir.infrastructure.live_node_rows import (
    LIVE_NODE_UUID_CHUNK_SIZE as _LIVE_NODE_UUID_CHUNK_SIZE,
    collected_uuids as _collected_uuids,
    reserved_episode_uuids as _reserved_episode_uuids,
    strict_collected_uuids as _strict_collected_uuids,
    strict_oldest_value as _strict_oldest_value,
)

if TYPE_CHECKING:
    from menhir.infrastructure.correlation_queries import CorrelationRepository
    from menhir.infrastructure.episode_repository import EpisodeRepository
    from menhir.infrastructure.graph_structure_reads import GraphStructureReads
    from menhir.infrastructure.memory_queries import MemoryQueryRepository
    from menhir.infrastructure.structure_queries import StructureGraphWriter
    from menhir.infrastructure.temporal_repository import TemporalRepository
    from menhir.infrastructure.tool_event_repository import ToolEventRepository
    from menhir.infrastructure.view_repository import ViewRepository
    from menhir.domain.candidate_write import CandidateWrite


class BackendReadsMixin:
    """Backend repository factories, namespace counts, and remaining reads."""

    def structure_reads(self) -> GraphStructureReads:
        from menhir.infrastructure.graph_structure_reads import GraphStructureReads

        return GraphStructureReads(self._store, group_importers=True)

    # --- Source embedding backfill and re-embed listings (#1158) ------------------------------------

    def list_episodes_missing_content_embedding(
        self,
        *,
        namespace: str | None,
        model: str | None,
        after_uuid: str | None,
        ready_only: bool,
        settled_only: bool,
        max_failures: int | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Menhir queue episodes that need a content embedding (see EpisodeEmbeddingMixin)."""
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
        from menhir.infrastructure.episode_lifecycle_core import (
            SOURCE_EMBEDDING_FAILURE_COOLDOWN,
            source_embedding_population_cypher,
        )
        from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher

        where = [
            *source_embedding_population_cypher(),
            "(n.content_embedding IS NULL OR ($model IS NOT NULL"
            " AND coalesce(n.content_embedding_model, '') <> $model))",
            "($after_uuid IS NULL OR n.uuid > $after_uuid)",
            "($ready_only = false OR n.processing_state = 'READY')",
            "($settled_only = false OR n.processing_state IN ['READY', 'FAILED'])",
            "($max_failures IS NULL OR coalesce(n.source_embedding_failures, 0) < $max_failures"
            " OR n.source_embedding_last_failed_at < datetime() - duration($failure_cooldown))",
        ]
        params: dict[str, Any] = {
            "limit": limit,
            "after_uuid": after_uuid,
            "model": model,
            "ready_only": bool(ready_only),
            "settled_only": bool(settled_only),
            "max_failures": max_failures,
            "failure_cooldown": SOURCE_EMBEDDING_FAILURE_COOLDOWN,
            **tenant_scope_params(namespace),
        }
        where.append(tenant_scope_cypher("n"))
        rows = self._store.execute(
            f"""
            MATCH (n)
            WHERE {" AND ".join(where)}
            {row_erasure_gate_cypher("n", "n")}
            RETURN n.uuid AS uuid, n.content AS content
            ORDER BY n.uuid
            LIMIT $limit
            """,
            params=params,
        )
        return list(rows)

    def list_episodes_needing_reembed(
        self,
        namespaces: list[str],
        *,
        model: str,
        uuids: list[str] | None,
        after_uuid: str | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Settled episodes in scope whose vector is not current for ``model`` (ADR 0011 repair)."""
        from menhir.domain.secret_scrub import SOURCE_EMBEDDING_INPUT_VERSION
        from menhir.infrastructure.episode_lifecycle_core import (
            VECTOR_RECEIPT_CURRENT_CYPHER,
            source_embedding_population_cypher,
        )
        from menhir.infrastructure.erasure_fence_cypher import fence_key_cypher

        rows = self._store.execute(
            f"""
            MATCH (n)
            WHERE {" AND ".join(source_embedding_population_cypher())}
              AND {fence_key_cypher("n")} IN $namespaces
              AND n.processing_state IN ['READY', 'FAILED']
              AND ($uuids IS NULL OR n.uuid IN $uuids)
              AND ($after_uuid IS NULL OR n.uuid > $after_uuid)
              AND NOT (coalesce(size(n.content_embedding), 0) > 0
                       AND coalesce(n.content_embedding_model, '') = $model
                       AND {VECTOR_RECEIPT_CURRENT_CYPHER})
            RETURN n.uuid AS uuid, n.content AS content, {fence_key_cypher("n")} AS namespace,
                   toString(n.content_embedding_at) AS content_embedding_at
            ORDER BY n.uuid
            LIMIT $limit
            """,
            params={
                "namespaces": list(namespaces),
                "model": model,
                "uuids": list(uuids) if uuids is not None else None,
                "after_uuid": after_uuid,
                "limit": limit,
                "embedding_version": SOURCE_EMBEDDING_INPUT_VERSION,
            },
            timeout_s=60.0,
        )
        return list(rows)

    def reembed_scope_state(self, namespaces: list[str]) -> dict[str, dict[str, int]]:
        """Per namespace: active erasure ops and queue episodes a worker may still embed."""
        from menhir.domain.episode_nodes import menhir_queue_episode_cypher
        from menhir.infrastructure.erasure_fence_cypher import fence_key_cypher

        rows = self._store.execute(
            f"""
            UNWIND $namespaces AS namespace
            OPTIONAL MATCH (f:EvidenceNamespaceFence {{namespace_key: namespace}})
            WITH namespace, coalesce(size(f.erasing_ops), 0) AS erasing
            CALL (namespace) {{
                MATCH (n:Episodic)
                WHERE {menhir_queue_episode_cypher()}
                  AND n.processing_state IN ['PENDING', 'ENRICHING']
                  AND {fence_key_cypher("n")} = namespace
                RETURN count(n) AS in_flight
            }}
            RETURN namespace, erasing, in_flight
            """,
            params={"namespaces": list(namespaces)},
            timeout_s=60.0,
        )
        return {
            str(row["namespace"]): {
                "erasing": int(row["erasing"]),
                "in_flight": int(row["in_flight"]),
            }
            for row in rows
        }

    def memory_queries(self, *, vector_catalog: Any = None) -> MemoryQueryRepository:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store, vector_catalog=vector_catalog, backend=self)

    def episodes(self) -> EpisodeRepository:
        from menhir.infrastructure.episode_repository import EpisodeRepository

        return EpisodeRepository(self._store, _backend=self)

    def correlations(self) -> CorrelationRepository:
        from menhir.infrastructure.correlation_queries import CorrelationRepository

        return CorrelationRepository(self._store, _backend=self)

    def create_related_to_edge(
        self,
        source_uuid: str,
        target_uuid: str,
        *,
        similarity: float,
        source: str = "correlation-detected",
        write_namespace: str | None = None,
    ) -> bool:
        from menhir.domain.namespace import (
            edge_create_namespace_cypher,
            edge_create_scope_params,
        )
        from menhir.domain.retention import same_tenant_cypher

        low_uuid, high_uuid = sorted((str(source_uuid), str(target_uuid)))
        rows = self._store.execute(
            """
            MATCH (a:Entity {uuid: $low_uuid})
            MATCH (b:Entity {uuid: $high_uuid})
            WHERE __SAME_TENANT__
            SET a._correlation_lock = true, b._correlation_lock = true
            REMOVE a._correlation_lock, b._correlation_lock
            WITH a, b, [(a)-[e:RELATES_TO]-(b) WHERE e.type = 'correlation' | e] AS existing
            FOREACH (e IN existing |
                SET e.similarity = CASE
                        WHEN $similarity > e.similarity THEN $similarity
                        ELSE e.similarity
                    END,
                    e.weight = CASE
                        WHEN $similarity > e.weight THEN $similarity
                        ELSE e.weight
                    END,
                    e.last_traversed = datetime()
            )
            WITH a, b, existing
            WHERE size(existing) = 0
            MERGE (a)-[r:RELATES_TO {type: 'correlation'}]->(b)
            ON CREATE SET
                r.similarity = $similarity,
                r.source = $source,
                r.scope = 'PERSISTENT',
                r.weight = $similarity,
                r.created_at = datetime(),
                r.last_traversed = datetime(),
                r.namespace = __EDGE_WRITE_SCOPE__
            RETURN r.type AS edge_type
            """.replace(
                "__SAME_TENANT__", same_tenant_cypher("a", "b"),
            ).replace("__EDGE_WRITE_SCOPE__", edge_create_namespace_cypher("a", "b")),
            params={
                "low_uuid": low_uuid,
                "high_uuid": high_uuid,
                "similarity": similarity,
                "source": source,
                **edge_create_scope_params(write_namespace),
            },
        )
        return bool(rows)

    def structure(self) -> StructureGraphWriter:
        from menhir.infrastructure.structure_queries import StructureGraphWriter

        return StructureGraphWriter(self._store, _backend=self)

    def temporal(self) -> TemporalRepository:
        from menhir.infrastructure.temporal_repository import TemporalRepository

        return TemporalRepository(self._store)

    def views(self, *, extensions: Any = None) -> ViewRepository:
        from menhir.infrastructure.view_repository import build_view_repository

        return build_view_repository(self._store, extensions=extensions)

    def tool_events(self) -> ToolEventRepository:
        from menhir.infrastructure.tool_event_repository import ToolEventRepository

        return ToolEventRepository(self._store, backend=self)

    def typed_assertions(self) -> TypedAssertionRepositoryContract:
        from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository

        return TypedAssertionRepository(self._store)

    def write_approved_candidate(
        self,
        *,
        candidate_uuid: str,
        approval_token: str,
        namespace: str | None,
        subject_uuid: str,
        write: CandidateWrite,
        read_epoch: int | None,
        extra_source_uuids: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Write an approved structured candidate's rows and flip it, in ONE fenced statement."""
        from menhir.infrastructure.candidate_write_repository import write_approved_candidate

        return write_approved_candidate(
            self._store,
            candidate_uuid=candidate_uuid,
            approval_token=approval_token,
            namespace=namespace,
            subject_uuid=subject_uuid,
            write=write,
            read_epoch=read_epoch,
            extra_source_uuids=extra_source_uuids,
        )

    def read_candidate_approval(
        self, *, uuid: str, namespace: str | None
    ) -> dict[str, Any] | None:
        """Read a candidate's approval state for the approval saga."""
        from menhir.infrastructure.candidate_approval_repository import read_candidate_approval

        return read_candidate_approval(self._store, uuid=uuid, namespace=namespace)

    def pending_candidate_assertion_ids(
        self, *, uuid: str, namespace: str | None
    ) -> list[str]:
        """The assertion ids a candidate's turn evidence founds that are still pending."""
        from menhir.infrastructure.candidate_approval_repository import (
            pending_candidate_assertion_ids,
        )

        return pending_candidate_assertion_ids(self._store, uuid=uuid, namespace=namespace)

    def unembedded_candidate_assertions(
        self, *, uuid: str | None, limit: int
    ) -> list[dict[str, Any]]:
        """Approval-founded scalar assertions still missing a name embedding."""
        from menhir.infrastructure.candidate_approval_repository import (
            unembedded_candidate_assertions,
        )

        return unembedded_candidate_assertions(self._store, uuid=uuid, limit=limit)

    def store_candidate_assertion_vectors(
        self, *, rows: list[dict[str, Any]], embed_version: str
    ) -> int:
        """Set missing name embeddings on rows that still match their read snapshot."""
        from menhir.infrastructure.candidate_approval_repository import (
            store_candidate_assertion_vectors,
        )

        return store_candidate_assertion_vectors(
            self._store, rows=rows, embed_version=embed_version
        )

    def claim_candidate_approval(
        self,
        *,
        uuid: str,
        namespace: str | None,
        subject_uuid: str,
        token: str,
        tier: str,
        started_at: str,
        allowed_from: tuple[str, ...] = ("pending", "failed"),
    ) -> dict[str, Any] | None:
        """Claim a candidate for approval, stamping its token, tier and start time."""
        from menhir.infrastructure.candidate_approval_repository import claim_candidate_approval

        return claim_candidate_approval(
            self._store,
            uuid=uuid,
            namespace=namespace,
            subject_uuid=subject_uuid,
            token=token,
            tier=tier,
            started_at=started_at,
            allowed_from=allowed_from,
        )

    def fail_candidate_approval(
        self, *, uuid: str, namespace: str | None, token: str, code: str
    ) -> bool:
        """Mark a claimed candidate approval as failed with ``code``."""
        from menhir.infrastructure.candidate_approval_repository import fail_candidate_approval

        return fail_candidate_approval(
            self._store, uuid=uuid, namespace=namespace, token=token, code=code
        )

    def claim_candidate_ingest(
        self,
        *,
        uuid: str,
        namespace: str | None,
        token: str,
        tier: str,
        started_at: str,
        allowed_from: tuple[str, ...] = ("pending", "failed"),
        keep_episode_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        """Claim a mention-form candidate for ingest, stamping its token, tier and start time."""
        from menhir.infrastructure.candidate_approval_repository import claim_candidate_ingest

        return claim_candidate_ingest(
            self._store,
            uuid=uuid,
            namespace=namespace,
            token=token,
            tier=tier,
            started_at=started_at,
            allowed_from=allowed_from,
            keep_episode_uuid=keep_episode_uuid,
        )

    def set_candidate_episode(
        self, *, uuid: str, namespace: str | None, token: str, episode_uuid: str
    ) -> bool:
        """Store the evidence episode uuid on a claimed candidate ingest."""
        from menhir.infrastructure.candidate_approval_repository import set_candidate_episode

        return set_candidate_episode(
            self._store,
            uuid=uuid,
            namespace=namespace,
            token=token,
            episode_uuid=episode_uuid,
        )

    def bind_candidate_subject(
        self, *, uuid: str, namespace: str | None, token: str, subject_uuid: str
    ) -> dict[str, Any] | None:
        """Bind the resolved subject to a claimed candidate ingest."""
        from menhir.infrastructure.candidate_approval_repository import bind_candidate_subject

        return bind_candidate_subject(
            self._store,
            uuid=uuid,
            namespace=namespace,
            token=token,
            subject_uuid=subject_uuid,
        )

    def begin_candidate_reject(
        self,
        *,
        uuid: str,
        namespace: str | None,
        token: str | None = None,
        stale_after_s: float = 300.0,
    ) -> dict[str, Any] | None:
        """Begin rejecting a structured candidate, returning its approval fields."""
        from menhir.infrastructure.candidate_approval_repository import begin_candidate_reject

        return begin_candidate_reject(
            self._store, uuid=uuid, namespace=namespace, token=token, stale_after_s=stale_after_s
        )

    def abort_candidate_reject(
        self, *, uuid: str, namespace: str | None, code: str, token: str | None = None
    ) -> bool:
        """Abort a begun candidate rejection, marking it failed with ``code``."""
        from menhir.infrastructure.candidate_approval_repository import abort_candidate_reject

        return abort_candidate_reject(
            self._store, uuid=uuid, namespace=namespace, code=code, token=token
        )

    def list_stuck_candidate_approvals(
        self, *, binding_older_than: str, limit: int
    ) -> list[dict[str, Any]]:
        """Structured candidates the scheduler should advance, across namespaces."""
        from menhir.infrastructure.candidate_approval_repository import (
            list_stuck_candidate_approvals,
        )

        return list_stuck_candidate_approvals(
            self._store, binding_older_than=binding_older_than, limit=limit
        )

    def fetch_mention_candidates(
        self, *, episode_uuid: str, namespace: str | None
    ) -> list[dict[str, Any]]:
        """Entities the queue episode or its twin mention, for subject resolution."""
        from menhir.infrastructure.candidate_approval_repository import fetch_mention_candidates

        return fetch_mention_candidates(
            self._store, episode_uuid=episode_uuid, namespace=namespace
        )
    def phase_one_constraint_duplicates(self) -> dict[str, int]:
        from menhir.infrastructure.schema import PHASE_ONE_REQUIRED_CONSTRAINTS

        counts: dict[str, int] = {}
        for name, _type, _entity, labels, properties in PHASE_ONE_REQUIRED_CONSTRAINTS:
            label = ":".join(f"`{item}`" for item in labels)
            present = " AND ".join(f"n.`{prop}` IS NOT NULL" for prop in properties)
            keys = ", ".join(f"n.`{prop}` AS k{idx}" for idx, prop in enumerate(properties))
            rows = self._store.execute(
                f"MATCH (n:{label}) WHERE {present} "
                f"WITH {keys}, count(*) AS n WHERE n > 1 RETURN count(*) AS duplicates"
            )
            value = int(rows[0].get("duplicates", 0)) if rows else 0
            if value:
                counts[name] = value
        return counts

    def ensure_evidence_lifecycle_schema(self) -> dict[str, Any]:
        from menhir.infrastructure.evidence_lifecycle_schema import ensure_evidence_lifecycle_schema

        return ensure_evidence_lifecycle_schema(self._store)

    def count_namespace(self, group_id: str, *, namespace: str | None = None) -> int:
        from menhir.domain.namespace import normalize_namespace
        from menhir.infrastructure.memory_queries import (
            NAMESPACE_ERASE_PREDICATE,
            NAMESPACE_SUBORDINATES_CALL,
        )

        namespace_key = normalize_namespace(namespace) if namespace is not None else None
        rows = self._store.execute(
            "MATCH (n) WHERE " + NAMESPACE_ERASE_PREDICATE
            + " WITH collect(DISTINCT n) AS direct "
            + NAMESPACE_SUBORDINATES_CALL
            + " RETURN size(direct) + size(subs) AS total",
            params={"group_id": group_id, "namespace": namespace, "namespace_key": namespace_key},
        )
        return int(rows[0].get("total", 0)) if rows else 0

    def count_namespace_by_label(
        self, group_id: str, *, namespace: str | None = None
    ) -> dict[str, int]:
        from menhir.domain.namespace import normalize_namespace
        from menhir.infrastructure.memory_queries import (
            NAMESPACE_ERASE_PREDICATE,
            NAMESPACE_PRIMARY_LABEL_CASE,
            NAMESPACE_SUBORDINATES_CALL,
        )

        namespace_key = normalize_namespace(namespace) if namespace is not None else None
        rows = self._store.execute(
            "MATCH (n) WHERE " + NAMESPACE_ERASE_PREDICATE
            + " WITH collect(DISTINCT n) AS direct "
            + NAMESPACE_SUBORDINATES_CALL
            + " UNWIND direct + subs AS n "
            "RETURN " + NAMESPACE_PRIMARY_LABEL_CASE + " AS label, count(n) AS total",
            params={"group_id": group_id, "namespace": namespace, "namespace_key": namespace_key},
        )
        return {
            str(r["label"]): int(r.get("total", 0) or 0)
            for r in (rows or [])
            if r.get("label")
        }

    def fetch_node_namespaces(self, uuids: list[str]) -> dict[str, str]:
        wanted = list(dict.fromkeys(str(u) for u in uuids if u))
        if not wanted:
            return {}
        rows = self._namespace_rows(
            "MATCH (n:Entity) WHERE n.uuid IN $uuids "
            "RETURN n.uuid AS uuid, "
            "coalesce(n.namespace, n.group_id) AS namespace",
            wanted,
        )
        # An entity in the default namespace may store none: it is found, so it needs no full scan.
        missing = [u for u in wanted if u not in rows]
        if missing:
            rows.update(self._namespace_rows(
                "MATCH (n) WHERE n.uuid IN $uuids "
                "RETURN n.uuid AS uuid, "
                "coalesce(n.namespace, n.group_id) AS namespace",
                missing,
            ))
        return {uuid: namespace for uuid, namespace in rows.items() if namespace}

    def _namespace_rows(self, query: str, uuids: list[str]) -> dict[str, str]:
        rows = self._store.execute(query, params={"uuids": uuids})
        return {
            str(r["uuid"]): str(r.get("namespace") or "")
            for r in (rows or [])
            if r.get("uuid")
        }

    def live_node_uuids(self, uuids: list[str]) -> set[str]:
        wanted = list(dict.fromkeys(
            text for raw in uuids if raw and (text := str(raw).strip())
        ))
        found: set[str] = set()
        for start in range(0, len(wanted), _LIVE_NODE_UUID_CHUNK_SIZE):
            chunk = wanted[start : start + _LIVE_NODE_UUID_CHUNK_SIZE]
            found |= _collected_uuids(self._store.execute(
                "MATCH (n) WHERE n.uuid IN $uuids "
                "RETURN collect(DISTINCT n.uuid) AS uuids",
                params={"uuids": chunk},
            ))
        return found

    def live_relationship_uuids(self, uuids: list[str]) -> set[str]:
        """Which of ``uuids`` some relationship of any type carries as ``r.uuid``.

        One untyped directed match; this is a full relationship scan per chunk.
        """
        wanted = list(dict.fromkeys(
            text for raw in uuids if raw and (text := str(raw).strip())
        ))
        found: set[str] = set()
        for start in range(0, len(wanted), _LIVE_NODE_UUID_CHUNK_SIZE):
            chunk = wanted[start : start + _LIVE_NODE_UUID_CHUNK_SIZE]
            found |= _strict_collected_uuids(self._store.execute(
                "MATCH ()-[r]->() WHERE r.uuid IN $uuids "
                "RETURN collect(DISTINCT r.uuid) AS uuids",
                params={"uuids": chunk},
            ))
        return found

    def reserved_episode_uuids_among(self, uuids: list[str]) -> set[str]:
        """Which of ``uuids`` any Episodic node names as reserved or resolved.

        No namespace or group filter: a reserved twin or resolved episode may be anywhere.
        """
        wanted = list(dict.fromkeys(
            text for raw in uuids if raw and (text := str(raw).strip())
        ))
        found: set[str] = set()
        for start in range(0, len(wanted), _LIVE_NODE_UUID_CHUNK_SIZE):
            chunk = wanted[start : start + _LIVE_NODE_UUID_CHUNK_SIZE]
            found |= _strict_collected_uuids(self._store.execute(
                "MATCH (n:Episodic) "
                "UNWIND (coalesce(n.reserved_twin_uuids, [])"
                " + [n.resolved_episode_uuid]) AS reserved "
                "WITH reserved WHERE reserved IN $uuids "
                "RETURN collect(DISTINCT reserved) AS uuids",
                params={"uuids": chunk},
            ))
        return found

    def oldest_item_created_at(self) -> str | None:
        """Oldest ``created_at`` over Entity and Episodic nodes, as a string."""
        return _strict_oldest_value(self._store.execute(
            "MATCH (n) WHERE (n:Entity OR n:Episodic) AND n.created_at IS NOT NULL "
            "RETURN toString(min(n.created_at)) AS oldest",
        ))

    def capture_namespace_uuids(
        self, group_id: str, *, namespace: str | None = None
    ) -> list[str]:
        from menhir.domain.namespace import normalize_namespace
        from menhir.infrastructure.memory_queries import (
            NAMESPACE_ERASE_PREDICATE,
            NAMESPACE_SUBORDINATES_CALL,
        )

        namespace_key = normalize_namespace(namespace) if namespace is not None else None
        rows = self._store.execute(
            "MATCH (n) WHERE " + NAMESPACE_ERASE_PREDICATE
            + " WITH collect(DISTINCT n) AS direct "
            + NAMESPACE_SUBORDINATES_CALL
            + " UNWIND direct + subs AS n "
            "WITH n WHERE n.uuid IS NOT NULL RETURN DISTINCT n.uuid AS uuid",
            params={"group_id": group_id, "namespace": namespace, "namespace_key": namespace_key},
        )
        return [str(r.get("uuid")) for r in (rows or []) if r.get("uuid")]

    def namespace_reserved_episode_uuids(
        self, group_id: str, *, namespace: str | None = None
    ) -> list[str]:
        from menhir.domain.namespace import normalize_namespace
        from menhir.infrastructure.memory_queries import (
            NAMESPACE_ERASE_PREDICATE,
            NAMESPACE_SUBORDINATES_CALL,
        )

        namespace_key = normalize_namespace(namespace) if namespace is not None else None
        rows = self._store.execute(
            "MATCH (n) WHERE " + NAMESPACE_ERASE_PREDICATE
            + " WITH collect(DISTINCT n) AS direct "
            + NAMESPACE_SUBORDINATES_CALL
            + " UNWIND direct + subs AS n "
            "WITH n WHERE n:Episodic "
            "UNWIND (coalesce(n.reserved_twin_uuids, [])"
            " + [n.resolved_episode_uuid]) AS reserved "
            "WITH reserved WHERE reserved IS NOT NULL "
            "RETURN DISTINCT reserved AS uuid",
            params={"group_id": group_id, "namespace": namespace, "namespace_key": namespace_key},
        )
        return _reserved_episode_uuids(rows)

    def namespace_erasure_epochs(self) -> list[tuple[str, int]]:
        """(namespace_key, erasure_epoch) of every namespace fence with an erase epoch >= 1."""
        rows = self._store.execute(
            "MATCH (f:EvidenceNamespaceFence) WHERE coalesce(f.erasure_epoch, 0) >= 1 "
            "RETURN f.namespace_key AS key, f.erasure_epoch AS epoch",
        )
        return [
            (str(row["key"]), int(row["epoch"]))
            for row in (rows or [])
            if row.get("key") is not None
        ]

    def capture_namespace_members(self, group_id: str, *, namespace: str | None = None):
        """Every node the namespace delete and the turn purge would remove (ADR 0028 decision 6)."""
        from menhir.infrastructure.namespace_erase_member_listing import list_namespace_members

        from menhir.infrastructure.memory_queries_namespace_erase import doomed_members_select_cypher
        from menhir.infrastructure.turn_evidence_repository_purge import list_turn_purge_members

        return list_namespace_members(
            self._store,
            group_id,
            str(namespace or group_id).strip(),
            list_turn_purge_members,
            doomed_members_select_cypher,
        )

    def fetch_artifact_source_owner(self, source_uuid: str) -> str | None:
        rows = self._store.execute(
            """
            MATCH (a:WorkArtifact)-[:EMBODIED_IN]->(s:ArtifactSource {source_uuid: $source_uuid})
            RETURN a.artifact_uuid AS artifact_uuid
            """,
            {"source_uuid": source_uuid},
        )
        return rows[0].get("artifact_uuid") if rows else None

    def begin_structure_scan(self, claim: Any) -> int:
        from menhir.infrastructure.structure_write_fence import issue_structure_scan_generation

        return issue_structure_scan_generation(self._store, claim)

    def find_cross_linked_semantic_entities(
        self, structural_uuids: list[str], *, namespace: str | None = None,
    ) -> list[str]:
        from menhir.infrastructure.structural_anchoring import (
            find_cross_linked_semantic_entities,
        )

        return find_cross_linked_semantic_entities(self._store, structural_uuids, namespace=namespace)

    # --- Erased queue nodes and their Graphiti twins (#1158) ------------------------------------

    def erasure_compensation_pending(self, episode_uuid: str) -> bool:
        """True when an erased queue node still links a twin that needs erasing."""
        rows = self._store.execute(
            """
            MATCH (n:Episodic {uuid: $episode_uuid})
            WHERE n.erasure_compensation_pending = true
              AND EXISTS { MATCH (t:Episodic {uuid: n.resolved_episode_uuid}) }
            RETURN count(n) AS c
            """,
            params={"episode_uuid": episode_uuid},
        )
        return bool(rows) and int(rows[0].get("c") or 0) > 0

    def clear_erasure_compensation(self, episode_uuid: str) -> bool:
        """Clear the pending flag once the twin no longer exists."""
        rows = self._store.execute(
            """
            MATCH (n:Episodic {uuid: $episode_uuid})
            WHERE NOT EXISTS { MATCH (t:Episodic {uuid: n.resolved_episode_uuid}) }
            REMOVE n.erasure_compensation_pending
            RETURN count(n) AS c
            """,
            params={"episode_uuid": episode_uuid},
        )
        return bool(rows) and int(rows[0].get("c") or 0) > 0

    def unlinked_erased_twin_candidates(
        self, *, episode_uuid: str, name: object, since: object, tenant: str
    ) -> list[dict[str, Any]]:
        """Graphiti twins no queue node links, named like *episode_uuid*'s node and created since."""
        from menhir.domain.episode_nodes import graphiti_episode_cypher
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        return self._store.execute(
            f"""
            MATCH (e:Episodic)
            WHERE e.uuid <> $episode_uuid
              AND {tenant_scope_cypher("e")}
              AND e.name = $name
              AND e.created_at >= $since
              // Graphiti twins only, whether or not startup has stamped them (#1823).
              AND {graphiti_episode_cypher("e")}
              AND NOT EXISTS {{ MATCH (q:Episodic) WHERE q.resolved_episode_uuid = e.uuid }}
            RETURN e.uuid AS uuid
            """,
            params={
                "episode_uuid": episode_uuid,
                "name": name,
                "since": since,
                **tenant_scope_params(tenant),
            },
        )

    def list_unlinked_erased_queue_nodes(self, limit: int) -> list[str]:
        """Erased queue nodes with no twin link that the backstop has not yet examined."""
        rows = self._store.execute(
            """
            MATCH (n:Episodic)
            WHERE (n['erased_at'] IS NOT NULL OR n.processing_substage = 'deleted_by_user')
              AND n.resolved_episode_uuid IS NULL
              AND n.erasure_compensation_checked IS NULL
              // A worker may still be inside add_episode; wait out any enrichment lease.
              AND coalesce(n.erased_at, datetime('1970-01-01T00:00:00Z'))
                  < datetime() - duration('PT1H')
            RETURN n.uuid AS uuid
            LIMIT $limit
            """,
            params={"limit": int(limit)},
        )
        return [str(row["uuid"]) for row in rows if row.get("uuid")]
