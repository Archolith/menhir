"""Pending-episode lifecycle: evidence projections, claims, ready/failed transitions, raw capture.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.episode_failure_text import FailureTextGuard
from menhir.infrastructure.episode_lifecycle import TRANSIENT_RETRY_CAP


class PendingEpisodeMixin:
    """Pending-episode lifecycle: evidence projections, claims, ready/failed transitions, raw capture."""

    def create_evidence_projection(
        self, *, turn_evidence_uuid: str, projection_uuid: str, name: str,
        session_id: str, user_id: str, namespace: str,
    ) -> str | None:
        """See EpisodeLifecycleRepository.create_evidence_projection: a non-recallable episode
        carrying a captured turn's verbatim text, so entities exist in the user's own vocabulary."""
        return self._episodes.create_evidence_projection(
            turn_evidence_uuid=turn_evidence_uuid,
            projection_uuid=projection_uuid,
            name=name,
            session_id=session_id,
            user_id=user_id,
            namespace=namespace,
        )

    def find_pending_evidence_projection_uuid(
        self, *, turn_evidence_uuid: str, namespace: str | None = None
    ) -> str | None:
        """Find a durable pending projection so an admission retry can re-enqueue it."""
        return self._episodes.find_pending_evidence_projection_uuid(
            turn_evidence_uuid=turn_evidence_uuid,
            namespace=namespace,
        )

    def list_pending_episode_uuids(
        self, *, max_attempts: int, limit: int = 100
    ) -> list[str]:
        return self._episodes.list_pending_episode_uuids(
            max_attempts=max_attempts, limit=limit
        )

    def fetch_failed_episode_retry_candidates(
        self, limit: int = 100
    ) -> list[dict[str, Any]]:
        return self._episodes.fetch_failed_episode_retry_candidates(limit)

    def park_failed_episode_retry(self, episode_uuid: str, *, failed_at: str, reason: str) -> bool:
        """See EpisodeLifecycleRepository.park_failed_episode_retry (#925)."""
        return self._episodes.park_failed_episode_retry(
            episode_uuid, failed_at=failed_at, reason=reason
        )

    def fetch_failed_error_signatures(self, limit: int = 25) -> list[dict[str, Any]]:
        """Return FAILED episodes grouped by error text, most common first."""
        return self._episodes.fetch_failed_error_signatures(limit)

    def linked_twin_artifact(self, episode_uuid: str) -> dict[str, Any] | None:
        """See EpisodeLifecycleRepository.linked_twin_artifact (finalize-from-link read)."""
        return self._episodes.linked_twin_artifact(episode_uuid)

    def clear_uncompleted_twin_link(
        self, episode_uuid: str, resolved_episode_uuid: str, *, executor: Any = None
    ) -> bool:
        """See EpisodeLifecycleRepository.clear_uncompleted_twin_link (#905)."""
        return self._episodes.clear_uncompleted_twin_link(
            episode_uuid, resolved_episode_uuid, executor=executor
        )

    def claim_pending_episode(
        self,
        episode_uuid: str,
        *,
        max_attempts: int,
        context_retry_attempts: int | None = None,
        worker_id: str,
        lease_seconds: int,
        reserved_twin_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        extra = {"reserved_twin_uuid": reserved_twin_uuid} if reserved_twin_uuid else {}
        return self._episodes.claim_pending_episode(
            episode_uuid,
            max_attempts=max_attempts,
            context_retry_attempts=context_retry_attempts,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            **extra,
        )

    def mark_episode_ready(
        self,
        episode_uuid: str,
        *,
        worker_id: str | None = None,
        required_state: str | None = None,
        resolved_episode_uuid: str,
        nodes_touched: int,
        edges_touched: int,
        claim_started_at: Any = None,
        policy_empty_reason: str | None = None,
        coverage: Any = None,
    ) -> bool:
        """``coverage``: the #469 Graphiti coverage receipt written with the state change."""
        extra: dict[str, Any] = {}
        if claim_started_at is not None:
            extra["claim_started_at"] = claim_started_at
        if policy_empty_reason is not None:
            extra["policy_empty_reason"] = policy_empty_reason
        if coverage is not None:
            extra["coverage"] = coverage
        return self._episodes.mark_episode_ready(
            episode_uuid,
            worker_id=worker_id,
            required_state=required_state,
            resolved_episode_uuid=resolved_episode_uuid,
            nodes_touched=nodes_touched,
            edges_touched=edges_touched,
            **extra,
        )

    def mark_episode_ready_with_receipt(
        self,
        episode_uuid: str,
        *,
        worker_id: str,
        claim_started_at: Any,
        twin_uuid: str,
        namespace: str,
        gate_epoch: int,
        capture_id: str | None,
        receipt_fields: dict[str, Any],
        resolved_episode_uuid: str,
        nodes_touched: int,
        edges_touched: int,
        policy_empty_reason: str | None = None,
        coverage: Any = None,
    ) -> str:
        """``"ready"`` or ``"not_owner"``; raises ``FenceLost`` when an erase intervened.

        ``coverage``: the #469 Graphiti coverage receipt written with the state change.
        """
        extra: dict[str, Any] = {"coverage": coverage} if coverage is not None else {}
        return self._episodes.mark_episode_ready_with_receipt(
            episode_uuid,
            worker_id=worker_id,
            claim_started_at=claim_started_at,
            twin_uuid=twin_uuid,
            namespace=namespace,
            gate_epoch=gate_epoch,
            capture_id=capture_id,
            receipt_fields=receipt_fields,
            resolved_episode_uuid=resolved_episode_uuid,
            nodes_touched=nodes_touched,
            edges_touched=edges_touched,
            policy_empty_reason=policy_empty_reason,
            **extra,
        )

    def mark_episode_failed(
        self,
        episode_uuid: str,
        error: str,
        *,
        worker_id: str | None = None,
        transient_requeue: bool = False,
        claim_started_at: object | None = None,
        coverage: Any = None,
        text_guard: FailureTextGuard | None = None,
    ) -> bool:
        """``coverage``: the #469 Graphiti coverage receipt written with the state change.

        ``text_guard`` (#895): required when *error* can quote a message.
        """
        extra: dict[str, Any] = {"coverage": coverage} if coverage is not None else {}
        if text_guard is not None:
            extra["text_guard"] = text_guard
        return self._episodes.mark_episode_failed(
            episode_uuid,
            error,
            worker_id=worker_id,
            transient_requeue=transient_requeue,
            claim_started_at=claim_started_at,
            **extra,
        )

    def mark_episode_pending(
        self,
        episode_uuid: str,
        *,
        retry_after_s: float = 0.0,
        worker_id: str | None = None,
        transient_requeue: bool = False,
        claim_started_at: object | None = None,
    ) -> bool:
        return self._episodes.mark_episode_pending(
            episode_uuid,
            retry_after_s=retry_after_s,
            worker_id=worker_id,
            transient_requeue=transient_requeue,
            claim_started_at=claim_started_at,
        )

    def fail_transient_exhausted_pending_episodes(
        self, *, transient_max: int = TRANSIENT_RETRY_CAP
    ) -> int:
        return self._episodes.fail_transient_exhausted_pending_episodes(
            transient_max=transient_max
        )

    def create_raw_capture_entity(
        self,
        episode_uuid: str,
        name: str,
        content: str,
        namespace: str,
        session_id: str,
        user_id: str,
        source: str,
        *,
        read_epoch: int,
    ) -> str | None:
        """Create a raw-capture entity for a failed episode with memorable content.

        The entity is created with minimal metadata, then stamped via the standard
        stamp_ingest_metadata choke point to ensure trust metadata flows correctly.
        """
        from menhir.domain.utils import source_confidence_for
        from menhir.domain.namespace import stamped_namespace

        entity_uuid = self._episodes.create_raw_capture_entity(
            episode_uuid=episode_uuid,
            name=name,
            content=content,
            namespace=namespace,
            session_id=session_id,
            user_id=user_id,
            source=source,
            read_epoch=read_epoch,
        )
        if entity_uuid:
            # Stamp through the standard choke point to ensure trust metadata flows correctly
            try:
                self.stamp_ingest_metadata(
                    node_uuids=[entity_uuid],
                    edge_uuids=[],
                    session_id=session_id,
                    user_id=user_id,
                    source=source,
                    source_confidence=source_confidence_for(source),
                    namespace=stamped_namespace(namespace),
                )
            except (OSError, RuntimeError) as e:
                import logging
                logging.getLogger(__name__).warning(
                    "Failed to stamp raw-capture entity %s: %s",
                    entity_uuid,
                    e,
                )
                # Entity was created but stamping failed — this is a partial failure
                # but we return the UUID so the episode knows a capture was attempted
        return entity_uuid

    def mark_raw_capture_superseded(self, episode_uuid: str) -> bool:
        """Mark raw-capture entities as GONE when repair succeeds."""
        return self._episodes.mark_raw_capture_superseded(episode_uuid)

    def fail_exhausted_pending_episodes(self, *, max_attempts: int) -> int:
        """Mark exhausted PENDING episodes as FAILED.

        No raw-capture copy is written (#662): a FAILED episode stays recallable through the
        source-memory lane, and the repair job embeds it if the ingest step never did.
        """
        return self._episodes.fail_exhausted_pending_episodes(max_attempts=max_attempts)

    def fetch_episode_processing(self, episode_uuid: str) -> dict[str, Any] | None:
        return self._episodes.fetch_episode_processing(episode_uuid)

    def fetch_episode_processing_batch(self, episode_uuids: list[str]) -> list[dict[str, Any]]:
        return self._episodes.fetch_episode_processing_batch(episode_uuids)
