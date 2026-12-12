"""Episode linked entities, self entity, verbatim/store-only marks, and ingest stamps.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.episode_repository import PolicyStampResult
from menhir.domain.self_identity import self_uuid_for_namespace


class EpisodeLinksMixin:
    """Episode linked entities, self entity, verbatim/store-only marks, and ingest stamps."""

    def fetch_relevant_pending_episodes(
        self, query: str, limit: int = 3, *, namespace: str | None = None,
        include_session: bool = True, session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._episodes.fetch_relevant_pending_episodes(
            query, limit, namespace=namespace, include_session=include_session, session_id=session_id,
        )

    def fetch_linked_entity_uuids_for_episode(self, episode_uuid: str) -> list[str]:
        return self._episodes.fetch_linked_entity_uuids_for_episode(episode_uuid)

    def fetch_linked_entity_uuids_for_episodes(
        self, episode_uuids: list[str]
    ) -> dict[str, list[str]]:
        return self._episodes.fetch_linked_entity_uuids_for_episodes(episode_uuids)

    def fetch_linked_entities_for_episode(self, episode_uuid: str) -> list[dict[str, str]]:
        """Surviving entities linked to an episode as {uuid, name} rows — the post-finalization
        binding candidates for ScalarStateView typed-scalar perception (C.4.3)."""
        return self._backend.fetch_linked_entities_for_episode(episode_uuid)

    def lookup_entities_by_normalized_names(
        self, namespace: str, spellings: list[str],
    ) -> list[dict[str, str]]:
        """Exact same-namespace :Entity lookup by normalized name spellings — the OPTIONAL repository
        fallback for typed-scalar binding after exact local episode matching fails (C.4.3). Fail-closed
        on nonblank namespace, group_id equality, View exclusion, and blank uuids (see
        EpisodeLifecycleRepository.lookup_entities_by_normalized_names)."""
        return self._backend.lookup_entities_by_normalized_names(namespace, spellings)

    def ensure_self_entity(
        self, namespace: str, *, entity_kind: str | None = None
    ) -> str | None:
        """Idempotently MERGE the canonical per-namespace self :Entity and return its (deterministic)
        uuid — the binding target for first-person typed-scalar assertions (C.4.3 canonical self).

        NON-DESTRUCTIVE. Creates or updates only the canonical target. Pre-existing forks are
        reported, never absorbed; see `EpisodeLifecycleRepository.ensure_self_entity`."""
        extra: dict[str, Any] = {"entity_kind": entity_kind} if entity_kind is not None else {}
        return self._episodes.ensure_self_entity(namespace, **extra)

    def link_self_tiers(self, namespace: str, *, executor: Any = None) -> bool:
        """Structural INFERRED_VIEW_OF link from anchored self to inferred self, only when both
        exist; see `EpisodeLifecycleRepository.link_self_tiers`."""
        return self._episodes.link_self_tiers(namespace, executor=executor)

    def mark_episode_store_only(
        self, episode_uuid: str, *, worker_id: str, claim_started_at: object | None,
        by_turn_role: bool = False, coverage: Any = None,
    ) -> bool:
        """See `EpisodeLifecycleRepository.mark_episode_store_only`.

        ``coverage``: the #469 Graphiti coverage receipt written with the state change.
        """
        extra: dict[str, Any] = {"coverage": coverage} if coverage is not None else {}
        return self._episodes.mark_episode_store_only(
            episode_uuid, worker_id=worker_id, claim_started_at=claim_started_at,
            by_turn_role=by_turn_role, **extra,
        )

    def episode_is_store_only(self, episode_uuid: str) -> bool:
        return self._episodes.episode_is_store_only(episode_uuid)

    def mark_episode_verbatim_skipped(
        self, episode_uuid: str, *, worker_id: str, claim_started_at: object | None,
        coverage: Any = None,
    ) -> str | None:
        """See `EpisodeLifecycleRepository.mark_episode_verbatim_skipped`.

        ``coverage``: the #469 Graphiti coverage receipt written with the state change.
        """
        extra: dict[str, Any] = {"coverage": coverage} if coverage is not None else {}
        return self._episodes.mark_episode_verbatim_skipped(
            episode_uuid, worker_id=worker_id, claim_started_at=claim_started_at, **extra)

    def reenable_verbatim_skips(
        self, *, projection_uuid: str | None = None, limit: int = 100,
    ) -> list[str]:
        """See `EpisodeLifecycleRepository.reenable_verbatim_skips`."""
        return self._episodes.reenable_verbatim_skips(projection_uuid=projection_uuid, limit=limit)

    def detect_self_forks(self, namespace: str) -> list[str]:
        """Read-only inventory of same-named self forks for `namespace`.

        Discovery is deliberately separate from consolidation: this reports what an operator-only,
        journaled migration would have to consider, and mutates nothing."""
        # Derive the target uuid, never MERGE it. `ensure_self_entity` writes -- calling it here
        # would make a census or pre-migration inventory mutate the graph it is inspecting, and
        # the plan requires discovery to be read-only and separable from consolidation.
        return self._episodes.detect_self_forks(
            namespace=namespace,
            self_uuid=self_uuid_for_namespace(namespace),
        )

    def stamp_ingest_metadata(
        self,
        *,
        node_uuids: list[str],
        edge_uuids: list[str],
        session_id: str,
        user_id: str,
        source: str,
        source_confidence: float,
        namespace: str = "default",
        bootstrap_scope: str | None = None,
        belief_commit: str | None = None,
        belief_branch: str | None = None,
        executor: Any = None,
    ) -> PolicyStampResult:
        return self._episodes.stamp_ingest_metadata(
            node_uuids=node_uuids,
            edge_uuids=edge_uuids,
            session_id=session_id,
            user_id=user_id,
            source=source,
            source_confidence=source_confidence,
            namespace=namespace,
            bootstrap_scope=bootstrap_scope,
            belief_commit=belief_commit,
            belief_branch=belief_branch,
            executor=executor,
        )

    def record_retention_sources(
        self,
        *,
        source_episode_uuid: str,
        entity_uuids: list[str],
        namespace: str | None = None,
        executor: Any = None,
    ) -> int:
        return self._episodes.record_retention_sources(
            source_episode_uuid=source_episode_uuid,
            entity_uuids=entity_uuids,
            namespace=namespace,
            executor=executor,
        )
