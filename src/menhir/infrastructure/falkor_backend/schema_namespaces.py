"""Schema readiness/bootstrap and namespace counting/capture.

Part of FalkorBackend; composed by menhir.infrastructure.falkor_backend.
"""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.live_node_rows import (
    LIVE_NODE_UUID_CHUNK_SIZE as _LIVE_NODE_UUID_CHUNK_SIZE,
    collected_uuids as _collected_uuids,
    reserved_episode_uuids as _reserved_episode_uuids,
    strict_collected_uuids as _strict_collected_uuids,
    strict_oldest_value as _strict_oldest_value,
)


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
        from menhir.infrastructure.memory_queries import (
            NAMESPACE_SUBORDINATES_CALL_NATIVE,
            namespace_erase_predicate,
        )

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
            {NAMESPACE_SUBORDINATES_CALL_NATIVE}
            WITH direct, subs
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
            "RETURN min(toString(n.created_at)) AS oldest",
        ))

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

    def namespace_reserved_episode_uuids(
        self, group_id: str, *, namespace: str | None = None
    ) -> list[str]:
        from menhir.domain.namespace import normalize_namespace

        namespace_key = normalize_namespace(namespace) if namespace is not None else None
        rows = self._store.execute(
            self._namespace_doomed_prefix()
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
