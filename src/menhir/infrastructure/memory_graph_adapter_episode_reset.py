"""Episode reset/recovery, lease release, processing heartbeat, and orphan cleanup delegates.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from menhir.infrastructure.namespace_rebuild_erase import NamespaceEraseResult

from typing import Any


class EpisodeResetMixin:
    """Episode reset/recovery, lease release, processing heartbeat, and orphan cleanup delegates."""

    # -------------------------------------------------------------------------
    # Episode reset / recovery delegates → EpisodeRepository
    # -------------------------------------------------------------------------

    def reset_stale_enriching_episodes(self, *, max_attempts: int) -> int:
        return self._episodes.reset_stale_enriching_episodes(max_attempts=max_attempts)

    def reset_orphaned_enriching_episodes(self, *, max_attempts: int) -> int:
        return self._episodes.reset_orphaned_enriching_episodes(
            max_attempts=max_attempts
        )

    def force_reset_failed_episode(self, episode_uuid: str) -> bool:
        return self._episodes.force_reset_failed_episode(episode_uuid)

    def erase_namespace_for_rebuild(
        self, namespace_key: str, planned: list[tuple[str, str]], *, run_id: str,
        max_unknown: int = 0,
    ) -> NamespaceEraseResult:
        return self._episodes.erase_namespace_for_rebuild(
            namespace_key, planned, run_id=run_id, max_unknown=max_unknown
        )

    def force_release_episode_lease(
        self, episode_uuid: str, *, max_attempts: int
    ) -> bool:
        return self._episodes.force_release_episode_lease(
            episode_uuid, max_attempts=max_attempts
        )

    def release_worker_episode_leases(
        self, worker_id: str, *, max_attempts: int
    ) -> int:
        return self._episodes.release_worker_episode_leases(
            worker_id, max_attempts=max_attempts
        )

    def list_episode_processing(
        self,
        *,
        processing_states: list[str] | None = None,
        limit: int = 25,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._episodes.list_episode_processing(
            processing_states=processing_states, limit=limit, namespace=namespace
        )

    def fetch_stale_enriching_episodes(
        self,
        *,
        include_missing_lease: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return self._episodes.fetch_stale_enriching_episodes(
            include_missing_lease=include_missing_lease, limit=limit
        )

    def update_episode_processing(
        self,
        episode_uuid: str,
        *,
        worker_id: str | None = None,
        stage: str | None = None,
        substage: str | None = None,
        progress: float | None = None,
        steps_completed: int | None = None,
        steps_total: int | None = None,
        llm_active_task: str | None = None,
        llm_active_kind: str | None = None,
        llm_active_model: str | None = None,
        llm_active_endpoint: str | None = None,
        clear_llm_active: bool = False,
        heartbeat: bool = True,
    ) -> bool:
        return self._episodes.update_episode_processing(
            episode_uuid,
            worker_id=worker_id,
            stage=stage,
            substage=substage,
            progress=progress,
            steps_completed=steps_completed,
            steps_total=steps_total,
            llm_active_task=llm_active_task,
            llm_active_kind=llm_active_kind,
            llm_active_model=llm_active_model,
            llm_active_endpoint=llm_active_endpoint,
            clear_llm_active=clear_llm_active,
            heartbeat=heartbeat,
        )

    def touch_episode_processing_heartbeat(
        self,
        episode_uuid: str,
        *,
        worker_id: str | None = None,
        claim_started_at: Any = None,
        lease_seconds: int | None = None,
        max_enrichment_seconds: int | None = None,
    ) -> bool:
        return self._episodes.touch_episode_processing_heartbeat(
            episode_uuid,
            worker_id=worker_id,
            claim_started_at=claim_started_at,
            lease_seconds=lease_seconds,
            max_enrichment_seconds=max_enrichment_seconds,
        )

    def increment_episode_llm_usage(
        self,
        episode_uuid: str,
        *,
        task_delta: int = 1,
        phase: str = "started",
        kind: str | None = None,
        model: str | None = None,
        endpoint: str | None = None,
        task: str | None = None,
        error: str | None = None,
    ) -> bool:
        return self._episodes.increment_episode_llm_usage(
            episode_uuid,
            task_delta=task_delta,
            phase=phase,
            kind=kind,
            model=model,
            endpoint=endpoint,
            task=task,
            error=error,
        )

    def reset_zero_extraction_episodes(self) -> int:
        return self._backend.episode_maintenance().reset_zero_extraction_episodes()

    def count_pending_episodes(self, session_id: str | None = None) -> int:
        return self._backend.count_pending_episodes(session_id)

    def cleanup_orphan_episodes(self, session_id: str | None = None, *, dry_run: bool = False) -> int:
        return self._backend.episode_maintenance().cleanup_orphan_episodes(
            session_id=session_id, dry_run=dry_run
        )

    def fetch_orphan_episode_uuids(self, session_id: str | None = None) -> list[str]:
        return self._backend.episode_maintenance().fetch_orphan_episode_uuids(
            session_id=session_id
        )

    def increment_edge_weight(self, edge_uuid: str) -> bool:
        return self._consolidation.increment_edge_weight(edge_uuid)

    def increment_edge_weights(self, edge_uuids: list[str]) -> int:
        return self._consolidation.increment_edge_weights(edge_uuids)

    def update_edge_facts(self, updates: list[dict[str, str]], executor: object | None = None) -> int:
        # executor is accepted for call-site fencing; the underlying consolidation write does not
        # yet accept an executor, so it is not forwarded. graph_writes/falkor are intentionally
        # not edited here; consolidation.update_edge_facts needs executor plumbing.
        return self._consolidation.update_edge_facts(updates)
