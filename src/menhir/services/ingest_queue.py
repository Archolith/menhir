"""Ingest configuration, budget, queue, recovery, and shutdown operations."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic, perf_counter
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx

from menhir.domain import IngestResult, IngestStatus, MemorySession
from menhir.domain.models import ProcessingState
from menhir.infrastructure import GraphitiClient, LLMAdapter, MemoryGraphAdapter
from menhir.infrastructure.git_log import current_head
from menhir.infrastructure.paths import repo_root_for_project

if TYPE_CHECKING:
    from menhir.core.bootstrap import (
        UnavailableGraphitiClient,
        UnavailableLLMAdapter,
    )
from menhir.services.scheduler_protocols import LifecycleServiceProtocol
from menhir.infrastructure.observability import (
    LLMUsageEvent,
    reset_llm_usage_callback,
    set_llm_usage_callback,
)
from menhir.infrastructure.telemetry import (
    record_episode_task_event,
    record_lifecycle_event,
)
from menhir.domain.utils import source_confidence_for
from menhir.infrastructure.circuit_breaker import CircuitOpenError
from menhir.infrastructure.graphiti_extraction_policy import clear_extraction_receipt
from menhir.services.enrichment_steps import (
    EnrichmentContext,
    add_episode_with_timeout,
    build_episode_preflight_rejection,
    handle_enrichment_failure,
    run_graphiti_extraction,
    run_preflight_rejection,
    stamp_and_finalize,
)
from menhir.services.ingest_gate import IngestGate
from menhir.services.scheduler_lease import enrichment_allowed

logger = logging.getLogger(__name__)

from menhir.services.ingest_models import (
    _belief_commit_context,
    _parse_occurred_at,
)

def session_budget_key(episode_uuid: str, session_id: str | None) -> str:
    """The window key. One definition, because the pre-attempt gate and the per-call reservation
    MUST agree -- two spellings of "which session is this" would silently meter two windows."""
    return session_id or f"episode:{episode_uuid}"


_SESSION_WINDOW_PRUNE_FLOOR = 64


def _reclaim_expired_session_windows(
    ledger: dict[str, deque[float]], countdown: int, now: float, window_s: float
) -> int:
    """Under the ledger lock, remove only windows whose newest debit has expired.

    Space sweeps by at least the number of surviving keys for amortized constant work.
    Return the number of ledger operations until the next sweep.
    """
    if countdown > 1:
        return countdown - 1
    expired = [key for key, calls in ledger.items() if not calls or now - calls[-1] >= window_s]
    for key in expired:
        del ledger[key]
    return max(_SESSION_WINDOW_PRUNE_FLOOR, len(ledger))


class IngestQueueMixin:
    def configure(
        self,
        *,
        graphiti_add_episode_timeout_s: float | None = None,
        graphiti_episode_max_estimated_tokens: int | None = None,
        canonical_self_binding_mode: str | None = None,
        inferred_self_mode: str | None = None,
        max_llm_calls_per_session_window: int | None = None,
        llm_session_window_seconds: int | None = None,
        max_llm_calls_per_enrichment_job: int | None = None,
        record_detailed_revisions: bool | None = None,
        enrichment_enabled: bool | None = None,
        enrichment_disabled_reason: str | None = None,
        ingest_concurrency: int | None = None,
        source_memories_enabled: bool | None = None,
        assistant_turns_store_only: bool | None = None,
        graphiti_replay_capture: bool | None = None,
        result_settings_sha256: str | None = None,
    ) -> None:
        """Apply runtime configuration values derived from MemorySettings."""
        if graphiti_add_episode_timeout_s is not None:
            self._graphiti_add_episode_timeout_s = max(
                1.0, float(graphiti_add_episode_timeout_s)
            )
        if canonical_self_binding_mode is not None:
            self._canonical_self_binding_mode = str(canonical_self_binding_mode)
        if inferred_self_mode is not None:
            self._inferred_self_mode = str(inferred_self_mode)
        if graphiti_episode_max_estimated_tokens is not None:
            self._graphiti_episode_max_estimated_tokens = max(
                0, int(graphiti_episode_max_estimated_tokens)
            )
        if max_llm_calls_per_session_window is not None:
            self._budget_settings_max_calls = max(
                1, int(max_llm_calls_per_session_window)
            )
        if llm_session_window_seconds is not None:
            self._budget_settings_window_s = max(1, int(llm_session_window_seconds))
        if max_llm_calls_per_enrichment_job is not None:
            self._budget_settings_max_per_job = max(
                1, int(max_llm_calls_per_enrichment_job)
            )
        if record_detailed_revisions is not None:
            self._settings_record_revisions = bool(record_detailed_revisions)
        if enrichment_enabled is not None:
            self._enrichment_enabled = bool(enrichment_enabled)
        if enrichment_disabled_reason is not None:
            self._enrichment_disabled_reason = str(enrichment_disabled_reason)
        if ingest_concurrency is not None:
            new_concurrency = max(1, int(ingest_concurrency))
            if new_concurrency != self._ingest_concurrency:
                self._ingest_concurrency = new_concurrency
                # Rebuild lazily so the new bound takes effect (configure runs at
                # bootstrap, before the worker(s) start).
                self._ingest_gate_obj = None
        if source_memories_enabled is not None:
            self._source_memories_enabled = bool(source_memories_enabled)
        if assistant_turns_store_only is not None:
            self._assistant_turns_store_only = bool(assistant_turns_store_only)
        if graphiti_replay_capture is not None:
            self._graphiti_replay_capture = bool(graphiti_replay_capture)
        if result_settings_sha256 is not None:
            self._result_settings_sha256 = str(result_settings_sha256)

    def _gate(self) -> IngestGate:
        """The ingestion gate (bounded concurrency + per-namespace serialization)."""
        if self._ingest_gate_obj is None:
            self._ingest_gate_obj = IngestGate(self._ingest_concurrency)
        return self._ingest_gate_obj

    def enrichment_enabled(self) -> bool:
        return self._enrichment_enabled

    def enrichment_disabled_reason(self) -> str:
        return self._enrichment_disabled_reason

    def _queue(self) -> asyncio.Queue[str]:
        if self._pending_queue is None:
            self._pending_queue = asyncio.Queue()
        return self._pending_queue

    def get_queue_depth(self) -> int:
        """Return the current in-memory enrichment queue depth."""

        if self._pending_queue is None:
            return 0
        return self._pending_queue.qsize()

    def get_failed_enrichment_count(self) -> int:
        """Return the number of failed enrichment attempts observed in this runtime."""

        return self._failed_enrichments

    def get_max_enrichment_attempts(self) -> int:
        """Expose the retry ceiling used by the scheduler."""

        return self._max_enrichment_attempts

    def get_context_window_retry_attempts(self) -> int:
        """Expose the extended retry ceiling for context-window errors."""

        return self._context_window_retry_attempts

    def get_llm_session_window_seconds(self) -> int:
        """Expose the session budget's window length, as a retry-delay floor.

        A session-window refusal clears only when the window rolls, so the scheduler has to
        defer past it rather than apply the ordinary backoff -- which starts at 30s against a
        900s window and would burn every attempt inside the same dead window.
        """

        return self._budget_settings_window_s

    def _enrichment_allowed(self) -> bool:
        """Single-process gate: may this process run enrichment now? One SQLite read, no caching."""
        return enrichment_allowed(strict=self.require_scheduler_lease)

    def _enrichment_gate_passes(self) -> bool:
        """`_enrichment_allowed()` plus a log line once per open/closed transition."""
        allowed = self._enrichment_allowed()
        if allowed != self._enrichment_gate_open:
            self._enrichment_gate_open = allowed
            if allowed:
                logger.info("Enrichment workers permitted (scheduler lease gate open)")
            else:
                logger.warning(
                    "Enrichment workers not started: this process does not hold a provable "
                    "scheduler lease (single-process rule)"
                )
        return allowed

    async def _ensure_enrichment_worker(self) -> bool:
        """Start the worker pool; return False when this process has no consumer for the queue."""
        if not self._enrichment_enabled:
            return False
        if not self._enrichment_gate_passes():
            return False
        self._queue()
        # Prune finished loops, then top up to the configured concurrency. Each loop is an
        # independent consumer of the shared queue; per-episode claims are atomic, so N
        # loops never double-process, and the IngestGate bounds real parallelism.
        self._worker_tasks = [t for t in self._worker_tasks if not t.done()]
        while len(self._worker_tasks) < self._ingest_concurrency:
            self._worker_tasks.append(
                asyncio.create_task(
                    self._enrichment_worker_loop(),
                    name=f"menhir-enrichment-{len(self._worker_tasks)}",
                )
            )
        return True

    async def _enqueue_pending_episode(self, episode_uuid: str) -> bool:
        """Put the id on the in-memory queue; False when it was already queued (#879)."""
        if episode_uuid in self._queued_episode_ids:
            return False
        queue = self._queue()
        self._queued_episode_ids.add(episode_uuid)
        try:
            await queue.put(episode_uuid)
        except BaseException:
            self._queued_episode_ids.discard(episode_uuid)
            raise
        record_lifecycle_event(
            component="ingest_queue",
            event="episode_enqueued",
            state="completed",
            episode_uuid=episode_uuid,
            details={"queue_depth": queue.qsize()},
        )
        queue_depth = queue.qsize()
        if queue_depth > self._queue_warning_depth:
            logger.warning("Pending enrichment queue backlog depth=%s", queue_depth)
        return True

    async def _recover_stale_episode_leases(self, limit: int = 100) -> tuple[int, int]:
        """Reset expired ENRICHING leases and enqueue all retryable episodes."""

        if not self._enrichment_gate_passes():
            return 0, 0
        exhausted_pending = await asyncio.to_thread(
            self.graph_adapter.fail_exhausted_pending_episodes,
            max_attempts=self._max_enrichment_attempts,
        )
        transient_exhausted = await asyncio.to_thread(
            self.graph_adapter.fail_transient_exhausted_pending_episodes
        )
        orphaned_resets = await asyncio.to_thread(
            self.graph_adapter.reset_orphaned_enriching_episodes,
            max_attempts=self._max_enrichment_attempts,
        )
        stale_resets = await asyncio.to_thread(
            self.graph_adapter.reset_stale_enriching_episodes,
            max_attempts=self._max_enrichment_attempts,
        )
        # Runs regardless of MENHIR_INFERRED_SELF_MODE: a skip recorded while the mode was on
        # must still be revoked after it is turned off. Before the PENDING listing so revoked
        # clients are enqueued this pass.
        reenable = getattr(self.graph_adapter, "reenable_verbatim_skips", None)
        if reenable is not None:
            try:
                revoked = await asyncio.to_thread(reenable, limit=limit)
            except Exception as exc:  # noqa: BLE001 - a failed sweep must not stall recovery
                logger.error("Verbatim-skip re-enable sweep failed (%s); retried next pass", type(exc).__name__)
            else:
                if revoked:
                    logger.warning("Re-enabled %d verbatim-skipped client episodes", len(revoked))
        episode_ids = await asyncio.to_thread(
            self.graph_adapter.list_pending_episode_uuids,
            max_attempts=self._max_enrichment_attempts,
            limit=limit,
        )
        enqueued = 0
        for episode_uuid in episode_ids:
            # Count only ids this sweep actually put on the queue.
            if await self._enqueue_pending_episode(episode_uuid):
                enqueued += 1
        if orphaned_resets > 0:
            logger.warning(
                "Recovered %d orphaned ENRICHING rows for worker=%s",
                orphaned_resets,
                self._worker_id,
            )
        if stale_resets > 0:
            logger.warning(
                "Recovered %d stale enrichment leases for worker=%s",
                stale_resets,
                self._worker_id,
            )
        if exhausted_pending > 0:
            logger.warning(
                "Marked %d exhausted pending episodes failed for worker=%s",
                exhausted_pending,
                self._worker_id,
            )
        if transient_exhausted > 0:
            logger.warning(
                "Marked %d transient-exhausted pending episodes failed for worker=%s",
                transient_exhausted,
                self._worker_id,
            )
        return stale_resets + orphaned_resets, enqueued

    async def _check_session_budget(
        self, episode_uuid: str, session_id: str | None
    ) -> float | None:
        """Check rolling-window session budget. Returns retry_after_s if exceeded, else None."""

        budget_key = session_budget_key(episode_uuid, session_id)
        retry_after_s = self._session_window_retry_after(budget_key)
        if retry_after_s is not None:
            logger.warning(
                "LLM session budget exceeded for episode %s (%d calls in %ds). "
                "Episode queued for retry in %.1fs.",
                episode_uuid,
                len(self._session_llm_call_times.get(budget_key, ())),
                self._budget_settings_window_s,
                retry_after_s,
            )
        return retry_after_s

    def _session_window_retry_after(self, budget_key: str) -> float | None:
        """READ-ONLY window check: is this session already out of budget?

        It no longer APPENDS. That single line was the CF-79 session defect: one timestamp per
        enrichment ATTEMPT meant an attempt making twenty model calls consumed the same slot as
        one making a single call, so the control bounded attempt RATE and never call VOLUME.

        The ledger is now written by `reserve_session_llm_call`, once per actual model call. This
        stays as the pre-attempt gate -- refusing to START work whose budget is already spent is
        cheaper than refusing it mid-extraction, and it keeps the existing retry-after behaviour
        that requeues the episode rather than failing it.

        A key with no ledger gets none created: the check is a read, so a key that never spent a
        call leaves no entry behind for the sweep to have to reclaim.
        """
        window_s = self._budget_settings_window_s
        with self._session_llm_call_lock:
            now = monotonic()
            self._session_llm_prune_countdown = _reclaim_expired_session_windows(
                self._session_llm_call_times,
                getattr(self, "_session_llm_prune_countdown", 0),
                now,
                window_s,
            )
            calls = self._session_llm_call_times.get(budget_key)
            while calls and now - calls[0] >= window_s:
                calls.popleft()
            if not calls:
                # Fully expired (or never existed): drop the residue and admit the session.
                self._session_llm_call_times.pop(budget_key, None)
                return None
            if len(calls) >= self._budget_settings_max_calls:
                return max(1.0, window_s - (now - calls[0]))
        return None

    def reserve_session_llm_call(self, budget_key: str, *, report_only: bool = False) -> bool:
        """Return whether this call fits the session budget.

        An over-limit report-only call still runs, so record it and return False for logging.
        Enforced refusals leave the window unchanged.

        Called from the LLM usage callback on `phase="started"`, so the ledger counts CALLS.

        Thread-safe by construction rather than by convention: `graphiti_client` dispatches model
        calls through `asyncio.to_thread`, so this runs on worker threads as well as the loop.
        The critical section is a deque trim, a length compare and -- once per sweep period -- the
        expired-window reclamation, which is why a threading lock briefly held from the event loop
        is acceptable here. Time is sampled inside the lock so the reservation, the trim and the
        sweep all judge expiry against the same instant.
        """
        window_s = self._budget_settings_window_s
        with self._session_llm_call_lock:
            now = monotonic()
            # Reclaim BEFORE taking this key's deque: the sweep may drop the very key being
            # reserved, and a deque read first would then be an orphan this append disappears
            # into -- losing a live debit.
            self._session_llm_prune_countdown = _reclaim_expired_session_windows(
                self._session_llm_call_times,
                getattr(self, "_session_llm_prune_countdown", 0),
                now,
                window_s,
            )
            calls = self._session_llm_call_times.get(budget_key)
            while calls and now - calls[0] >= window_s:
                calls.popleft()
            if calls is not None and len(calls) >= self._budget_settings_max_calls:
                if report_only:
                    # Only the latest N calls determine when a new slot opens.
                    while len(calls) >= self._budget_settings_max_calls:
                        calls.popleft()
                    calls.append(now)
                return False
            if calls is None:
                calls = deque()
                self._session_llm_call_times[budget_key] = calls
            calls.append(now)
        return True

    async def resume_pending_episodes(self, limit: int = 100) -> int:
        """Requeue any persisted pending episodes on runtime startup."""

        if not self._enrichment_enabled:
            record_lifecycle_event(
                component="ingest_queue",
                event="resume_pending_episodes_service",
                state="skipped",
                details={
                    "limit": limit,
                    "reason": self._enrichment_disabled_reason or "enrichment_disabled",
                },
            )
            return 0
        record_lifecycle_event(
            component="ingest_queue",
            event="resume_pending_episodes_service",
            state="started",
            details={"limit": limit},
        )
        await self._ensure_enrichment_worker()
        if not self._enrichment_gate_passes():
            record_lifecycle_event(
                component="ingest_queue",
                event="resume_pending_episodes_service",
                state="skipped",
                details={"limit": limit, "reason": "no_scheduler_lease"},
            )
            return 0
        _, queued = await self._recover_stale_episode_leases(limit=limit)
        record_lifecycle_event(
            component="ingest_queue",
            event="resume_pending_episodes_service",
            state="completed",
            details={"limit": limit, "queued": queued},
        )
        return queued

    async def recover_stale_enrichment_leases(
        self, limit: int = 100
    ) -> tuple[int, int]:
        """Recover stale leases and re-enqueue retryable pending work."""

        if not self._enrichment_enabled:
            return 0, 0
        await self._ensure_enrichment_worker()
        return await self._recover_stale_episode_leases(limit=limit)

    async def enqueue_pending_episode(self, episode_uuid: str) -> bool:
        """Queue one already-pending episode for worker pickup."""

        if not self._enrichment_enabled:
            return False
        row = await asyncio.to_thread(self.graph_adapter.fetch_episode_processing, episode_uuid)
        if row is None or row.get("processing_state") != ProcessingState.PENDING:
            return False
        # No consumer in this process: an in-memory enqueue nothing drains is not a success. The
        # durable row stays, so the lease holder's recovery picks it up (#879).
        if not await self._ensure_enrichment_worker():
            return False
        if episode_uuid in self._queued_episode_ids:
            return False
        return await self._enqueue_pending_episode(episode_uuid)

    async def requeue_failed_episode(self, episode_uuid: str) -> bool:
        """Enqueue one already-failed episode for an explicit retry attempt."""

        if not self._enrichment_enabled:
            return False
        row = await asyncio.to_thread(self.graph_adapter.fetch_episode_processing, episode_uuid)
        if row is None or row.get("processing_state") != ProcessingState.FAILED:
            return False
        # No consumer in this process: an in-memory enqueue nothing drains is not a success. The
        # durable row stays, so the lease holder's recovery picks it up (#879).
        if not await self._ensure_enrichment_worker():
            return False
        if episode_uuid in self._queued_episode_ids:
            return False
        return await self._enqueue_pending_episode(episode_uuid)

    async def shutdown(self) -> int:
        """Stop the in-process worker and release leases owned by this runtime."""

        # Stop the workers first, then release off the loop. The release writes the in-flight
        # episode, which an open publish locks inside an async transaction only this loop can
        # commit; releasing on the loop before cancelling hung shutdown (#601).
        # test_shutdown_does_not_block_the_loop_on_a_locked_episode exercises that race.
        workers = self._worker_tasks
        try:
            for worker in workers:
                if not worker.done():
                    worker.cancel()
            for worker in workers:
                with contextlib.suppress(asyncio.CancelledError):
                    await worker
        finally:
            released = await asyncio.to_thread(
                self.graph_adapter.release_worker_episode_leases,
                self._worker_id,
                max_attempts=self._max_enrichment_attempts,
            )
        self._worker_tasks = []
        self._pending_queue = None
        self._queued_episode_ids.clear()
        record_lifecycle_event(
            component="ingest_queue",
            event="shutdown",
            state="completed",
            details={"worker_id": self._worker_id, "released": released},
        )
        return released
