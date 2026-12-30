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

    def fetch_profile_entity(
        self, *, node_uuid: str, namespace: str
    ) -> dict[str, Any] | None:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_profile_entity_impl(
            node_uuid=node_uuid, namespace=namespace
        )

    def fetch_entity_kinds(
        self, uuids: list[str], namespace: str
    ) -> dict[str, str]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_entity_kinds_impl(  # noqa: SLF001 - composed read mixin, same package
            uuids, namespace
        )

    def find_entities_by_relation_said(
        self, *, namespace: str, role: str, limit: int = 3
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._find_entities_by_relation_said_impl(
            namespace=namespace, role=role, limit=limit
        )

    def list_profile_entities(
        self, *, namespace: str, kind: str | None = None, limit: int, after: str | None = None
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._list_profile_entities_impl(
            namespace=namespace, kind=kind, limit=limit, after=after
        )

    def fetch_profile_facts(
        self, *, node_uuids: list[str], namespace: str, limit: int
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_profile_facts_impl(
            node_uuids=node_uuids, namespace=namespace, limit=limit
        )

    def fetch_profile_facts_by_uuid(
        self, *, edge_uuids: list[str], namespace: str
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_profile_facts_by_uuid_impl(
            edge_uuids=edge_uuids, namespace=namespace
        )

    def fetch_fact_conflicts(
        self, *, edge_uuids: list[str], namespace: str
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_fact_conflicts_impl(  # noqa: SLF001 - composed read mixin, same package
            edge_uuids=edge_uuids, namespace=namespace
        )

    def fetch_profile_mentions(
        self, *, node_uuids: list[str], namespace: str, surface_limit: int
    ) -> dict[str, Any]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_profile_mentions_impl(  # noqa: SLF001 - composed read mixin, same package
            node_uuids=node_uuids, namespace=namespace, surface_limit=surface_limit
        )

    def fetch_identity_evidence(
        self, *, node_uuid: str, namespace: str, edge_limit: int = 200
    ) -> list[str]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_identity_evidence_impl(  # noqa: SLF001 - composed read mixin, same package
            node_uuid=node_uuid, namespace=namespace, edge_limit=edge_limit
        )

    def fetch_mention_bands(
        self, *, node_uuid: str, namespace: str, edge_limit: int = 500
    ) -> dict[str, Any]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_mention_bands_impl(  # noqa: SLF001 - composed read mixin, same package
            node_uuid=node_uuid, namespace=namespace, edge_limit=edge_limit
        )

    def fetch_identity_proposals(
        self, *, namespace: str | None, limit: int,
        entity_uuids: list[str] | None = None,
    ) -> dict[str, Any]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_identity_proposals_impl(  # noqa: SLF001 - composed read mixin, same package
            namespace=namespace, limit=limit, entity_uuids=entity_uuids
        )

    def fetch_self_relation_evidence(
        self, *, namespace: str | None, limit: int,
        entity_uuids: list[str] | None = None,
    ) -> dict[str, Any]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_self_relation_evidence_impl(  # noqa: SLF001 - composed read mixin, same package
            namespace=namespace, limit=limit, entity_uuids=entity_uuids
        )

    def fetch_candidate_metadata(self, node_uuids: list[str]) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_candidate_metadata_impl(  # noqa: SLF001 - composed read mixin, same package
            node_uuids, native=True
        )

    def fetch_candidate_fact_edges(self, node_uuids: list[str]) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_candidate_fact_edges_impl(  # noqa: SLF001 - composed read mixin, same package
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

        return MemoryQueryRepository(  # noqa: SLF001 - composed read mixin, same package
            self._store, vector_catalog=vector_catalog
        )._search_assertion_embeddings_impl(
            query_vector, limit=limit, namespaces=namespaces, native=True
        )

    def fetch_result_provenance(
        self, uuids: list[str], namespace: str | None
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_result_provenance_impl(  # noqa: SLF001 - composed read mixin, same package
            uuids, namespace, native=True
        )

    def load_derived_rederive_item(
        self, item_kind: str, item_uuid: str, namespace: str | None = None
    ) -> dict[str, Any] | None:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._load_derived_rederive_item_impl(  # noqa: SLF001 - composed read mixin, same package
            item_kind, item_uuid, namespace, native=True
        )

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
        from menhir.infrastructure.episode_lifecycle_core import SOURCE_EMBEDDING_FAILURE_COOLDOWN_DAYS
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            list_episodes_missing_content_embedding_falkor,
        )

        return list_episodes_missing_content_embedding_falkor(
            self._store,
            namespace=namespace,
            model=model,
            after_uuid=after_uuid,
            ready_only=ready_only,
            settled_only=settled_only,
            max_failures=max_failures,
            failure_cooldown_days=SOURCE_EMBEDDING_FAILURE_COOLDOWN_DAYS,
            limit=limit,
        )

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
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            list_episodes_needing_reembed_falkor,
        )

        return list_episodes_needing_reembed_falkor(
            self._store,
            namespaces=list(namespaces),
            model=model,
            uuids=list(uuids) if uuids is not None else None,
            after_uuid=after_uuid,
            limit=limit,
        )

    def reembed_scope_state(self, namespaces: list[str]) -> dict[str, dict[str, int]]:
        """Per namespace: active erasure ops and queue episodes a worker may still embed."""
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            reembed_scope_state_falkor,
        )

        return reembed_scope_state_falkor(self._store, namespaces)
