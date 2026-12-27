"""Timeline pages/anchors, session neighbors, explorer, and retire nomination.

Part of FalkorBackend; composed by menhir.infrastructure.falkor_backend.
"""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.graph_repository_contracts import ExplorerRepositoryContract

class TimelineMixin:
    """Timeline pages/anchors, session neighbors, explorer, and retire nomination."""

    def stale_anchored_memories(
        self,
        *,
        project: str | None = None,
        limit: int = 200,
        namespace: str | None = None,
        memory_uuids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.tool_event_repository import ToolEventRepository

        return ToolEventRepository(self._store)._stale_anchored_memories_impl(
            project=project,
            limit=limit,
            namespace=namespace,
            memory_uuids=memory_uuids,
        )

    def get_session_episode_neighbors(
        self,
        session_id: str,
        anchor_uuid: str,
        *,
        window: int = 2,
        namespace: str | None = None,
        sources: Any = None,
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.falkor_backend.queries import (
            get_session_episode_neighbors_falkor,
        )

        return get_session_episode_neighbors_falkor(
            self._store,
            session_id,
            anchor_uuid,
            window=window,
            namespace=namespace,
            sources=sources,
        )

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
        from menhir.infrastructure.falkor_backend.queries import timeline_page_falkor

        return timeline_page_falkor(
            self._store,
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
        from menhir.infrastructure.falkor_backend.queries import timeline_anchor_falkor

        return timeline_anchor_falkor(
            self._store,
            uuid=uuid,
            namespace=namespace,
            subject_uuid=subject_uuid,
        )

    def resolve_timeline_subject(
        self, *, subject: str, namespace: str | None
    ) -> list[dict[str, Any]]:
        from menhir.domain.namespace import (
            namespace_spellings,
            tenant_scope_params,
            tenant_scope_prefilter_cypher,
            verified_memory_scope_cypher,
        )
        from menhir.infrastructure.cypher import non_derived_view_cypher
        from menhir.infrastructure.timeline_read_guards import (
            timeline_node_visible_cypher,
            timeline_read_fence_cypher,
        )

        where = [
            "(n.uuid = $subject OR (n.name IS NOT NULL AND toLower(n.name) = toLower($subject)))",
            non_derived_view_cypher("n"),
            timeline_node_visible_cypher("n"),
        ]
        params: dict[str, Any] = {"subject": str(subject).strip(), "limit": 5}
        params.update(tenant_scope_params(namespace))
        if namespace_spellings(namespace) is not None:
            where.insert(0, tenant_scope_prefilter_cypher("n"))
        where.append(verified_memory_scope_cypher("n"))
        query = f"""
            MATCH (n:Entity)
            WHERE {" AND ".join(where)}
            {timeline_read_fence_cypher("n", "n")}
            RETURN DISTINCT n.uuid AS uuid, n.name AS name
            ORDER BY uuid
            LIMIT $limit
        """
        return self._store.execute(query, params=params)

    def explorer(self) -> ExplorerRepositoryContract:
        from menhir.infrastructure.falkor_backend.explorer import FalkorExplorerRepository

        return FalkorExplorerRepository(self._store)

    def nominate_retire_candidates(
        self,
        *,
        namespace: str | None,
        idle_days: int,
        max_edge_count: int,
        scan_cap: int,
    ) -> list[dict[str, Any]]:
        from menhir.domain.namespace import normalize_namespace, tenant_scope_params
        from menhir.infrastructure.falkor_backend.publication_and_counting import (
            nominate_retire_candidates_falkor,
        )
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        ns = normalize_namespace(namespace)
        return nominate_retire_candidates_falkor(
            self._store.execute,
            episode_pair_match=MemoryQueryRepository._EPISODE_PAIR_MATCH,
            tenant_params=tenant_scope_params(ns),
            idle_days=idle_days,
            max_edge_count=max_edge_count,
            scan_cap=scan_cap,
        )
