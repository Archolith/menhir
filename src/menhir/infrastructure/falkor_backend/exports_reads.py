"""Subject exports and bench/project identity reads.

Part of FalkorBackend; composed by menhir.infrastructure.falkor_backend.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from menhir.infrastructure.project_identity_binding import RootBinding

from menhir.infrastructure.erasure_fence_cypher import (
    ERASED_RETRY_KEY_LABEL, row_erasure_gate_cypher,
)
from menhir.infrastructure.falkor_backend.core import _SUBJECT_EXPORT_NAMESPACE

class ExportsReadsMixin:
    """Subject exports and bench/project identity reads."""

    def subject_export_nodes(self, namespace: str | None) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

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

    def readable_ids(self, ids: list[str], *, since: Mapping[str, int] | None) -> set[str]:
        from menhir.infrastructure.withheld_memory import fetch_readable_ids

        return fetch_readable_ids(self._store, ids, since=since)

    def subject_export_relationships(self, namespace: str | None) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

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

    def find_conflict_scan_candidates(
        self, *, limit: int, cursor: str | None, namespace: str
    ) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
        from menhir.domain.retention import canonical_tenant_cypher
        from menhir.infrastructure.cypher import Cypher

        query = (
            Cypher()
            .match("(n:Entity)")
            .where("n.scope = 'PERSISTENT'", "n.freshness <> 'GONE'", "n.conflict_group_id IS NULL")
            .where_if(cursor is not None, "n.uuid > $cursor")
            .where(tenant_scope_cypher("n"))
            .raw(row_erasure_gate_cypher("n", "n"))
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
