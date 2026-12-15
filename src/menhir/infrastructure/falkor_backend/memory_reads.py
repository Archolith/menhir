"""Memory overview, recent/flagged reads, embedding search, and candidate reads.

Part of FalkorBackend; composed by menhir.infrastructure.falkor_backend.
"""

from __future__ import annotations

from typing import Any

class MemoryReadsMixin:
    """Memory overview, recent/flagged reads, embedding search, and candidate reads."""

    def fetch_memory_overview(self, namespace: str | None = None) -> dict[str, Any]:
        from menhir.infrastructure.falkor_backend.queries import fetch_memory_overview_falkor

        return fetch_memory_overview_falkor(self._store, namespace=namespace)

    def fetch_recent_memories(
        self, limit: int = 10, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_recent_memories_impl(
            limit=limit, namespace=namespace, native=True
        )

    def fetch_flagged_memories(
        self,
        limit: int = 10,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_flagged_memories_impl(
            limit=limit, workspace=workspace, namespace=namespace, native=True
        )

    def fetch_flagged_pin_counts(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> dict[str, int]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_flagged_pin_counts_impl(
            workspace=workspace, namespace=namespace, native=True
        )

    def fetch_flagged_memory_bootstrap_version(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> str:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_flagged_memory_bootstrap_version_impl(
            workspace=workspace, namespace=namespace, native=True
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
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(
            self._store, vector_catalog=vector_catalog
        )._search_episode_embeddings_impl(
            query_vector,
            limit=limit,
            namespace=namespace,
            model=model,
            subject_uuid=subject_uuid,
            resolved_only=resolved_only,
            sources=sources,
            include_retired=include_retired,
            native=True,
        )

    def fetch_temporal_facts(
        self, node_uuids: list[str], *, namespace: str | None = None
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_temporal_facts_impl(
            node_uuids, namespace=namespace, native=True
        )

    def fetch_candidate_metadata(self, node_uuids: list[str]) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_candidate_metadata_impl(
            node_uuids, native=True
        )

    def fetch_candidate_fact_edges(self, node_uuids: list[str]) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_candidate_fact_edges_impl(
            node_uuids, native=True
        )

    def search_assertion_embeddings(
        self,
        query_vector: list[float],
        *,
        limit: int = 50,
        namespaces: list[str] | None = None,
        vector_catalog: Any = None,
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(
            self._store, vector_catalog=vector_catalog
        )._search_assertion_embeddings_impl(
            query_vector, limit=limit, namespaces=namespaces, native=True
        )

    def fetch_result_provenance(
        self, uuids: list[str], namespace: str | None
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_result_provenance_impl(
            uuids, namespace, native=True
        )

    def load_derived_rederive_item(
        self, item_kind: str, item_uuid: str, namespace: str | None = None
    ) -> dict[str, Any] | None:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._load_derived_rederive_item_impl(
            item_kind, item_uuid, namespace, native=True
        )
