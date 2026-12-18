"""Pending-episode fallback and waiting.

Part of RecallSupportMixin; composed by menhir.services.recall_support.
"""

from __future__ import annotations

import asyncio
from time import perf_counter
from menhir.domain.episode_nodes import EPISODE_RECALL_VISIBLE_FIELD
from menhir.domain.models import NodeScope, ProcessingState
from menhir.domain.namespace import (
    EPISODE_RECALL_NAMESPACE_FIELD,
    effective_memory_namespace,
    optional_recall_namespace,
)
from menhir.domain.verbatim_skip_status import effective_processing_row
from menhir.domain.recall import QueryPreset, ScoredMemory
from menhir.domain.retrieval_trace_models import RelevanceBreakdown
from menhir.infrastructure.telemetry import record_mcp_event

class RecallPendingMixin:
    """Pending-episode fallback and waiting."""

    @staticmethod
    def _session_scope_admitted(
        scope: str, owner_session_id: object, *, include_session: bool, session_id: str | None,
    ) -> bool:
        """Preserve anonymous opt-in; identified SESSION reads require their own stamp."""
        return scope != NodeScope.SESSION or (
            include_session and (session_id is None or str(owner_session_id or "") == session_id)
        )

    @staticmethod
    def _pending_fallback_results(
        pending_rows: list[dict[str, object]],
        preset: QueryPreset,
        limit: int,
        *,
        include_session: bool,
        session_id: str | None,
    ) -> list[ScoredMemory]:
        results: list[ScoredMemory] = []
        admitted = [
            row for row in pending_rows if RecallPendingMixin._session_scope_admitted(
                str(row.get("scope") or NodeScope.SESSION), row.get("session_id"),
                include_session=include_session, session_id=session_id,
            )
        ]
        for row in admitted[:limit]:
            state = str(row.get("processing_state") or ProcessingState.PENDING)
            content = row.get("content")
            breakdown = RelevanceBreakdown(
                semantic_similarity=0.0,
                adjacency_bonus=0.0,
                recency_bonus=0.0,
                prominence_bonus=0.0,
                conflict_bonus=0.0,
                type_boost=0.0,
                preset=preset.value,
                alpha=0.0,
                beta=0.0,
                gamma=0.0,
                delta=0.0,
            )
            results.append(
                ScoredMemory(
                    uuid=str(row.get("uuid") or ""),
                    name=str(row.get("name") or f"Pending memory ({state})"),
                    content=str(content) if content else None,
                    scope=str(row.get("scope") or NodeScope.SESSION),
                    memory_type="EPISODIC_PENDING",
                    final_score=0.0,
                    breakdown=breakdown,
                )
            )
        return results

    async def _wait_for_pending_episodes(
        self,
        query: str,
        limit: int,
        timeout_s: float,
        *,
        namespace: str | None = None,
        include_session: bool = True,
        session_id: str | None = None,
    ) -> tuple[list[dict[str, object]], list[str]]:
        """Wait for in-flight episodes to finish; return (visible_pending_rows, entity_uuids).

        ``visible_pending_rows`` are episodes still PENDING/ENRICHING after the wait
        (shown as fallback results). ``entity_uuids`` are entities linked from episodes
        that became READY during the wait (injected into the candidate set).
        """
        if self.ingest_service is None:
            return [], []
        scope = optional_recall_namespace(namespace)

        def admitted(row: dict[str, object]) -> bool:
            # Both query paths project the effective stored owner without a default
            # fallback. Keep the session check and the omitted/global behavior.
            owner = row.get(EPISODE_RECALL_NAMESPACE_FIELD)
            return (
                (scope is None or effective_memory_namespace(owner) == scope)
                and self._session_scope_admitted(
                    str(row.get("scope") or NodeScope.SESSION), row.get("session_id"),
                    include_session=include_session, session_id=session_id,
                )
            )

        pending_candidates = await asyncio.to_thread(
            self.graph_adapter.fetch_relevant_pending_episodes,
            query,
            limit=3,
            namespace=scope,
            include_session=include_session,
            session_id=session_id,
        )
        pending_candidates = [row for row in pending_candidates if admitted(row)]
        if not pending_candidates:
            return [], []

        wait_started = perf_counter()
        timed_out = False
        updated_rows_by_uuid: dict[str, dict[str, object]] = {}
        for row in pending_candidates:
            remaining = timeout_s - (perf_counter() - wait_started)
            if remaining <= 0:
                timed_out = True
                break
            state = str(row.get("processing_state") or "")
            if state not in {ProcessingState.PENDING, ProcessingState.ENRICHING}:
                continue
            updated = await self.ingest_service.wait_for_episode_processing(
                str(row.get("uuid") or ""),
                timeout_s=remaining,
            )
            if updated is None:
                timed_out = True
                break
            updated_rows_by_uuid[str(row.get("uuid") or "")] = dict(updated)
            if str(updated.get("processing_state") or "") in {ProcessingState.PENDING, ProcessingState.ENRICHING}:
                timed_out = True
                break

        wait_duration_ms = int((perf_counter() - wait_started) * 1000)
        record_mcp_event(
            kind="background",
            operation="recall_pending_wait",
            payload={
                "query": query,
                "pending_count": len(pending_candidates),
                "timed_out": timed_out,
            },
            result={"wait_duration_ms": wait_duration_ms},
            duration_ms=wait_duration_ms,
            success=not timed_out,
        )

        refreshed_pending_rows: list[dict[str, object]] = []
        for row in pending_candidates:
            row_uuid = str(row.get("uuid") or "")
            refreshed = updated_rows_by_uuid.get(row_uuid)
            if refreshed is None:
                refreshed = effective_processing_row(
                    await asyncio.to_thread(self.graph_adapter.fetch_episode_processing, row_uuid))
            # A pending candidate may have become hidden during the wait. Status
            # reads still serve it to workers, so require a new positive read decision.
            if (
                refreshed is not None
                and refreshed.get(EPISODE_RECALL_VISIBLE_FIELD) is True
                and admitted(refreshed)
            ):
                refreshed_pending_rows.append(refreshed)

        visible_pending_rows = [
            row for row in refreshed_pending_rows
            if str(row.get("processing_state") or "") in {ProcessingState.PENDING, ProcessingState.ENRICHING}
        ]
        ready_rows = [
            row for row in refreshed_pending_rows
            if str(row.get("processing_state") or "") == ProcessingState.READY
        ]
        resolved_episode_uuids = [
            str(row.get("resolved_episode_uuid") or "")
            for row in ready_rows
            if row.get("resolved_episode_uuid")
        ]
        inline_linked_entity_uuids = [
            str(uuid)
            for row in ready_rows
            for uuid in row.get("linked_entity_uuids", []) or []
            if uuid
        ]
        # CF-75: one round trip for every resolved episode, not one per episode. The re-ordering
        # below is not decorative -- `dict.fromkeys` downstream dedupes by FIRST occurrence, so the
        # entity order has to stay the serial loop's order or recall's candidate order shifts.
        linked_by_episode = await asyncio.to_thread(
            self.graph_adapter.fetch_linked_entity_uuids_for_episodes, resolved_episode_uuids,
        )
        resolved_linked_entity_uuids: list[str] = []
        for episode_uuid in resolved_episode_uuids:
            resolved_linked_entity_uuids.extend(linked_by_episode.get(episode_uuid, []))
        entity_uuids = list(dict.fromkeys(inline_linked_entity_uuids + resolved_linked_entity_uuids))
        return visible_pending_rows, entity_uuids
