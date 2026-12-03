"""Single backend selection seam and abstract repository factory for Menhir graph storage.

All backend-specific repository implementations live in two self-contained packages:
- ``menhir.infrastructure.neo4j_backend``  (pure Neo4j; zero FalkorDB imports or branches)
- ``menhir.infrastructure.falkor_backend`` (pure FalkorDBLite; zero Neo4j driver/Cypher imports)

This module owns backend selection for application callers.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from menhir.domain.facet_candidate_source import FacetGraphReader
    from menhir.infrastructure.erasure_fence import ErasureFenceRepository
    from menhir.infrastructure.project_identity_binding import RootBinding
    from menhir.infrastructure.publish_fence import ClaimFence, GateFence


# Match the namespace precedence used by merge eligibility and tenancy predicates.
_SUBJECT_EXPORT_NAMESPACE = "coalesce({var}.namespace, {var}.group_id, 'default')"

class GraphOperationNotImplemented(NotImplementedError):
    """The selected backend has no implementation for a named graph operation."""

    def __init__(self, backend: str, operation: str) -> None:
        self.backend = backend
        self.operation = operation
        super().__init__(f"{backend} does not implement {operation}")


class GraphBackend(ABC):
    """Abstract factory producing a cohesive, self-contained repository family for one graph engine."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Short canonical backend name ('neo4j' or 'falkor')."""

    @property
    @abstractmethod
    def store(self) -> Any:
        """Underlying graph driver/repository handle."""

    @abstractmethod
    def todos(self) -> Any: ...

    @abstractmethod
    def artifacts(self) -> Any: ...

    @abstractmethod
    def work_artifacts(self) -> Any: ...

    @abstractmethod
    def personal_memory(self) -> Any: ...

    @abstractmethod
    def candidates(self) -> Any: ...

    @abstractmethod
    def verifiers(self) -> Any: ...

    @abstractmethod
    def reversion(self) -> Any: ...

    @abstractmethod
    def episode_maintenance(self) -> Any: ...

    def erasure_derived_preview(
        self, erased_uuids: list[str], *, twin_found: bool | None = None
    ) -> dict[str, object]:
        """Classify derived graph data before the erasure coordinator seals the targets."""
        raise GraphOperationNotImplemented(self.name, "episodes.erasure_derived_preview")

    def close(self) -> None:
        self.store.close()

    def build_graphiti_driver(self) -> Any:
        raise GraphOperationNotImplemented(self.name, "connection.graphiti_driver")

    def prepare_runtime(self) -> None:
        """Run backend-specific recovery before starting graph writers."""

    def scheduler_projection_lifecycle(self) -> Any:
        from menhir.infrastructure.neo4j import SAGA_MUTATION_TIMEOUT_S

        return self.projection_lifecycle(commit_timeout_s=SAGA_MUTATION_TIMEOUT_S)

    def embedding_dimension_health(self, expected_dim: int) -> dict[str, object]:
        from menhir.infrastructure.embedding_dimensions import (
            embedding_dimension_health,
        )

        return embedding_dimension_health(self.store, expected_dim=expected_dim, use_cache=True)

    def client_read_timeout_seconds(self) -> float | None:
        probe = getattr(self.store, "client_read_timeout_seconds", None)
        if not callable(probe):
            raise GraphOperationNotImplemented(self.name, "connection.client_read_timeout")
        return probe()

    def snapshot_store_identity(self) -> tuple[str, str | None] | None:
        raise GraphOperationNotImplemented(self.name, "snapshot.store_identity")

    def subject_export_nodes(self, namespace: str | None) -> list[dict[str, Any]]:
        ns_node = _SUBJECT_EXPORT_NAMESPACE.format(var="n")
        node_rows = self.store.execute(
            f"""
            MATCH (n)
            {f"WHERE {ns_node} = $namespace" if namespace else ""}
            RETURN coalesce(n.uuid, '') AS uuid, labels(n) AS labels,
                   {ns_node} AS namespace,
                   n.structure_role IS NOT NULL AS structural,
                   properties(n) AS properties
            """,
            {"namespace": namespace} if namespace else {},
        )
        return [dict(row) for row in node_rows]

    def subject_export_relationships(self, namespace: str | None) -> list[dict[str, Any]]:
        start_namespace = _SUBJECT_EXPORT_NAMESPACE.format(var="n")
        end_namespace = _SUBJECT_EXPORT_NAMESPACE.format(var="m")
        ns_pair = f"{start_namespace} = $namespace AND {end_namespace} = $namespace"
        rel_rows = self.store.execute(
            f"""
            MATCH (n)-[r]->(m)
            {f"WHERE {ns_pair}" if namespace else ""}
            RETURN type(r) AS type, coalesce(n.uuid, '') AS start_uuid,
                   coalesce(m.uuid, '') AS end_uuid,
                   {start_namespace} AS start_namespace,
                   {end_namespace} AS end_namespace,
                   properties(r) AS properties
            """,
            {"namespace": namespace} if namespace else {},
        )
        return [dict(row) for row in rel_rows]

    def list_merge_survivors(self) -> list[dict[str, Any]]:
        graph_rows = self.store.execute(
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

        return read_bench_graph_snapshot(self.store, namespace)

    def read_gate_fence(self, namespace_key: str) -> GateFence:
        from menhir.infrastructure.publish_fence import read_gate_fence

        return read_gate_fence(self.store, namespace_key)

    def check_publish_fence(self, claim: ClaimFence, gate: GateFence | None) -> None:
        from menhir.infrastructure.publish_fence import check_fence

        check_fence(self.store, claim, gate)

    def run_publish_fenced[T](
        self, claim: ClaimFence, gate: GateFence | None, call: Callable[[Any], T]
    ) -> T:
        from menhir.infrastructure.publish_fence import run_fenced_call

        return run_fenced_call(self.store, claim, gate, call)

    def requeue_fenced(self, claim: ClaimFence, reason: str) -> bool:
        from menhir.infrastructure.publish_fence import requeue_fenced

        return requeue_fenced(self.store, claim, reason)

    def erasure_fence(self) -> ErasureFenceRepository:
        from menhir.infrastructure.erasure_fence import ErasureFenceRepository

        store = self.store
        if not callable(getattr(store, "execute_write", None)):
            raise GraphOperationNotImplemented(self.name, "erasure.fence")
        return ErasureFenceRepository(store)

    def facet_graph_reader(self) -> FacetGraphReader:
        from menhir.infrastructure.facet_graph_reader import Neo4jFacetGraphReader

        return Neo4jFacetGraphReader(self.store)

    def suppressible_provenance(
        self, *, namespace: str, candidate_uuids: list[str]
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.typed_assertion_repository import (
            TypedAssertionRepository,
        )

        return TypedAssertionRepository(self.store).suppressible_provenance(
            namespace=namespace, candidate_uuids=candidate_uuids
        )

    def find_conflict_scan_candidates(
        self, *, limit: int, cursor: str | None, namespace: str
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.cypher import Cypher

        query = (
            Cypher()
            .match("(n:Entity)")
            .where("n.scope = 'PERSISTENT'", "n.freshness <> 'GONE'", "n.conflict_group_id IS NULL")
            .where_if(cursor is not None, "n.uuid > $cursor")
            .where_if(bool(namespace), "coalesce(n.namespace, 'default') = $namespace")
            .return_raw(
                "n.uuid AS uuid, n.name AS name, coalesce(n.summary, n.content, '') AS content, "
                "coalesce(n.namespace, 'default') AS namespace"
            )
            .order_by("n.uuid")
            .limit()
            .build()
        )
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        if namespace:
            params["namespace"] = namespace
        return [dict(row) for row in self.store.execute(query, params=params)]

    def read_turn_evidence_roles(self, turn_ids: list[str]) -> dict[str, str]:
        if not turn_ids:
            return {}
        rows = self.store.execute(
            "MATCH (t:TurnEvidence) WHERE t.turn_id IN $ids "
            "RETURN t.turn_id AS turn_id, t.role AS role",
            params={"ids": turn_ids},
        )
        return {str(row["turn_id"]): str(row.get("role") or "").strip().lower() for row in rows}

    def list_project_identity_candidates(self) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.store.execute(
                """
                MATCH (p:Entity {structure_role: 'project'})
                WHERE p.root_path IS NOT NULL AND p.structure_project_id IS NOT NULL
                OPTIONAL MATCH (n:Entity {structure_project_id: p.structure_project_id})
                RETURN p.structure_project_id AS id, p.structure_project AS name,
                       p.root_path AS root, toString(p.last_accessed) AS last_scan, count(n) AS entities
                """,
                {},
            )
        ]

    def lookup_project_root_binding(self, root_path: str) -> RootBinding | None:
        from menhir.infrastructure.project_identity_binding import root_binding

        return root_binding(self.store, root_path)

    def active_project_id_for_root(self, root_path: str) -> str | None:
        from menhir.infrastructure.project_identity_binding import binding_for_root

        return binding_for_root(self.store, root_path)

    def replay_source_access(self, queue_uuid: str, twin_uuid: str) -> dict[str, Any]:
        rows = self.store.execute(
            "OPTIONAL MATCH (q:Episodic {uuid: $q}) OPTIONAL MATCH (t:Episodic {uuid: $t}) "
            "RETURN q.erased_at AS qe, q.processing_substage AS qs, t.erased_at AS te, "
            "t.processing_substage AS ts, t.ingest_graphiti_publish_seq AS seq, t.uuid AS tu",
            params={"q": queue_uuid, "t": twin_uuid},
        )
        return dict(rows[0]) if rows else {}

    def replay_published_sources(self, namespace: str) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self.store.execute(
            f"MATCH (t:Episodic) WHERE {tenant_scope_cypher('t')} "
            "AND t.ingest_graphiti_publish_seq IS NOT NULL "
            "OPTIONAL MATCH (q:Episodic) WHERE q.resolved_episode_uuid = t.uuid "
            "RETURN properties(t) AS twin, properties(q) AS queue ORDER BY t.ingest_graphiti_publish_seq",
            params=tenant_scope_params(namespace),
        )
        return [dict(row) for row in rows]

    def count_replay_erased_twins(self, namespace: str) -> int:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self.store.execute(
            f"MATCH (t:Episodic) WHERE {tenant_scope_cypher('t')} "
            "AND t.processing_substage = 'deleted_by_user' RETURN count(t) AS n",
            params=tenant_scope_params(namespace),
        )
        return int(rows[0]["n"])

    def replay_admitted_turns(self, queue_uuid: str) -> tuple[dict[str, Any], ...]:
        rows = self.store.execute(
            "MATCH (:Episodic {uuid: $u})-[:ADMITTED_ON]->(t:TurnEvidence) RETURN properties(t) AS t",
            params={"u": queue_uuid},
        )
        return tuple(dict(row["t"]) for row in rows)

    def replay_target_is_empty(self) -> bool:
        return not self.store.execute("MATCH (n) RETURN count(n) AS n")[0]["n"]

    def replay_target_has_twin(self, twin_uuid: str, *, migrated: bool) -> bool:
        marker = "migrated_from" if migrated else "replayed_from"
        rows = self.store.execute(
            f"MATCH (t:Episodic {{uuid: $u}}) WHERE t.ingest_graphiti_{marker} "
            "IS NOT NULL RETURN count(t) AS n",
            params={"u": twin_uuid},
        )
        return bool(rows and rows[0]["n"])

    def replay_semantic_nodes(self, namespace: str) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self.store.execute(
            f"MATCH (n) WHERE {tenant_scope_cypher('n')} "
            "RETURN labels(n) AS labels, properties(n) AS node",
            params=tenant_scope_params(namespace),
        )
        return [dict(row) for row in rows]

    def replay_semantic_edges(self, namespace: str) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self.store.execute(
            f"MATCH (a)-[r]->(b) WHERE {tenant_scope_cypher('a')} "
            "RETURN type(r) AS type, a.uuid AS a, b.uuid AS b, properties(r) AS rel",
            params=tenant_scope_params(namespace),
        )
        return [dict(row) for row in rows]

    def reset_incomplete_replay_episode(self, queue_uuid: str) -> None:
        self.store.execute(
            "MATCH (n:Episodic {uuid: $u}) WHERE n.resolved_episode_uuid IS NULL DETACH DELETE n",
            params={"u": queue_uuid},
        )

    def restore_replay_episode_metadata(
        self, queue_uuid: str, carried: dict[str, Any], turns: tuple[Mapping[str, Any], ...]
    ) -> None:
        if carried:
            self.store.execute(
                "MATCH (n:Episodic {uuid: $u}) SET n += $props", params={"u": queue_uuid, "props": carried}
            )
        for turn in turns:
            self.store.execute(
                "MATCH (n:Episodic {uuid: $u}) MERGE (t:TurnEvidence {turn_id: $turn_id}) "
                "SET t += $props MERGE (n)-[:ADMITTED_ON]->(t)",
                params={"u": queue_uuid, "turn_id": turn["turn_id"], "props": dict(turn)},
            )

    def read_replay_output(self, queue_uuid: str, twin_uuid: str) -> tuple[str | None, str | None]:
        rows = self.store.execute(
            "MATCH (q:Episodic {uuid: $q}) OPTIONAL MATCH (t:Episodic {uuid: $t}) "
            "RETURN t.ingest_graphiti_output_sha256 AS out, q.processing_state AS state",
            params={"q": queue_uuid, "t": twin_uuid},
        )
        return (rows[0].get("out"), rows[0].get("state")) if rows else (None, None)

    @abstractmethod
    def typed_assertion_repairs(self) -> Any: ...

    @abstractmethod
    def view_projection_repairs(self) -> Any: ...

    @abstractmethod
    def project_identity_bindings(self) -> Any: ...

    @abstractmethod
    def publication_intents(
        self,
        *,
        tombstone_digests: Any = None,
        artifact_manifests: Any = None,
    ) -> Any: ...

    @abstractmethod
    def count_decisions(self) -> Any: ...

    @abstractmethod
    def turn_evidence(self) -> Any: ...

    @abstractmethod
    def build_reports(self) -> Any: ...

    @abstractmethod
    def consolidation(self) -> Any: ...

    @abstractmethod
    def projection_lifecycle(self, *, commit_timeout_s: float | None = None) -> Any: ...

    @abstractmethod
    def read_snapshot_receipts(
        self,
        namespaces: list[str],
        *,
        max_embedding_failures: int,
        embedding_model: str | None = None,
    ) -> tuple[Any, Any]: ...

    def resolve_structural_entities(
        self,
        project: str | list[str] | None,
        file_paths: list[str],
        *,
        limit: int | None = 50,
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "structural.resolve_structural_entities")

    def create_anchor_edges(
        self,
        memory_uuid: str | list[str],
        structural_uuids: list[str],
        *,
        confidence: float = 0.9,
        source: str = "structural_anchoring",
        max_edges: int = 256,
    ) -> int:
        raise GraphOperationNotImplemented(self.name, "structural.create_anchor_edges")

    def mark_structure_files_dirty(
        self,
        paths: list[str],
        project: str | None,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> int:
        raise GraphOperationNotImplemented(self.name, "structural.mark_structure_files_dirty")

    def mark_structure_files_dirty_unknown_project(
        self,
        paths: list[str],
        project: str,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> tuple[bool, int]:
        raise GraphOperationNotImplemented(
            self.name, "structural.mark_structure_files_dirty_unknown_project"
        )

    def fetch_memory_by_uuid(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Find one entity or episode, optionally scoped to a namespace."""
        from menhir.infrastructure.cypher import Cypher, MEMORY_RETURN_FIELDS

        where = ["(n:Entity OR n:Episodic)", "n.uuid = $node_uuid"]
        params: dict[str, Any] = {"node_uuid": node_uuid}
        if namespace is not None and str(namespace).strip():
            # Legacy null and blank namespaces both belong to the default silo.
            where.append(
                "(coalesce(n.namespace, 'default') = $namespace"
                " OR ($namespace = 'default' AND n.namespace = ''))"
            )
            params["namespace"] = str(namespace).strip()
        query = (
            Cypher().match("(n)").where(*where).return_fields(MEMORY_RETURN_FIELDS).limit("1").build()
        )
        rows = self.store.execute(query, params=params)
        return rows[0] if rows else None

    def fetch_linked_entities_for_episode(self, episode_uuid: str) -> list[dict[str, str]]:
        """Find real entities linked to an episode or its admission turn, including its twin."""
        rows = self._fetch_linked_entity_rows(episode_uuid)
        return [
            {"uuid": str(row["uuid"]), "name": str(row.get("name") or "")}
            for row in rows
            if row.get("uuid") and not (row.get("is_view") or row.get("is_quantstate") or row.get("view_kind"))
        ]

    def _fetch_linked_entity_rows(self, episode_uuid: str) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "episodes.fetch_linked_entities_for_episode")

    def lookup_entities_by_normalized_names(
        self, namespace: str, spellings: list[str],
    ) -> list[dict[str, str]]:
        """Exact same-namespace :Entity lookup by bounded normalized name spellings."""
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
        from menhir.infrastructure.cypher import non_derived_view_cypher

        safe_spellings = [s for s in (spellings or []) if isinstance(s, str) and s.strip()]
        if not (namespace and namespace.strip()) or not safe_spellings:
            return []
        rows = self.store.execute(
            f"""
            MATCH (n:Entity)
            WHERE {tenant_scope_cypher("n")}
              AND toLower(trim(n.name)) IN $spellings
              AND n.uuid IS NOT NULL AND trim(toString(n.uuid)) <> ''
              AND {non_derived_view_cypher("n")}
            RETURN DISTINCT n.uuid AS uuid, n.name AS name,
                   coalesce(n.is_view, false) AS is_view,
                   coalesce(n.is_quantstate, false) AS is_quantstate,
                   n.view_kind AS view_kind
            """,
            params={
                **tenant_scope_params(namespace),
                "spellings": [s.strip() for s in safe_spellings],
            },
        )
        out: list[dict[str, str]] = []
        for row in rows:
            if not row.get("uuid"):
                continue
            if row.get("is_view") or row.get("is_quantstate") or row.get("view_kind"):
                continue
            out.append({"uuid": str(row["uuid"]), "name": str(row.get("name") or "")})
        return out

    def get_project_root_path(self, project_name: str) -> str | None:
        """Read the last scanned root. A cross-project reference alone has no root."""
        rows = self.store.execute(
            """
            MATCH (n:Entity {structure_project: $name, structure_role: 'project'})
            RETURN n.root_path AS root_path
            """,
            {"name": project_name},
        )
        return str(rows[0]["root_path"]) if rows and rows[0].get("root_path") else None

    def list_structure_projects(self) -> list[dict[str, Any]]:
        """Return all ingested structural project entities."""
        rows = self.store.execute(
            """
            MATCH (n:Entity {structure_role: 'project'})
            RETURN n.structure_project AS name, n.content AS description,
                   coalesce(properties(n)['stack'], '') AS stack,
                   coalesce(properties(n)['root_path'], '') AS root_path,
                   properties(n)['files_eligible'] AS files_eligible,
                   properties(n)['files_indexed'] AS files_indexed,
                   coalesce(properties(n)['partial_index'], false) AS partial_index
            ORDER BY name
            """,
        )
        return [
            {
                "name": str(r["name"]),
                "description": str(r.get("description", "")),
                "stack": str(r.get("stack", "")),
                "root_path": str(r.get("root_path", "")),
                "files_eligible": r.get("files_eligible"),
                "files_indexed": r.get("files_indexed"),
                "partial_index": bool(r.get("partial_index")),
            }
            for r in rows
            if r.get("name")
        ]

    def list_orphan_structure_projects(self) -> list[dict[str, Any]]:
        """Return structure_project values that have entities but no project entity."""
        rows = self.store.execute(
            """
            MATCH (n:Entity)
            WHERE n.structure_project IS NOT NULL
            WITH n.structure_project AS name,
                 collect(DISTINCT n.structure_role) AS roles,
                 count(*) AS entities
            WHERE NOT ('project' IN roles)
            RETURN name, entities
            ORDER BY entities DESC, name
            """,
        )
        return [
            {"name": str(r["name"]), "entities": int(r.get("entities", 0))}
            for r in rows
        ]

    def query_symbols(self, project: str, path: str = "") -> dict[str, Any]:
        """Return symbols for a normalized file path, directory prefix (trailing /), or whole project."""
        if not path:
            sym_rows = self.store.execute(
                """
                MATCH (sym:Entity {structure_project: $p, structure_role: 'symbol'})
                RETURN sym.name AS name, sym.symbol_kind AS kind,
                       sym.symbol_signature AS sig, sym.content AS doc,
                       sym.symbol_line AS line, sym.symbol_parent AS parent,
                       sym.symbol_decorator AS decorator,
                       sym.structure_path AS fqpath
                ORDER BY sym.structure_path, sym.symbol_line
                """,
                {"p": project},
            )
            trunc_rows = self.store.execute(
                """
                MATCH (f:Entity {structure_project: $p, symbols_truncated: true})
                RETURN count(f) > 0 AS any_truncated
                """,
                {"p": project},
            )
        elif path.endswith("/"):
            sym_rows = self.store.execute(
                """
                MATCH (sym:Entity {structure_project: $p, structure_role: 'symbol'})
                WHERE sym.structure_path STARTS WITH $prefix
                RETURN sym.name AS name, sym.symbol_kind AS kind,
                       sym.symbol_signature AS sig, sym.content AS doc,
                       sym.symbol_line AS line, sym.symbol_parent AS parent,
                       sym.symbol_decorator AS decorator,
                       sym.structure_path AS fqpath
                ORDER BY sym.structure_path, sym.symbol_line
                """,
                {"p": project, "prefix": path},
            )
            trunc_rows = self.store.execute(
                """
                MATCH (f:Entity {structure_project: $p, symbols_truncated: true})
                WHERE f.structure_path STARTS WITH $prefix
                RETURN count(f) > 0 AS any_truncated
                """,
                {"p": project, "prefix": path},
            )
        else:
            sym_rows = self.store.execute(
                """
                MATCH (sym:Entity {structure_project: $p, structure_role: 'symbol'})
                WHERE sym.structure_path STARTS WITH $prefix
                RETURN sym.name AS name, sym.symbol_kind AS kind,
                       sym.symbol_signature AS sig, sym.content AS doc,
                       sym.symbol_line AS line, sym.symbol_parent AS parent,
                       sym.symbol_decorator AS decorator,
                       sym.structure_path AS fqpath
                ORDER BY sym.symbol_line
                """,
                {"p": project, "prefix": path + "::"},
            )
            trunc_rows = self.store.execute(
                """
                MATCH (f:Entity {structure_project: $p, structure_path: $file_path})
                RETURN coalesce(f.symbols_truncated, false) AS any_truncated
                """,
                {"p": project, "file_path": path},
            )

        symbols = [
            {
                "name": str(r.get("name", "")),
                "kind": str(r.get("kind", "")),
                "sig": str(r.get("sig", "")),
                "doc": str(r.get("doc", "")),
                "line": int(r["line"]) if r.get("line") is not None else 0,
                "parent": str(r.get("parent", "")),
                "decorator": str(r.get("decorator", "")),
            }
            for r in sym_rows
        ]
        any_truncated = (
            bool(trunc_rows[0].get("any_truncated", False)) if trunc_rows else False
        )
        return {"symbols": symbols, "truncated": any_truncated}

    def list_dirty_files(
        self, *, project: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Files currently marked dirty by a filesystem/tool event."""
        rows = self.store.execute(
            """
            MATCH (f:Entity {structure_role: 'file'})
            WHERE f.structure_dirty = true
              AND ($project IS NULL OR f.structure_project = $project)
            RETURN f.structure_project AS project, f.structure_path AS path,
                   toString(f.dirty_at) AS dirty_at, f.last_event_op AS operation,
                   f.last_event_source_client AS source_client
            ORDER BY f.dirty_at DESC
            LIMIT $limit
            """,
            params={"project": project, "limit": int(limit)},
        )
        return [dict(r) for r in rows]

    def stale_anchored_memories(
        self,
        *,
        project: str | None = None,
        limit: int = 200,
        namespace: str | None = None,
        memory_uuids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "structural.stale_anchored_memories")

    def count_pending_episodes(self, session_id: str | None = None) -> int:
        """Count SESSION-scoped episodes currently in PENDING or ENRICHING state."""
        from menhir.infrastructure.cypher import Cypher

        params: dict[str, Any] = {}
        if session_id is not None:
            params["session_id"] = session_id
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where("n.scope = 'SESSION'", "n.processing_state IN ['PENDING', 'ENRICHING']")
            .where_if(session_id is not None, "n.session_id = $session_id")
            .return_raw("count(n) AS pending")
            .build()
        )
        rows = self.store.execute(query, params=params)
        return int(rows[0].get("pending", 0)) if rows else 0

    def fetch_recent_memories(
        self, limit: int = 10, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_recent_memories")

    def fetch_flagged_memories(
        self,
        limit: int = 10,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_flagged_memories")

    def fetch_flagged_pin_counts(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> dict[str, int]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_flagged_pin_counts")

    def fetch_flagged_memory_bootstrap_version(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> str:
        raise GraphOperationNotImplemented(
            self.name, "queries.fetch_flagged_memory_bootstrap_version"
        )

    def search_episode_embeddings(
        self,
        query_vector: list[float],
        *,
        limit: int = 10,
        namespace: str | None = None,
        model: str | None = None,
        subject_uuid: str | None = None,
        resolved_only: bool = False,
        sources: Any = None,
        include_retired: bool = False,
        vector_catalog: Any = None,
    ) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.search_episode_embeddings")

    def fetch_temporal_facts(
        self, node_uuids: list[str], *, namespace: str | None = None
    ) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_temporal_facts")

    def fetch_candidate_metadata(self, node_uuids: list[str]) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_candidate_metadata")

    def fetch_candidate_fact_edges(self, node_uuids: list[str]) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_candidate_fact_edges")

    def search_assertion_embeddings(
        self,
        query_vector: list[float],
        *,
        limit: int = 50,
        namespaces: list[str] | None = None,
        vector_catalog: Any = None,
    ) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.search_assertion_embeddings")

    def fetch_assertion_candidate_metadata(
        self, assertion_ids: list[str]
    ) -> list[dict[str, object]]:
        """Hydrate scoring/display fields for surfaced :TypedAssertion observations by id."""
        if not assertion_ids:
            return []
        return self.store.execute(
            """
            MATCH (a:TypedAssertion)
            WHERE a.assertion_id IN $ids
              AND NOT coalesce(a.superseded, false)
              AND NOT coalesce(a.binding_pending, false)
            RETURN a.assertion_id AS assertion_id, a.stated_span AS stated_span,
                   a.subject_uuid AS subject_uuid, a.subject_display AS subject_display,
                   a.attribute AS attribute, a.scope AS scope, a.value_kind AS value_kind,
                   a.unit AS unit, a.namespace AS namespace, a.evidence_tier AS evidence_tier,
                   a.operation AS operation, a.value AS value, toString(a.valid_at) AS valid_at
            """,
            params={"ids": list(assertion_ids)},
        )

    def fetch_candidate_provenance(self, node_uuids: list[str]) -> list[dict[str, object]]:
        """Raw per-candidate provenance for the frontier oracle/warden path (evidence + scope)."""
        if not node_uuids:
            return []
        query = """
            MATCH (n:Entity) WHERE n.uuid IN $uuids
            WITH n,
                 [ (n)-[r]-()
                   WHERE type(r) = $relates_to_type
                     AND r[$fact_key] IS NOT NULL AND trim(toString(r[$fact_key])) <> ''
                     AND NOT coalesce(r[$rederive_pending_key], false)
                     AND (
                       (coalesce(r.namespace, r.group_id, '') IN ['', 'default']
                        AND coalesce(n.namespace, n.group_id, '') IN ['', 'default'])
                       OR coalesce(r.namespace, r.group_id, '') = coalesce(n.namespace, n.group_id, '')
                     )
                   | {
                       valid_at: toString(r[$valid_at_key]),
                       invalid_at: toString(r[$invalid_at_key]),
                       expired_at: toString(r[$expired_at_key])
                     } ] AS _fe
            WITH n, _fe, [e IN _fe WHERE e.expired_at IS NULL] AS _active_fe
            RETURN n.uuid AS uuid,
                   [ (n)-[supported_by]->(ev:Evidence)
                     WHERE type(supported_by) = $supported_by_type
                     | ev[$evidence_kind_key] ] AS evidence_node_kinds,
                   [ (n)-[:ANCHORED_TO]->(st:Entity)
                     WHERE st.structure_role IS NOT NULL | st.structure_project ] AS anchor_projects,
                   [ (n)-[:ANCHORED_TO]->(st:Entity)
                     WHERE st.structure_role IS NOT NULL | st.structure_path ] AS anchor_paths,
                   [ (epi:Episodic)-[:MENTIONS]->(n) | epi.source ] AS episode_sources,
                   [ (wa)-[about_rel]->(n)
                     WHERE type(about_rel) = $about_type
                       AND $wa_label IN labels(wa)
                       AND (
                         (coalesce(wa[$wa_ns_key], '') IN ['', 'default']
                          AND coalesce(n.namespace, n.group_id, '') IN ['', 'default'])
                         OR coalesce(wa[$wa_ns_key], '') = coalesce(n.namespace, n.group_id, '')
                       )
                     | {
                         status: wa[$wa_status_key],
                         artifact_type: wa[$wa_type_key],
                         superseded_by: head([ (rep)-[sup_rel]->(wa)
                                               WHERE type(sup_rel) = $supersedes_type
                                                 AND $wa_label IN labels(rep)
                                               | rep[$wa_uuid_key] ])
                       } ] AS work_artifacts,
                   {
                     total: size(_fe),
                     active: size(_active_fe),
                     expired: size(_fe) - size(_active_fe),
                     valid_ats: CASE
                       WHEN size(_active_fe) > 0 AND size(_active_fe) <= 64
                            AND all(e IN _active_fe WHERE e.valid_at IS NOT NULL)
                       THEN [e IN _active_fe | e.valid_at]
                       ELSE []
                     END,
                     invalid_ats: CASE
                       WHEN size(_active_fe) > 0 AND size(_active_fe) <= 64
                            AND all(e IN _active_fe WHERE e.invalid_at IS NOT NULL)
                       THEN [e IN _active_fe | e.invalid_at]
                       ELSE []
                     END
                   } AS fact_temporal
        """
        return self.store.execute(
            query,
            params={
                "uuids": node_uuids,
                "relates_to_type": "RELATES_TO",
                "fact_key": "fact",
                "rederive_pending_key": "rederive_pending",
                "valid_at_key": "valid_at",
                "invalid_at_key": "invalid_at",
                "expired_at_key": "expired_at",
                "supported_by_type": "SUPPORTED_BY",
                "evidence_kind_key": "kind",
                "wa_label": "WorkArtifact",
                "about_type": "ABOUT",
                "supersedes_type": "SUPERSEDES",
                "wa_ns_key": "namespace",
                "wa_status_key": "status",
                "wa_type_key": "artifact_type",
                "wa_uuid_key": "artifact_uuid",
            },
        )

    def resolve_timeline_subject(
        self, *, subject: str, namespace: str | None
    ) -> list[dict[str, Any]]:
        """Resolve a subject thread anchor among visible non-View :Entity nodes in scope."""
        from menhir.domain.namespace import (
            namespace_spellings,
            tenant_scope_cypher,
            tenant_scope_params,
            tenant_scope_prefilter_cypher,
        )
        from menhir.domain.recall_visibility import default_recall_visibility_cypher
        from menhir.infrastructure.cypher import non_derived_view_cypher

        where = [
            "(n.uuid = $subject OR (n.name IS NOT NULL AND toLower(n.name) = toLower($subject)))",
            non_derived_view_cypher("n"),
            default_recall_visibility_cypher("n", include_retired=True),
        ]
        params: dict[str, Any] = {"subject": str(subject).strip(), "limit": 5}
        params.update(tenant_scope_params(namespace))
        if namespace_spellings(namespace) is not None:
            where.insert(0, tenant_scope_prefilter_cypher("n"))
        where.append(tenant_scope_cypher("n"))
        query = f"""
            MATCH (n:Entity)
            WHERE {" AND ".join(where)}
            RETURN n.uuid AS uuid, n.name AS name
            ORDER BY n.uuid
            LIMIT $limit
        """
        return self.store.execute(query, params=params)

    def list_pending_derived_rederive(self, limit: int) -> list[dict[str, Any]]:
        """Pending DerivedRederiveRepair nodes, oldest first; deferred items go behind the rest."""
        rows = self.store.execute(
            """
            MATCH (rr:DerivedRederiveRepair)
            WHERE rr.status = 'pending'
            RETURN rr.repair_key AS repair_key, rr.item_uuid AS item_uuid,
                   rr.item_kind AS item_kind, rr.namespace AS namespace,
                   coalesce(rr.attempts, 0) AS attempts
            ORDER BY coalesce(rr.deferred_at, rr.created_at) ASC, rr.repair_key ASC
            LIMIT $limit
            """,
            params={"limit": int(limit)},
        )
        return [dict(row) for row in rows]

    def load_derived_rederive_item(self, item_kind: str, item_uuid: str) -> dict[str, Any] | None:
        raise GraphOperationNotImplemented(self.name, "queries.load_derived_rederive_item")

    def fetch_result_provenance(
        self, uuids: list[str], namespace: str | None
    ) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_result_provenance")

    def fetch_node_receipts(self, node_uuid: str) -> dict[str, object] | None:
        """Receipts for one node: mentioning episodes, SUPPORTED_BY evidence, and ANCHORED_TO paths."""
        query = """
            MATCH (n:Entity {uuid: $uuid})
            OPTIONAL MATCH (epi:Episodic)-[:MENTIONS]->(n)
            OPTIONAL MATCH (receipt:Episodic)
              WHERE epi IS NOT NULL AND receipt.resolved_episode_uuid = epi.uuid
            WITH n,
                 [ e IN collect(
                     CASE WHEN epi IS NULL THEN null ELSE
                       {uuid: epi.uuid, source: epi.source, content: epi.content,
                        created_at: epi.created_at, episode_id: receipt.uuid}
                     END
                   ) WHERE e IS NOT NULL ] AS episodes
            RETURN n.uuid AS uuid,
                   coalesce(n['view_name'], n.name) AS name,
                   n.view_kind AS view_kind,
                   episodes,
                   [ (n)-[supported_by]->(ev:Evidence)
                     WHERE type(supported_by) = $supported_by_type
                     | {kind: ev[$evidence_kind_key], ref: ev[$evidence_ref_key]} ] AS evidence,
                   [ (n)-[:ANCHORED_TO]->(st:Entity)
                     WHERE st.structure_role IS NOT NULL | st.structure_path ] AS anchor_paths
        """
        rows = self.store.execute(
            query,
            params={
                "uuid": node_uuid,
                "supported_by_type": "SUPPORTED_BY",
                "evidence_kind_key": "kind",
                "evidence_ref_key": "ref",
            },
        )
        return dict(rows[0]) if rows else None

    def timeline_facts(
        self, *, episode_uuids: list[str], namespace: str | None
    ) -> dict[str, list[dict[str, Any]]]:
        """RELATES_TO facts attached to the page's episodes, grouped per episode."""
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
        from menhir.infrastructure.cypher import FACT_NOT_REDERIVE_PENDING

        safe_uuids = [u for u in episode_uuids if u][:50]
        if not safe_uuids:
            return {}
        query = f"""
            UNWIND $episode_uuids AS episode_uuid
            MATCH (ep:Episodic {{uuid: episode_uuid}})-[:MENTIONS]->(:Entity)
                  -[r:RELATES_TO]-(:Entity)
            WHERE episode_uuid IN coalesce(r.episodes, [])
              AND {FACT_NOT_REDERIVE_PENDING}
              AND {tenant_scope_cypher("r")}
            WITH DISTINCT episode_uuid, r
            ORDER BY r.valid_at
            WITH episode_uuid, collect({{
                fact: r.fact,
                valid_at: toString(r.valid_at),
                invalid_at: toString(r.invalid_at),
                expired_at: toString(r.expired_at)
            }})[0..20] AS facts
            RETURN episode_uuid, facts
        """
        params: dict[str, Any] = {
            "episode_uuids": safe_uuids,
            **tenant_scope_params(namespace),
        }
        rows = self.store.execute(query, params=params)
        return {str(row["episode_uuid"]): list(row.get("facts") or []) for row in rows}

    def fetch_memory_overview(self, namespace: str | None = None) -> dict[str, Any]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_memory_overview")

    def get_session_episode_neighbors(
        self,
        session_id: str,
        anchor_uuid: str,
        *,
        window: int = 2,
        namespace: str | None = None,
        sources: Any = None,
    ) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.get_session_episode_neighbors")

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
        raise GraphOperationNotImplemented(self.name, "queries.timeline_page")

    def timeline_anchor(
        self,
        *,
        uuid: str,
        namespace: str | None,
        subject_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        raise GraphOperationNotImplemented(self.name, "queries.timeline_anchor")

    def explorer(self) -> Any:
        raise GraphOperationNotImplemented(self.name, "explorer")

    def structure_reads(self) -> Any:
        from menhir.infrastructure.graph_structure_reads import GraphStructureReads

        return GraphStructureReads(self.store)

    def memory_queries(self, *, vector_catalog: Any = None) -> Any:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self.store, vector_catalog=vector_catalog)

    def episodes(self) -> Any:
        from menhir.infrastructure.episode_repository import EpisodeRepository

        return EpisodeRepository(self.store)

    def correlations(self) -> Any:
        from menhir.infrastructure.correlation_queries import CorrelationRepository

        return CorrelationRepository(self.store)

    def structure(self) -> Any:
        from menhir.infrastructure.structure_queries import StructureGraphWriter

        return StructureGraphWriter(self.store)

    def temporal(self) -> Any:
        from menhir.infrastructure.temporal_repository import TemporalRepository

        return TemporalRepository(self.store)

    def views(self, *, extensions: Any = None) -> Any:
        from menhir.infrastructure.view_repository import build_view_repository

        return build_view_repository(self.store, extensions=extensions)

    def tool_events(self) -> Any:
        from menhir.infrastructure.tool_event_repository import ToolEventRepository

        return ToolEventRepository(self.store)

    def typed_assertions(self) -> Any:
        from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository

        return TypedAssertionRepository(self.store)

    def phase_one_schema_ready(self, *, require_graphiti: bool = True) -> bool:
        raise GraphOperationNotImplemented(self.name, "schema.phase_one_schema_ready")

    def phase_one_constraint_duplicates(self) -> dict[str, int]:
        from menhir.infrastructure.schema import PHASE_ONE_REQUIRED_CONSTRAINTS

        counts: dict[str, int] = {}
        for name, _type, _entity, labels, properties in PHASE_ONE_REQUIRED_CONSTRAINTS:
            label = ":".join(f"`{item}`" for item in labels)
            present = " AND ".join(f"n.`{prop}` IS NOT NULL" for prop in properties)
            keys = ", ".join(f"n.`{prop}` AS k{idx}" for idx, prop in enumerate(properties))
            rows = self.store.execute(
                f"MATCH (n:{label}) WHERE {present} "
                f"WITH {keys}, count(*) AS n WHERE n > 1 RETURN count(*) AS duplicates"
            )
            value = int(rows[0].get("duplicates", 0)) if rows else 0
            if value:
                counts[name] = value
        return counts

    def scalar_state_schema_ready(self) -> bool:
        raise GraphOperationNotImplemented(self.name, "schema.scalar_state_schema_ready")

    def bootstrap_phase_one(self, *, require_graphiti: bool = False) -> Any:
        raise GraphOperationNotImplemented(self.name, "schema.bootstrap_phase_one")

    def retire_obsolete_indexes(self) -> list[str]:
        raise GraphOperationNotImplemented(self.name, "schema.retire_obsolete_indexes")

    def ensure_evidence_lifecycle_schema(self) -> dict[str, Any]:
        from menhir.infrastructure.evidence_lifecycle_schema import ensure_evidence_lifecycle_schema

        return ensure_evidence_lifecycle_schema(self.store)

    def ensure_vector_indexes(self, *, embedding_dimensions: int | None = None) -> dict[str, str]:
        raise GraphOperationNotImplemented(self.name, "schema.ensure_vector_indexes")

    def count_namespace(self, group_id: str, *, namespace: str | None = None) -> int:
        from menhir.infrastructure.memory_queries import (
            NAMESPACE_ERASE_PREDICATE,
            NAMESPACE_SUBORDINATES_CALL,
        )

        rows = self.store.execute(
            "MATCH (n) WHERE " + NAMESPACE_ERASE_PREDICATE
            + " WITH collect(DISTINCT n) AS direct "
            + NAMESPACE_SUBORDINATES_CALL
            + " RETURN size(direct) + size(subs) AS total",
            params={"group_id": group_id, "namespace": namespace},
        )
        return int(rows[0].get("total", 0)) if rows else 0

    def count_namespace_by_label(
        self, group_id: str, *, namespace: str | None = None
    ) -> dict[str, int]:
        from menhir.infrastructure.memory_queries import (
            NAMESPACE_ERASE_PREDICATE,
            NAMESPACE_PRIMARY_LABEL_CASE,
            NAMESPACE_SUBORDINATES_CALL,
        )

        rows = self.store.execute(
            "MATCH (n) WHERE " + NAMESPACE_ERASE_PREDICATE
            + " WITH collect(DISTINCT n) AS direct "
            + NAMESPACE_SUBORDINATES_CALL
            + " UNWIND direct + subs AS n "
            "RETURN " + NAMESPACE_PRIMARY_LABEL_CASE + " AS label, count(n) AS total",
            params={"group_id": group_id, "namespace": namespace},
        )
        return {
            str(r["label"]): int(r.get("total", 0) or 0)
            for r in (rows or [])
            if r.get("label")
        }

    def fetch_node_namespaces(self, uuids: list[str]) -> dict[str, str]:
        wanted = [str(u) for u in uuids if u]
        if not wanted:
            return {}
        rows = self.store.execute(
            "MATCH (n) WHERE n.uuid IN $uuids "
            "RETURN n.uuid AS uuid, "
            "coalesce(n.namespace, n.group_id) AS namespace",
            params={"uuids": wanted},
        )
        return {
            str(r["uuid"]): str(r["namespace"])
            for r in (rows or [])
            if r.get("uuid") and r.get("namespace")
        }

    def capture_namespace_uuids(
        self, group_id: str, *, namespace: str | None = None
    ) -> list[str]:
        from menhir.infrastructure.memory_queries import (
            NAMESPACE_ERASE_PREDICATE,
            NAMESPACE_SUBORDINATES_CALL,
        )

        rows = self.store.execute(
            "MATCH (n) WHERE " + NAMESPACE_ERASE_PREDICATE
            + " WITH collect(DISTINCT n) AS direct "
            + NAMESPACE_SUBORDINATES_CALL
            + " UNWIND direct + subs AS n "
            "WITH n WHERE n.uuid IS NOT NULL RETURN DISTINCT n.uuid AS uuid",
            params={"group_id": group_id, "namespace": namespace},
        )
        return [str(r.get("uuid")) for r in (rows or []) if r.get("uuid")]

    def fetch_artifact_source_owner(self, source_uuid: str) -> str | None:
        rows = self.store.execute(
            """
            MATCH (a:WorkArtifact)-[:EMBODIED_IN]->(s:ArtifactSource {source_uuid: $source_uuid})
            RETURN a.artifact_uuid AS artifact_uuid
            """,
            {"source_uuid": source_uuid},
        )
        return rows[0].get("artifact_uuid") if rows else None

    def begin_structure_scan(self, claim: Any) -> int:
        from menhir.infrastructure.structure_write_fence import issue_structure_scan_generation

        return issue_structure_scan_generation(self.store, claim)

    def write_project_structure(
        self,
        scan: Any,
        session_id: str,
        user_id: str,
    ) -> dict[str, int]:
        raise GraphOperationNotImplemented(self.name, "structure.write_project_structure")

    def write_document(
        self,
        file_path: str,
        content: str,
        *,
        project: str,
        structure_path: str,
        project_id: str,
        identity_generation: int,
        identity_root: str,
        session_id: str,
        user_id: str,
        document_type: str = "generic",
    ) -> None:
        raise GraphOperationNotImplemented(self.name, "structure.write_document")

    def refresh_indexed_binding(
        self,
        project_name: str,
        fingerprint: str,
        commit: str,
        repository: str,
        dirty: bool,
        *,
        claim: Any,
        scan_generation: int,
    ) -> bool:
        raise GraphOperationNotImplemented(self.name, "structure.refresh_indexed_binding")

    def find_cross_linked_semantic_entities(self, structural_uuids: list[str]) -> list[str]:
        from menhir.infrastructure.structural_anchoring import (
            find_cross_linked_semantic_entities,
        )

        return find_cross_linked_semantic_entities(self.store, structural_uuids)

    def nominate_retire_candidates(
        self,
        *,
        namespace: str | None,
        idle_days: int,
        max_edge_count: int,
        scan_cap: int,
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "retire.nominate_candidates")


def is_server_rolled_back_error(exc: BaseException) -> bool:
    """Return True when ``exc`` proves the graph server rolled the statement back."""
    try:
        from neo4j.exceptions import ClientError, TransientError
    except ImportError:
        return False
    return isinstance(exc, (ClientError, TransientError))


def open_graph_store(
    settings: Any = None,
    *,
    uri: str | None = None,
    database: str | None = None,
    user: str | None = None,
    password: str | None = None,
    **kwargs: Any,
) -> Any:
    """Open the configured graph repository (Neo4j or FalkorDBLite) behind a single seam."""
    backend_name = str(getattr(settings, "graph_backend", "neo4j") or "neo4j").strip().lower()
    if backend_name == "falkor":
        from menhir.infrastructure.falkor import FalkorLiteRepository

        db_path = getattr(settings, "falkor_db_path", None)
        return FalkorLiteRepository(db_path, **kwargs)
    from menhir.infrastructure.neo4j import Neo4jRepository

    return Neo4jRepository(
        **neo4j_connection_options(settings, uri=uri, database=database, user=user, password=password),
        **kwargs,
    )


def neo4j_connection_options(
    settings: Any,
    *,
    uri: str | None = None,
    database: str | None = None,
    user: str | None = None,
    password: str | None = None,
) -> dict[str, str]:
    """Resolve Neo4j connection settings at the backend boundary."""
    return {
        "uri": uri if uri is not None else settings.neo4j_uri,
        "database": database if database is not None else settings.neo4j_database,
        "user": user if user is not None else settings.neo4j_user,
        "password": password if password is not None else settings.neo4j_password,
    }


def probe_neo4j_connection(uri: str, user: str, password: str) -> bool:
    """Check a configured Neo4j connection before the runtime is assembled."""
    from menhir.infrastructure.neo4j_backend import Neo4jBackend

    return Neo4jBackend._probe_connection(uri, user, password)


def runtime_graph_backend(artifacts: Any) -> GraphBackend | None:
    """Resolve the runtime's adapter backend, including legacy assembly inputs."""
    adapter = getattr(artifacts, "graph_adapter", None)
    backend = getattr(adapter, "backend", None)
    if backend is not None:
        return backend
    store = getattr(artifacts, "neo4j", None)
    if store is None:
        store = getattr(adapter, "neo4j", None)
    return build_graph_backend(store) if store is not None else None


def graph_driver_errors() -> tuple[type[BaseException], ...]:
    """Return the backend driver/transport error classes caught by CLI commands."""
    errors: list[type[BaseException]] = [OSError]
    try:
        from neo4j.exceptions import DriverError, Neo4jError

        errors.extend([DriverError, Neo4jError])
    except ImportError:
        pass
    return tuple(errors)


def is_graph_unavailable_error(exc: BaseException) -> bool:
    """Return True when ``exc`` indicates the graph backend is unreachable."""
    if isinstance(exc, OSError):
        return True
    try:
        from neo4j.exceptions import ServiceUnavailable

        return isinstance(exc, ServiceUnavailable)
    except ImportError:
        return False


def revocation_scope(owner_token: str | None = None) -> Any:
    """Backend-neutral re-export of saga writer revocation context."""
    from menhir.infrastructure.neo4j import revocation_scope as _revocation_scope

    return _revocation_scope(owner_token)


from menhir.infrastructure.neo4j import SagaOwnershipRevoked  # noqa: E402,F401


def build_graph_backend(store: Any) -> GraphBackend:
    """Return the self-contained ``GraphBackend`` matching ``store``."""
    if isinstance(store, GraphBackend):
        return store

    from menhir.infrastructure.falkor import FalkorLiteRepository

    if isinstance(store, FalkorLiteRepository):
        from menhir.infrastructure.falkor_backend import FalkorBackend

        return FalkorBackend(store)
    from menhir.infrastructure.neo4j_backend import Neo4jBackend

    return Neo4jBackend(store)
