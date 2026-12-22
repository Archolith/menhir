"""Schema readiness/bootstrap and namespace counting/capture.

Part of FalkorBackend; composed by menhir.infrastructure.falkor_backend.
"""

from __future__ import annotations

from typing import Any

class SchemaNamespaceMixin:
    """Schema readiness/bootstrap and namespace counting/capture."""

    def phase_one_schema_ready(self, *, require_graphiti: bool = True, schema_only: bool = False) -> bool:
        from menhir.infrastructure.falkor_schema import phase_one_schema_ready

        return phase_one_schema_ready(self._store, require_graphiti=require_graphiti, schema_only=schema_only)

    def scalar_state_schema_ready(self) -> bool:
        from menhir.infrastructure.falkor_schema import scalar_state_schema_ready

        return scalar_state_schema_ready(self._store)

    def bootstrap_phase_one(self, *, require_graphiti: bool = False, schema_only: bool = False) -> Any:
        from menhir.infrastructure.falkor_schema import bootstrap_phase_one

        return bootstrap_phase_one(self._store, require_graphiti=require_graphiti, schema_only=schema_only)

    def retire_obsolete_indexes(self) -> list[str]:
        return []

    def ensure_vector_indexes(self, *, embedding_dimensions: int | None = None) -> dict[str, str]:
        return {}

    @staticmethod
    def _namespace_doomed_prefix() -> str:
        from menhir.domain.namespace import silo_key_cypher
        from menhir.infrastructure.memory_queries import namespace_erase_predicate

        predicate = namespace_erase_predicate(
            "AND any(ns IN _ev_ns WHERE ns = $namespace_key) "
            "AND NOT any(ns IN _ev_ns WHERE ns <> $namespace_key)"
        )
        ev_silo = silo_key_cypher("ev")
        return f"""
            MATCH (n)
            OPTIONAL MATCH (n)-[:HAS_VERSION]->(ev:TypedEventAssertion)
            WITH n, collect(CASE WHEN ev IS NULL THEN null ELSE {ev_silo} END) AS _ev_ns
            WHERE {predicate}
            WITH collect(DISTINCT n) AS direct
            CALL {{
                WITH direct
                UNWIND CASE WHEN size(direct) = 0 THEN [null] ELSE direct END AS d
                OPTIONAL MATCH (d)-[:HAS_LOCATION|EMBODIED_IN|HAS_OPEN_QUESTION|DECLARES]->(s)
                OPTIONAL MATCH (o)-[:HAS_LOCATION|EMBODIED_IN|HAS_OPEN_QUESTION|DECLARES]->(s)
                WITH direct, d, s, collect(DISTINCT o) AS owners
                RETURN collect(DISTINCT CASE WHEN s IS NOT NULL AND (
                        (d:Todo AND s:TodoLocation)
                        OR (d:WorkArtifact AND (s:ArtifactSource OR s:ArtifactLocation
                                                OR s:OpenQuestion OR s:ArtifactDeclaration))
                      )
                  AND NOT (s IN direct)
                  AND NOT any(o IN owners WHERE NOT (o IN direct))
                THEN s ELSE null END) AS raw_subs
            }}
            WITH direct, [x IN raw_subs WHERE x IS NOT NULL] AS subs
        """

    def count_namespace(self, group_id: str, *, namespace: str | None = None) -> int:
        from menhir.domain.namespace import normalize_namespace

        namespace_key = normalize_namespace(namespace) if namespace is not None else None
        rows = self._store.execute(
            self._namespace_doomed_prefix() + " RETURN size(direct) + size(subs) AS total",
            params={"group_id": group_id, "namespace": namespace, "namespace_key": namespace_key},
        )
        return int(rows[0].get("total", 0)) if rows else 0

    def count_namespace_by_label(
        self, group_id: str, *, namespace: str | None = None
    ) -> dict[str, int]:
        from menhir.domain.namespace import normalize_namespace
        from menhir.infrastructure.memory_queries import NAMESPACE_PRIMARY_LABEL_CASE

        namespace_key = normalize_namespace(namespace) if namespace is not None else None
        rows = self._store.execute(
            self._namespace_doomed_prefix()
            + " UNWIND direct + subs AS n "
            "RETURN " + NAMESPACE_PRIMARY_LABEL_CASE + " AS label, count(n) AS total",
            params={"group_id": group_id, "namespace": namespace, "namespace_key": namespace_key},
        )
        return {
            str(r["label"]): int(r.get("total", 0) or 0)
            for r in (rows or [])
            if r.get("label")
        }

    def capture_namespace_uuids(
        self, group_id: str, *, namespace: str | None = None
    ) -> list[str]:
        from menhir.domain.namespace import normalize_namespace

        namespace_key = normalize_namespace(namespace) if namespace is not None else None
        rows = self._store.execute(
            self._namespace_doomed_prefix()
            + " UNWIND direct + subs AS n "
            "WITH n WHERE n.uuid IS NOT NULL RETURN DISTINCT n.uuid AS uuid",
            params={"group_id": group_id, "namespace": namespace, "namespace_key": namespace_key},
        )
        return [str(r.get("uuid")) for r in (rows or []) if r.get("uuid")]

    def capture_namespace_members(self, group_id: str, *, namespace: str | None = None):
        """Every node the namespace delete and the turn purge would remove (ADR 0028 decision 6)."""
        from menhir.infrastructure.namespace_erase_member_listing import list_namespace_members

        from menhir.infrastructure.falkor_backend._turn_evidence_cypher_purge import (
            list_turn_purge_members,
        )

        from menhir.infrastructure.memory_queries_namespace_erase import doomed_members_select_cypher

        return list_namespace_members(
            self._store,
            group_id,
            str(namespace or group_id).strip(),
            list_turn_purge_members,
            doomed_members_select_cypher,
        )
