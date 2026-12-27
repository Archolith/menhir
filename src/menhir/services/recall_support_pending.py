"""Pending-episode fallback and waiting.

Part of RecallSupportMixin; composed by menhir.services.recall_support.
"""

from __future__ import annotations

import asyncio
import logging
from time import perf_counter
from menhir.domain.episode_nodes import EPISODE_RECALL_VISIBLE_FIELD
from menhir.domain.models import NodeScope, ProcessingState
from menhir.domain.namespace import (
    EPISODE_RECALL_NAMESPACE_FIELD,
    effective_memory_namespace,
    optional_recall_namespace,
)
from menhir.domain.verbatim_skip_status import effective_processing_row
from menhir.domain.query_privacy import query_ref
from menhir.domain.recall import QueryPreset, ScoredMemory
from menhir.domain.retrieval_trace_models import RelevanceBreakdown
from menhir.infrastructure.telemetry import record_mcp_event

_log = logging.getLogger(__name__)
_IN_FLIGHT = frozenset({ProcessingState.PENDING, ProcessingState.ENRICHING})
#: Pending fallback rows lead the result list, unscored and unchecked, so they must never fill it.
#: A smaller caller limit still applies; a larger one leaves the remaining slots to ranked results.
MAX_PENDING_FALLBACK = 3


def _record_pending_wait(
    query: str, count: int, timed_out: bool, duration_ms: int, scope: str | None,
) -> None:
    try:
        record_mcp_event(
            kind="background",
            operation="recall_pending_wait",
            payload={"query_ref": query_ref(query), "pending_count": count, "timed_out": timed_out},
            result={"wait_duration_ms": duration_ms},
            duration_ms=duration_ms,
            success=not timed_out,
            namespace=scope,
        )
    except Exception as exc:
        _log.warning("Pending wait telemetry unavailable: %s", type(exc).__name__)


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
        if limit <= 0:
            return []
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
        if self.ingest_service is None or limit <= 0:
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

        limit = min(limit, MAX_PENDING_FALLBACK)
        pending_candidates = await asyncio.to_thread(
            self.graph_adapter.fetch_relevant_pending_episodes,
            query,
            limit=limit,
            namespace=scope,
            include_session=include_session,
            session_id=session_id,
        )
        candidates = [row for row in pending_candidates if row.get("uuid") and admitted(row)]
        pending_ids = list(dict.fromkeys(str(row["uuid"]) for row in candidates))[:limit]
        if not pending_ids:
            return [], []

        wait_started = perf_counter()
        observations, timed_out = await self._poll_pending_rows(
            candidates, set(pending_ids), timeout_s)
        wait_duration_ms = int((perf_counter() - wait_started) * 1000)
        await asyncio.to_thread(
            _record_pending_wait, query, len(pending_ids), timed_out, wait_duration_ms, scope)

        unread_ids = [uuid for uuid in pending_ids if uuid not in observations]
        observations.update(await self._refresh_unread_pending_rows(unread_ids))
        # None means disappeared while polling. Never fall back to the stale initial row.
        visible = [
            row for uuid in pending_ids
            if (row := observations.get(uuid)) is not None
            # A pending candidate may have become hidden during the wait. Status reads still
            # serve it to workers, so require a new positive recall decision.
            and row.get(EPISODE_RECALL_VISIBLE_FIELD) is True
            and admitted(row)
        ]
        visible_pending_rows = [
            row for row in visible if row.get("processing_state") in _IN_FLIGHT
        ]
        ready_rows = [row for row in visible if row.get("processing_state") == ProcessingState.READY]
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
        ) if resolved_episode_uuids else {}
        resolved_linked_entity_uuids: list[str] = []
        for episode_uuid in resolved_episode_uuids:
            resolved_linked_entity_uuids.extend(linked_by_episode.get(episode_uuid, []))
        entity_uuids = list(dict.fromkeys(inline_linked_entity_uuids + resolved_linked_entity_uuids))
        return visible_pending_rows, entity_uuids

    async def _poll_pending_rows(
        self, candidates: list[dict[str, object]], admitted_ids: set[str], timeout_s: float,
    ) -> tuple[dict[str, dict[str, object] | None], bool]:
        deadline = perf_counter() + max(0.0, timeout_s)
        observations: dict[str, dict[str, object] | None] = {}
        for row in candidates:
            uuid = str(row.get("uuid") or "")
            if uuid not in admitted_ids or uuid in observations or row.get("processing_state") not in _IN_FLIGHT:
                continue
            remaining = deadline - perf_counter()
            if remaining <= 0:
                return observations, True
            updated = await self.ingest_service.wait_for_episode_processing(uuid, timeout_s=remaining)
            observations[uuid] = dict(updated) if updated is not None else None
            if updated is not None and updated.get("processing_state") in _IN_FLIGHT:
                return observations, True
        return observations, False

    async def _refresh_unread_pending_rows(
        self, uuids: list[str],
    ) -> dict[str, dict[str, object] | None]:
        if not uuids:
            return {}
        return await asyncio.to_thread(self._fetch_pending_processing_snapshot, uuids)

    def _fetch_pending_processing_snapshot(
        self, uuids: list[str],
    ) -> dict[str, dict[str, object] | None]:
        batch = getattr(self.graph_adapter, "fetch_episode_processing_batch", None)
        if not callable(batch):
            # Legacy adapters keep the single-row API, with thread switching once for the batch.
            return {
                uuid: effective_processing_row(self.graph_adapter.fetch_episode_processing(uuid))
                for uuid in uuids
            }
        wanted = set(uuids)
        snapshot: dict[str, dict[str, object] | None] = {}
        for row in batch(uuids):
            uuid = str(row.get("uuid") or "")
            if uuid in wanted:
                # Competing physical rows must not pick a winner by backend iteration order.
                snapshot[uuid] = None if uuid in snapshot else effective_processing_row(row)
        return snapshot
