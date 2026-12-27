"""Timeline reads, explorer, retire-candidate nomination, fences, and replay delegates.

Part of Neo4jBackend; composed by menhir.infrastructure.neo4j_backend.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from menhir.infrastructure.publish_fence import ClaimFence
    from menhir.infrastructure.erasure_fence import ErasureFenceRepository
    from menhir.domain.facet_candidate_source import FacetGraphReader
    from menhir.infrastructure.publish_fence import GateFence
    from menhir.infrastructure.projection_lifecycle_types import ProjectionLifecycle
    from menhir.infrastructure.project_identity_binding import RootBinding

from collections.abc import (
    Callable,
    Collection,
    Mapping,
)
from typing import Any

from menhir.domain.namespace import (
    TenancyScheme,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.infrastructure.departed_subjects import departures_for_rows, record_departures
from menhir.infrastructure.erasure_fence_cypher import ERASED_RETRY_KEY_LABEL, fence_key_cypher
from menhir.infrastructure.base.graph_writes import (
    REPLAY_SEED_INSTANTS,
    REPLAY_TURN_INSTANTS,
    carry_replay_evidence,
    map_replay_instants,
    write_replay_loose_turns,
    write_replay_verbatim_episodes,
)
from menhir.infrastructure.graph_backend import (
    GraphBackend,
    GraphOperationNotImplemented,
)
from menhir.infrastructure.graph_repository_contracts import ExplorerRepositoryContract
from menhir.infrastructure.neo4j_backend.core import (
    _SUBJECT_EXPORT_NAMESPACE,
    _portable_replay_properties,
)


class TimelineReplayMixin:
    """Timeline reads, explorer, retire-candidate nomination, fences, and replay delegates."""

    def timeline_page(
        self,
        *,
        namespace: str | None,
        subject_uuid: str | None = None,
        after: tuple[str, str | None, str] | None = None,
        before: tuple[str, str | None, str] | None = None,
        window_from: str | None = None,
        window_to: str | None = None,
        limit: int,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._timeline_page_neo4j(
            namespace=namespace,
            subject_uuid=subject_uuid,
            after=after,
            before=before,
            window_from=window_from,
            window_to=window_to,
            limit=limit,
        )

    def timeline_anchor(
        self,
        *,
        uuid: str,
        namespace: str | None,
        subject_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._timeline_anchor_neo4j(
            uuid=uuid,
            namespace=namespace,
            subject_uuid=subject_uuid,
        )

    def explorer(self) -> ExplorerRepositoryContract:
        from menhir.infrastructure.neo4j_backend.explorer import Neo4jExplorerRepository

        return Neo4jExplorerRepository(self._store)

    def nominate_retire_candidates(
        self,
        *,
        namespace: str | None,
        idle_days: int,
        max_edge_count: int,
        scan_cap: int,
    ) -> list[dict[str, Any]]:
        from menhir.domain.namespace import normalize_namespace, tenant_scope_params
        from menhir.infrastructure.neo4j_backend.operator_reads import NOMINATION_QUERY

        ns = normalize_namespace(namespace)
        return self._store.execute(
            NOMINATION_QUERY,
            {
                **tenant_scope_params(ns),
                "idle_days": int(idle_days),
                "max_edge_count": int(max_edge_count),
                "scan_cap": int(scan_cap),
            },
        )

    def extraction_candidate_names(self, namespace: str) -> list[str]:
        rows = self._store.execute(
            f"MATCH (n:Entity) WHERE {tenant_scope_cypher('n', scheme=TenancyScheme.GRAPHITI_GROUP)} "
            "AND n.scope = 'PERSISTENT' RETURN DISTINCT n.name AS name",
            params={"tenant_namespaces": [namespace]},
        )
        return [str(row["name"]) for row in rows if row.get("name")]

    def secret_scan_page(self, namespace: str, *, after: str, limit: int) -> list[dict[str, Any]]:
        from menhir.infrastructure.cypher_dialect import NEO4J
        from menhir.infrastructure.secret_scan_queries import secret_scan_page

        return secret_scan_page(
            self._store.execute, namespace, after=after, limit=limit, dialect=NEO4J
        )

    def carry_verbatim_replay(self, target: GraphBackend, namespace: str) -> int:
        from menhir.domain.verbatim_skip_status import verbatim_skipped_cypher

        loose = [
            r["turn"]
            for r in self.store.execute(
                f"MATCH (t:TurnEvidence) WHERE {tenant_scope_cypher('t')} AND NOT (t)<-[:ADMITTED_ON]-() "
                "AND t.turn_id IS NOT NULL RETURN properties(t) AS turn",
                params=tenant_scope_params(namespace),
            ) or []
        ]
        rows = self._store.execute(
            f"MATCH (n:Episodic) WHERE {tenant_scope_cypher('n')} AND {verbatim_skipped_cypher('n')} "
            "OPTIONAL MATCH (n)-[:ADMITTED_ON]->(t:TurnEvidence) "
            "RETURN properties(n) AS node, [x IN collect(t) WHERE x IS NOT NULL | properties(x)] AS turns",
            params=tenant_scope_params(namespace),
        ) or []
        portable = _portable_replay_properties if target.name != self.name else dict
        return carry_replay_evidence(target, loose, rows, episode_properties=portable, turn_properties=portable)

    def write_replay_loose_turns(self, turns: list[dict[str, Any]]) -> None:
        write_replay_loose_turns(self._store.execute, turns)

    def ready_replay_projections(self, uuids: list[str]) -> set[str]:
        rows = self._store.execute(
            "UNWIND $us AS u MATCH (p:Episodic {uuid: u}) WHERE p.processing_state = 'READY' "
            "RETURN p.uuid AS uuid",
            params={"us": uuids},
        )
        return {r["uuid"] for r in (rows or [])}

    def write_replay_verbatim_episodes(self, batch: list[dict[str, Any]]) -> None:
        write_replay_verbatim_episodes(self._store.execute, batch)

    def close(self) -> None:
        self._store.close()

    async def graphiti_schema_settled(self) -> None:
        """Nothing to wait for: Neo4j builds indexes safely alongside other writes."""

    def prepare_runtime(self) -> None:
        """Run backend-specific recovery before starting graph writers."""

    def clear_old_repair_receipts(self) -> int:
        from menhir.infrastructure.view_erase_cleanup import clear_old_receipts

        return clear_old_receipts(self._store)

    def scheduler_projection_lifecycle(self) -> ProjectionLifecycle:
        from menhir.infrastructure.neo4j import SAGA_MUTATION_TIMEOUT_S

        return self.projection_lifecycle(commit_timeout_s=SAGA_MUTATION_TIMEOUT_S)

    def embedding_dimension_health(self, expected_dim: int) -> dict[str, object]:
        from menhir.infrastructure.embedding_dimensions import (
            embedding_dimension_health,
        )

        return embedding_dimension_health(self._store, expected_dim=expected_dim, use_cache=True)

    @property
    def embedded(self) -> bool:
        return False

    def client_read_timeout_seconds(self) -> float | None:
        probe = getattr(self._store, "client_read_timeout_seconds", None)
        if not callable(probe):
            raise GraphOperationNotImplemented(self.name, "connection.client_read_timeout")
        return probe()

    def subject_export_nodes(self, namespace: str | None) -> list[dict[str, Any]]:
        ns_node = _SUBJECT_EXPORT_NAMESPACE.format(var="n")
        node_rows = self._store.execute(
            f"""
            MATCH (n)
            WHERE {tenant_scope_cypher("n")} AND NOT n:{ERASED_RETRY_KEY_LABEL}
            RETURN coalesce(n.uuid, '') AS uuid, labels(n) AS labels,
                   {ns_node} AS namespace,
                   n.structure_role IS NOT NULL AS structural,
                   properties(n) AS properties
            """,
            tenant_scope_params(namespace or None),
        )
        return [dict(row) for row in node_rows]

    def erasure_fence_states(self) -> list[dict[str, Any]]:
        from menhir.infrastructure.withheld_memory import fetch_erasure_fence_states

        return fetch_erasure_fence_states(self._store)

    def subject_export_relationships(self, namespace: str | None) -> list[dict[str, Any]]:
        start_namespace = _SUBJECT_EXPORT_NAMESPACE.format(var="n")
        end_namespace = _SUBJECT_EXPORT_NAMESPACE.format(var="m")
        rel_rows = self._store.execute(
            f"""
            MATCH (n)-[r]->(m)
            WHERE {tenant_scope_cypher("n")} AND {tenant_scope_cypher("m")}
            RETURN type(r) AS type, coalesce(n.uuid, '') AS start_uuid,
                   coalesce(m.uuid, '') AS end_uuid,
                   {start_namespace} AS start_namespace,
                   {end_namespace} AS end_namespace,
                   properties(r) AS properties
            """,
            tenant_scope_params(namespace or None),
        )
        return [dict(row) for row in rel_rows]

    def list_merge_survivors(self) -> list[dict[str, Any]]:
        graph_rows = self._store.execute(
            """
            MATCH (s:Entity)
            WHERE s.merged_from IS NOT NULL AND size(s.merged_from) > 0
            RETURN s.uuid AS survivor_uuid,
                   s.merged_from AS merged_from,
                   coalesce(s.merge_audit, []) AS merge_audit
            """
        )
        return [dict(row) for row in graph_rows]

    def read_bench_graph_snapshot(self, namespace: str) -> dict[str, list[dict[str, Any]]]:
        from menhir.infrastructure.bench_graph_reads import read_bench_graph_snapshot

        return read_bench_graph_snapshot(self._store, namespace)

    def read_gate_fence(self, namespace_key: str) -> GateFence:
        from menhir.infrastructure.publish_fence import read_gate_fence

        return read_gate_fence(self._store, namespace_key)

    def check_publish_fence(self, claim: ClaimFence, gate: GateFence | None) -> None:
        from menhir.infrastructure.publish_fence import check_fence

        check_fence(self._store, claim, gate)

    def run_publish_fenced[T](
        self, claim: ClaimFence, gate: GateFence | None, call: Callable[[Any], T]
    ) -> T:
        from menhir.infrastructure.publish_fence import run_fenced_call

        return run_fenced_call(self._store, claim, gate, call)

    def requeue_fenced(self, claim: ClaimFence, reason: str) -> bool:
        from menhir.infrastructure.publish_fence import requeue_fenced

        return requeue_fenced(self._store, claim, reason)

    def erasure_fence(self) -> ErasureFenceRepository:
        from menhir.infrastructure.erasure_fence import ErasureFenceRepository

        store = self._store
        if not callable(getattr(store, "execute_write", None)):
            raise GraphOperationNotImplemented(self.name, "erasure_fence")
        return ErasureFenceRepository(store)

    def facet_graph_reader(self, *, namespace: str | None = None) -> FacetGraphReader:
        from menhir.infrastructure.facet_graph_reader import Neo4jFacetGraphReader

        return Neo4jFacetGraphReader(self._store, namespace=namespace)

    def suppressible_provenance(
        self, *, namespace: str, candidate_uuids: list[str]
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.typed_assertion_repository import (
            TypedAssertionRepository,
        )

        return TypedAssertionRepository(self._store).suppressible_provenance(
            namespace=namespace, candidate_uuids=candidate_uuids
        )

    def changed_values(
        self, *, namespace: str, episode_uuids: Collection[str] = (),
        memory_uuids: Collection[str] = (), assertion_ids: Collection[str] = (),
    ) -> dict[str, list[dict[str, Any]]]:
        from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository

        return TypedAssertionRepository(self._store).changed_values(
            namespace=namespace, episode_uuids=episode_uuids, memory_uuids=memory_uuids,
            assertion_ids=assertion_ids,
        )

    def find_conflict_scan_candidates(
        self, *, limit: int, cursor: str | None, namespace: str
    ) -> list[dict[str, Any]]:
        from menhir.domain.retention import canonical_tenant_cypher
        from menhir.infrastructure.cypher import Cypher

        query = (
            Cypher()
            .match("(n:Entity)")
            .where("n.scope = 'PERSISTENT'", "n.freshness <> 'GONE'", "n.conflict_group_id IS NULL")
            .where_if(cursor is not None, "n.uuid > $cursor")
            .where(tenant_scope_cypher("n"))
            .return_raw(
                "n.uuid AS uuid, n.name AS name, coalesce(n.summary, n.content, '') AS content, "
                f"{canonical_tenant_cypher('n')} AS namespace"
            )
            .order_by("n.uuid")
            .limit()
            .build()
        )
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        params.update(tenant_scope_params(namespace or None))
        return [dict(row) for row in self._store.execute(query, params=params)]

    def read_turn_evidence_roles(self, turn_ids: list[str]) -> dict[str, str]:
        if not turn_ids:
            return {}
        rows = self._store.execute(
            "MATCH (t:TurnEvidence) WHERE t.turn_id IN $ids "
            "RETURN t.turn_id AS turn_id, t.role AS role",
            params={"ids": turn_ids},
        )
        return {str(row["turn_id"]): str(row.get("role") or "").strip().lower() for row in rows}

    def list_project_identity_candidates(self) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self._store.execute(
                """
                MATCH (p:Entity {structure_role: 'project'})
                WHERE p.root_path IS NOT NULL AND p.structure_project_id IS NOT NULL
                OPTIONAL MATCH (n:Entity {structure_project_id: p.structure_project_id})
                WHERE coalesce(n.structure_role, '') <> 'removed_file'
                RETURN p.structure_project_id AS id, p.structure_project AS name,
                       p.root_path AS root, toString(p.last_accessed) AS last_scan, count(n) AS entities
                """,
                {},
            )
        ]

    def lookup_project_root_binding(
        self, root_path: str, host: str | None = None
    ) -> RootBinding | None:
        from menhir.infrastructure.project_identity_binding import root_binding

        return root_binding(self._store, root_path, host=host)

    def active_project_id_for_root(self, root_path: str, host: str | None = None) -> str | None:
        from menhir.infrastructure.project_identity_binding import binding_for_root

        return binding_for_root(self._store, root_path, host=host)

    def replay_source_access(self, queue_uuid: str, twin_uuid: str) -> dict[str, Any]:
        rows = self._store.execute(
            "OPTIONAL MATCH (q:Episodic {uuid: $q}) OPTIONAL MATCH (t:Episodic {uuid: $t}) "
            "RETURN q.erased_at AS qe, q.processing_substage AS qs, t.erased_at AS te, "
            "t.processing_substage AS ts, t.ingest_graphiti_publish_seq AS seq, t.uuid AS tu",
            params={"q": queue_uuid, "t": twin_uuid},
        )
        return dict(rows[0]) if rows else {}

    def replay_published_sources(self, namespace: str) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self._store.execute(
            f"MATCH (t:Episodic) WHERE {tenant_scope_cypher('t')} "
            "AND t.ingest_graphiti_publish_seq IS NOT NULL "
            "OPTIONAL MATCH (q:Episodic) WHERE q.resolved_episode_uuid = t.uuid "
            "RETURN properties(t) AS twin, properties(q) AS queue ORDER BY t.ingest_graphiti_publish_seq",
            params=tenant_scope_params(namespace),
        )
        return [dict(row) for row in rows]

    def count_replay_erased_twins(self, namespace: str) -> int:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self._store.execute(
            f"MATCH (t:Episodic) WHERE {tenant_scope_cypher('t')} "
            "AND t.processing_substage = 'deleted_by_user' RETURN count(t) AS n",
            params=tenant_scope_params(namespace),
        )
        return int(rows[0]["n"]) if rows else 0

    def replay_admitted_turns(self, queue_uuid: str) -> tuple[dict[str, Any], ...]:
        rows = self._store.execute(
            "MATCH (:Episodic {uuid: $u})-[:ADMITTED_ON]->(t:TurnEvidence) RETURN properties(t) AS t",
            params={"u": queue_uuid},
        )
        return tuple(dict(row["t"]) for row in rows)

    def replay_target_is_empty(self) -> bool:
        rows = self._store.execute("MATCH (n) RETURN count(n) AS n")
        return bool(rows) and not rows[0]["n"]

    def replay_target_has_twin(self, twin_uuid: str, *, migrated: bool) -> bool:
        marker = "migrated_from" if migrated else "replayed_from"
        rows = self._store.execute(
            f"MATCH (t:Episodic {{uuid: $u}}) WHERE t.ingest_graphiti_{marker} "
            "IS NOT NULL RETURN count(t) AS n",
            params={"u": twin_uuid},
        )
        return bool(rows and rows[0]["n"])

    def replay_semantic_nodes(self, namespace: str) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self._store.execute(
            f"MATCH (n) WHERE {tenant_scope_cypher('n')} AND NOT n:{ERASED_RETRY_KEY_LABEL} "
            "RETURN labels(n) AS labels, properties(n) AS node",
            params=tenant_scope_params(namespace),
        )
        return [dict(row) for row in rows]

    def replay_semantic_edges(self, namespace: str) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self._store.execute(
            f"MATCH (a)-[r]->(b) WHERE {tenant_scope_cypher('a')} "
            "RETURN type(r) AS type, a.uuid AS a, b.uuid AS b, properties(r) AS rel",
            params=tenant_scope_params(namespace),
        )
        return [dict(row) for row in rows]

    def prepare_replay_seed(
        self, episode: Mapping[str, Any], turns: tuple[Mapping[str, Any], ...]
    ) -> tuple[dict[str, Any], tuple[Mapping[str, Any], ...]]:
        from menhir.domain.temporal import parse_iso8601

        def typed(value: Any) -> Any:
            if not isinstance(value, str):
                return value
            instant = parse_iso8601(value)
            if instant is None:
                raise ValueError("Invalid ISO timestamp in replay seed")
            return instant

        return (
            map_replay_instants(episode, REPLAY_SEED_INSTANTS, typed),
            tuple(map_replay_instants(turn, REPLAY_TURN_INSTANTS, typed) for turn in turns),
        )

    def replay_queue_link_state(self, queue_uuid: str) -> str | None:
        """The queue node's state when its publish already linked a twin, else None (read-only)."""
        rows = self._store.execute(
            "MATCH (n:Episodic {uuid: $u}) WHERE n.resolved_episode_uuid IS NOT NULL "
            "RETURN coalesce(n.processing_state, 'UNKNOWN') AS state",
            params={"u": queue_uuid},
        )
        return str(rows[0]["state"]) if rows else None

    def reset_incomplete_replay_episode(self, queue_uuid: str) -> None:
        # Recorded before the delete (#895): a crash before the re-create would lose the uuids.
        rows = self._store.execute(
            "MATCH (n:Episodic {uuid: $u}) WHERE n.resolved_episode_uuid IS NULL "
            f"RETURN n.uuid AS uuid, {fence_key_cypher('n')} AS fence_key, "
            "n.reserved_twin_uuids AS reserved_twin_uuids",
            params={"u": queue_uuid},
        )
        if not rows:
            return
        record_departures(departures_for_rows(rows))
        self._store.execute(
            "MATCH (n:Episodic {uuid: $u}) WHERE n.resolved_episode_uuid IS NULL DETACH DELETE n",
            params={"u": queue_uuid},
        )

    def restore_replay_episode_metadata(
        self, queue_uuid: str, carried: dict[str, Any], turns: tuple[Mapping[str, Any], ...]
    ) -> None:
        if carried:
            self._store.execute(
                "MATCH (n:Episodic {uuid: $u}) SET n += $props", params={"u": queue_uuid, "props": carried}
            )
        for turn in turns:
            self._store.execute(
                "MATCH (n:Episodic {uuid: $u}) MERGE (t:TurnEvidence {turn_id: $turn_id}) "
                "SET t += $props MERGE (n)-[:ADMITTED_ON]->(t)",
                params={"u": queue_uuid, "turn_id": turn["turn_id"], "props": dict(turn)},
            )

    def read_replay_output(self, queue_uuid: str, twin_uuid: str) -> tuple[str | None, str | None]:
        rows = self._store.execute(
            "MATCH (q:Episodic {uuid: $q}) OPTIONAL MATCH (t:Episodic {uuid: $t}) "
            "RETURN t.ingest_graphiti_output_sha256 AS out, q.processing_state AS state",
            params={"q": queue_uuid, "t": twin_uuid},
        )
        return (rows[0].get("out"), rows[0].get("state")) if rows else (None, None)

    def reextract_queue_state(self, queue_uuid: str) -> dict[str, Any] | None:
        """In-place re-extraction (#469): where one queue node stands. None when it is gone."""
        rows = self._store.execute(
            "MATCH (q:Episodic {uuid: $u}) RETURN q.processing_state AS state, "
            "q.resolved_episode_uuid AS resolved, q.reextract_run_id AS run_id, "
            "coalesce(q.reextracted_from, []) AS reextracted_from",
            params={"u": queue_uuid},
        )
        return dict(rows[0]) if rows else None

    def reextract_run_queues(self, namespace: str, run_id: str) -> list[dict[str, Any]]:
        """Queue nodes run ``run_id`` detached in ``namespace`` (their old twin is gone)."""
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self._store.execute(
            f"MATCH (q:Episodic) WHERE {tenant_scope_cypher('q')} "
            "AND q.reextract_run_id = $run_id RETURN properties(q) AS queue",
            params={**tenant_scope_params(namespace), "run_id": run_id},
        )
        return [dict(row["queue"]) for row in rows]

    def namespace_entity_scopes(self, namespace: str) -> dict[str, int]:
        """``{scope: count}`` of the entities ``promote_namespace_scope`` would touch."""
        from menhir.domain.namespace import namespace_to_group_id
        from menhir.infrastructure.build_report_queries import ENTITY_SCOPE_COUNT_QUERY

        rows = self._store.execute(
            ENTITY_SCOPE_COUNT_QUERY, params={"ns": namespace_to_group_id(namespace)}
        )
        return {str(row["scope"]): int(row["c"]) for row in rows}
