"""Pending-episode intake, twins, erasure compensation, and content embeddings.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from menhir.domain.ingest import CopySource
from menhir.domain.preference import Preference
from menhir.infrastructure.erasure_attempt_guard import ErasureAttempt
from menhir.infrastructure.preference_scopes import preference_scopes
from menhir.infrastructure.erasure_old_copies import mark_old_erasure_copies


class EpisodeIntakeMixin:
    """Pending-episode intake, twins, erasure compensation, and content embeddings."""

    # -------------------------------------------------------------------------
    # Episode lifecycle delegates → EpisodeRepository
    # -------------------------------------------------------------------------

    def sync_edge_counts(self) -> int:
        return self._consolidation.sync_edge_counts()

    def create_pending_episode(
        self,
        *,
        episode_uuid: str,
        name: str,
        content: str,
        session_id: str,
        user_id: str,
        source: str,
        source_confidence: float,
        diff: str | None = None,
        user_flagged: bool = False,
        bootstrap_scope: str | None = None,
        namespace: str = "default",
        reference_time: datetime | None = None,
        turn_role: str | None = None,
        ingest_key: str | None = None,
        ingest_request_sha256: str | None = None,
        extraction_mode: str | None = None,
        copy_source: CopySource | None = None,
        preference: Preference | None = None,
    ) -> str:
        ingest_kwargs: dict[str, Any] = {}
        if preference is not None:
            ingest_kwargs["preference"] = preference
        if ingest_key is not None:
            ingest_kwargs["ingest_key"] = ingest_key
            ingest_kwargs["ingest_request_sha256"] = ingest_request_sha256
        if extraction_mode is not None:
            ingest_kwargs["extraction_mode"] = extraction_mode
        if copy_source is not None:
            ingest_kwargs["copy_source"] = copy_source
        return self._episodes.create_pending_episode(
            episode_uuid=episode_uuid,
            name=name,
            content=content,
            session_id=session_id,
            user_id=user_id,
            source=source,
            source_confidence=source_confidence,
            diff=diff,
            user_flagged=user_flagged,
            bootstrap_scope=bootstrap_scope,
            namespace=namespace,
            reference_time=reference_time,
            turn_role=turn_role,
            **ingest_kwargs,
        )

    def preference_scopes(
        self, episode_uuids: list[str], *, namespace: str | None, project: str | None,
    ) -> dict[str, dict[str, Any]]:
        return preference_scopes(self, episode_uuids, namespace=namespace, project=project)

    def find_episode_by_ingest_key(
        self, ingest_key: str, *, admitted_namespace: str | None = None
    ) -> dict | None:
        if admitted_namespace is None:
            return self._episodes.find_episode_by_ingest_key(ingest_key)
        return self._episodes.find_episode_by_ingest_key(
            ingest_key, admitted_namespace=admitted_namespace
        )

    def link_episode_admission(
        self, *, episode_uuid: str, turn_evidence_uuid: str, namespace: str | None = None
    ) -> bool:
        return self._episodes.link_episode_admission(
            episode_uuid=episode_uuid,
            turn_evidence_uuid=turn_evidence_uuid,
            namespace=namespace,
        )

    def episode_has_content_embedding(self, episode_uuid: str, model: str | None = None) -> bool:
        """See EpisodeLifecycleRepository.episode_has_content_embedding."""
        return self._episodes.episode_has_content_embedding(episode_uuid, model)

    def set_episode_content_embedding(
        self, episode_uuid: str, embedding: list[float], model: str, *,
        expected_content: str | None = None,
        embedding_input_sha256: str | None = None,
    ) -> bool:
        """See EpisodeLifecycleRepository.set_episode_content_embedding."""
        return self._episodes.set_episode_content_embedding(
            episode_uuid, embedding, model, expected_content=expected_content,
            embedding_input_sha256=embedding_input_sha256,
        )

    def episodic_twin_uuids(
        self, node_uuid: str, *, caller_namespace: str | None = None
    ) -> list[str]:
        """See EpisodeLifecycleRepository.episodic_twin_uuids."""
        return self._episodes.episodic_twin_uuids(node_uuid, caller_namespace=caller_namespace)

    def erasure_evidence_uuids(
        self, node_uuid: str, *, caller_namespace: str | None = None, include_owner: bool = True
    ) -> list[str]:
        """See EpisodeLifecycleRepository.erasure_evidence_uuids."""
        return self._episodes.erasure_evidence_uuids(
            node_uuid, caller_namespace=caller_namespace, include_owner=include_owner
        )

    def erase_target_namespace_keys(self, node_uuid: str) -> list[str]:
        """See MemoryQueries.erase_target_namespace_keys."""
        return self._memory_queries.erase_target_namespace_keys(node_uuid)

    # Erasure compensation for enrichment racing an erase (see services/erasure_compensation).
    def episode_erased_by_user(self, episode_uuid: str) -> bool:
        return self._episodes.episode_erased_by_user(episode_uuid)

    def link_erased_twin(self, episode_uuid: str, resolved_episode_uuid: str) -> bool:
        return self._episodes.link_erased_twin(episode_uuid, resolved_episode_uuid)

    def mark_erasure_leftover(
        self, episode_uuid: str, copy_uuid: str, *, require_name_proof: bool
    ) -> bool:
        return self._episodes.mark_erasure_leftover(
            episode_uuid, copy_uuid, require_name_proof=require_name_proof
        )

    def list_erasure_leftovers(self, limit: int) -> list[dict]:
        return self._episodes.list_erasure_leftovers(limit)

    def count_erasure_leftover_try(self, copy_uuid: str) -> None:
        self._episodes.count_erasure_leftover_try(copy_uuid)

    def mark_old_erasure_copies(self, limit: int) -> int:
        return mark_old_erasure_copies(self._episodes.neo4j, limit)

    def list_erased_twin_compensations(self, limit: int) -> list[dict]:
        return self._episodes.list_erased_twin_compensations(limit)

    def clear_erasure_compensation(self, episode_uuid: str) -> bool:
        return self._episodes.clear_erasure_compensation(episode_uuid)

    def erasure_compensation_pending(self, episode_uuid: str) -> bool:
        return self._episodes.erasure_compensation_pending(episode_uuid)

    def find_unlinked_erased_twin(self, episode_uuid: str) -> dict:
        return self._episodes.find_unlinked_erased_twin(episode_uuid)

    def list_unlinked_erased_queue_nodes(self, limit: int) -> list[str]:
        return self._episodes.list_unlinked_erased_queue_nodes(limit)

    def mark_compensation_checked(self, episode_uuid: str, outcome: str) -> None:
        self._episodes.mark_compensation_checked(episode_uuid, outcome)

    def erasure_derived_preview(
        self, erased_uuids: list[str], *, twin_found: bool | None = None
    ) -> dict[str, object]:
        """Classify derived graph data using the selected backend."""
        return self._backend.erasure_derived_preview(erased_uuids, twin_found=twin_found)

    def scrub_merge_audit_for_episodes(
        self,
        erased_uuids: list[str],
        deleted_entity_uuids: list[str] | None = None,
        *,
        namespace: str | None = None,
        receipt_op: str | None = None,
        attempt: ErasureAttempt | None = None,
    ) -> dict[str, object]:
        """See MemoryQueries.scrub_merge_audit_for_episodes."""
        extra: dict[str, object] = {"receipt_op": receipt_op} if receipt_op else {}
        if attempt is not None:
            extra["attempt"] = attempt
        return self._memory_queries.scrub_merge_audit_for_episodes(
            erased_uuids, deleted_entity_uuids or [], namespace=namespace, **extra)

    def scrub_merge_audit_before_erase(
        self,
        target_uuids: list[str],
        *,
        namespace: str | None = None,
        receipt_op: str | None = None,
        attempt: ErasureAttempt | None = None,
    ) -> dict[str, object]:
        """See MemoryQueries.scrub_merge_audit_before_erase."""
        extra: dict[str, object] = {"receipt_op": receipt_op} if receipt_op else {}
        if attempt is not None:
            extra["attempt"] = attempt
        return self._memory_queries.scrub_merge_audit_before_erase(
            target_uuids, namespace=namespace, **extra)

    def list_episodes_missing_content_embedding(
        self,
        namespace: str | None = None,
        limit: int = 100,
        *,
        after_uuid: str | None = None,
        model: str | None = None,
        ready_only: bool = False,
        settled_only: bool = False,
        max_failures: int | None = None,
    ) -> list[dict[str, Any]]:
        """See EpisodeLifecycleRepository.list_episodes_missing_content_embedding."""
        return self._episodes.list_episodes_missing_content_embedding(
            namespace, limit, after_uuid=after_uuid, model=model, ready_only=ready_only,
            settled_only=settled_only, max_failures=max_failures,
        )

    def record_source_embedding_failures(
        self, episode_uuids: list[str], limit: int | None = None,
    ) -> dict[str, int]:
        """See EpisodeLifecycleRepository.record_source_embedding_failures."""
        return self._episodes.record_source_embedding_failures(episode_uuids, limit)
