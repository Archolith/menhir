"""Lifecycle decay, compression, deletion, and rehydration operations."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import perf_counter
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from menhir.domain.memory_types import get_policy
from menhir.domain.models import FreshnessState, NodeScope
from menhir.domain.namespace import namespace_to_group_ids
from menhir.domain.utils import days_ago
from menhir.config import MemorySettings
from menhir.infrastructure.consolidation_queries import summary_sha256
from menhir.infrastructure.cypher import Cypher
from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.infrastructure.llm import LLMAdapter

if TYPE_CHECKING:
    from menhir.core.bootstrap import UnavailableGraphitiClient, UnavailableLLMAdapter
    from menhir.services.correlation_service import CorrelationService
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.openai_rate_limit import await_with_backoff_aware_timeout
from menhir.infrastructure.pending_actions import PendingActionStore
from menhir.infrastructure.send_guard import (
    ERASE_IN_PROGRESS,
    SendRefused,
    bind_send_guard,
    ids_readable_guard,
)
from menhir.infrastructure.telemetry import (
    record_lifecycle_action,
    record_mcp_event,
    record_memory_revision_unless_erased,
)
from menhir.infrastructure.telemetry.store import telemetry_store
from menhir.services import auto_mutation_policy as amp
from menhir.services.delete_coordinator import PREPARE_FAILED, SNAPSHOT_FAILED

logger = logging.getLogger(__name__)

from menhir.services.lifecycle_models import (
    CONSOLIDATION_BATCH_SIZE,
    DECAY_BATCH_SIZE,
    DEMOTE_TTL_DAYS,
    ORPHAN_MAX_AGE_HOURS,
    PERSISTENT_EDGE_PROMOTE_THRESHOLD,
    SHARPNESS_COSINE_FLOOR,
    SHARPNESS_PROMOTE_THRESHOLD,
    ConsolidationResult,
    DecayResult,
    ProgressCallback,
    _DEFAULT_COMPRESS_DAYS,
    _DEFAULT_COMPRESS_EDGE_COUNT,
    _DEFAULT_GONE_DAYS,
    _DEFAULT_GONE_EDGE_COUNT,
    _DEFAULT_GONE_SHARPNESS,
)

#: After this many consecutive compression failures the sweep stops calling the LLM. Each call
#: costs up to 242 s of backoff before returning None, and consecutive failures are almost
#: certainly one shared outage rather than N independent ones.
_MAX_CONSECUTIVE_LLM_FAILURES = 3

#: A hung rehydration merge must not stall ingestion; a timeout takes the llm_failed path.
_LLM_CALL_TIMEOUT_S = 60.0

#: Coordinator outcomes that mean the journaled delete never got as far as the mutation: the
#: snapshot or the PREPARE row could not be written. These are failures, not refusals -- nothing
#: declined the delete on policy, gate, or bridge grounds.
_DELETE_FAILURE_REASONS = frozenset({PREPARE_FAILED, SNAPSHOT_FAILED})


class LifecycleDecayMixin:
    @staticmethod
    def should_compress(node: dict[str, Any]) -> bool:
        """Determine if an ACTIVE node should transition to COMPRESSED.

        Delegates to the node's MemoryTypePolicy for type-specific thresholds.
        """
        policy = get_policy(str(node.get("type") or "SEMANTIC"))
        return policy.should_compress(node)

    @staticmethod
    def should_delete(node: dict[str, Any]) -> bool:
        """Determine if a COMPRESSED node should transition to GONE.

        HOTFIX 2026-07-03 — GONE transitions DISABLED. The sharpness gate (<0.1) is an RRF rank
        artifact satisfied by ~59% of persistent nodes, and compression does not reset
        last_accessed — so a long-idle node can be compressed on one nightly sweep and
        irreversibly deleted on the next. 115 deletions already occurred under the broken gate.
        Deletion stays off until sharpness is computed on a lawful scale; MemoryTypePolicy
        thresholds are untouched (this wrapper is the decay sweep's single choke point).
        See .agent/archive/reviews/menhir-lifecycle-scale-probe-2026-07-03.md.
        """
        return False

    async def apply_decay(self) -> DecayResult:
        """Run the full decay lifecycle job.

        Phases: sync edge counts, recalculate sharpness, compress, delete with bridging.
        Isolation never authorizes deletion -- the degree-zero orphan-cleanup path was
        removed 2026-07-13 (see the workspace-root artifact
        .agent/plans/menhir-orphan-cleanup-removal.md).
        """
        if self._decay_lock.locked():
            logger.warning("Decay already in progress, skipping")
            return DecayResult(0, 0, 0, 0, 0, 0)

        async with self._decay_lock:
            started = perf_counter()
            result = await self._run_decay()
        duration_ms = int((perf_counter() - started) * 1000)
        record_mcp_event(
            kind="background",
            operation="decay",
            payload={},
            result={
                "edge_counts_synced": result.edge_counts_synced,
                "sharpness_recalculated": result.sharpness_recalculated,
                "compressed": result.compressed,
                "deleted": result.deleted,
                "edges_bridged": result.edges_bridged,
                "orphan_subgraphs_cleaned": result.orphan_subgraphs_cleaned,
                "delete_refused": result.delete_refused,
                "delete_failed": result.delete_failed,
                "bridge_skipped_hubs": list(result.bridge_skipped_hubs),
            },
            duration_ms=duration_ms,
            success=True,
        )
        logger.info(
            "Decay complete: synced=%d sharpness=%d compressed=%d deleted=%d bridged=%d "
            "orphans=%d delete_refused=%d delete_failed=%d skipped_hubs=%d duration_ms=%d",
            result.edge_counts_synced,
            result.sharpness_recalculated,
            result.compressed,
            result.deleted,
            result.edges_bridged,
            result.orphan_subgraphs_cleaned,
            result.delete_refused,
            result.delete_failed,
            len(result.bridge_skipped_hubs),
            duration_ms,
        )
        return result

    @staticmethod
    def _compress_content(content: str | None) -> str:
        """Return a short deterministic truncation; automatic decay uses the LLM compression path."""
        text = (content or "").strip()
        if len(text) <= 200:
            return text
        truncated = text[:200]
        last_space = truncated.rfind(" ")
        if last_space > 0:
            truncated = truncated[:last_space]
        return truncated.rstrip() + "..."

    async def _trusted_rehydration_base(
        self, node_uuid: str, state: dict[str, Any]
    ) -> tuple[str | None, str | None]:
        """The body the node's current summary replaced, and where it came from.

        ``original_content`` is trusted only while the marker written with it matches the current
        summary. Otherwise: the latest decay revision for this summary, then a legacy
        ``original_content`` of a node never rehydrated (one compression, so its body). None when
        nothing is known to belong to this compression.
        """
        summary = str(state.get("content") or "")
        stored = str(state.get("original_content") or "").strip()
        if stored and summary and state.get("compressed_summary_sha256") == summary_sha256(summary):
            return stored, "stored"
        if summary:
            archived = await asyncio.to_thread(
                telemetry_store.get_decay_original_content, node_uuid, summary
            )
            if archived:
                return archived, "decay"
        if (stored and int(state.get("rehydration_count") or 0) == 0
                and int(state.get("absorbed_count") or 0) == 0):
            return stored, "legacy"
        return None, None

    async def _merge_context(
        self, existing: str, context: str, *, sent: set[str], since: dict[str, int],
    ) -> str | None:
        """The model's merge of the two texts; ``SendRefused`` once an erase covers ``sent``."""
        readable_ids = self.graph_adapter.readable_ids
        if not sent <= await asyncio.to_thread(readable_ids, sorted(sent), since=since):
            raise SendRefused(ERASE_IN_PROGRESS)
        with bind_send_guard(ids_readable_guard(readable_ids, sent, since=since)):
            return await await_with_backoff_aware_timeout(
                self.llm.merge_content(existing, context), timeout_s=_LLM_CALL_TIMEOUT_S
            )

    async def rehydrate_node(
        self,
        node_uuid: str,
        new_context: str | None = None,
        *,
        source_node_uuid: str | None = None,
        source_episode_uuid: str | None = None,
        namespace: str | None = None,
    ) -> bool:
        """Rehydrate a COMPRESSED node back to ACTIVE.

        If contextful rehydration fails, queue a deferred SQLite action instead
        of silently flipping the node. With a ``namespace``, a node outside it is left
        entirely alone, its pending actions included.
        """
        erasure_epochs = dict(await asyncio.to_thread(self.graph_adapter.namespace_erasure_epochs))
        metadata = await asyncio.to_thread(self.graph_adapter.fetch_candidate_metadata, [node_uuid])
        if not metadata:
            return False

        scope = {"namespace": namespace} if namespace is not None else {}
        # What the write must still find on the node: the summary and the stored base it read.
        state = await asyncio.to_thread(
            self.graph_adapter.fetch_rehydration_state, node_uuid, **scope
        )
        if namespace is not None and state.get("found") is False:
            return False

        node = metadata[0]
        freshness = str(node.get("freshness") or FreshnessState.ACTIVE)
        if freshness != FreshnessState.COMPRESSED:
            await asyncio.to_thread(self.pending_actions.complete, node_uuid, "rehydrate")
            return False

        source_uuid = source_episode_uuid or source_node_uuid
        context_text = str(new_context or "").strip()
        read_summary = state.get("content")
        read_base = state.get("original_content")
        # A node never erased has no fence row: its epoch is 0, not "unknown".
        read_epoch = int(state.get("fence_epoch") or 0)
        if state.get("found") is False or state.get("rederive_pending"):
            # An erase scrubbed this node and it waits for rederive: nothing it holds is trusted,
            # and the pending action (if any) stays for the rederive to settle.
            return False
        base, base_source = await self._trusted_rehydration_base(node_uuid, state)
        if not context_text:
            # Restore only a body known to belong to this compression; otherwise a state flip.
            updated = await asyncio.to_thread(
                self.graph_adapter.complete_rehydration,
                node_uuid,
                base,
                read_summary=read_summary,
                read_base=read_base,
                read_epoch=read_epoch,
                **scope,
            )
            if updated:
                await asyncio.to_thread(self.pending_actions.complete, node_uuid, "rehydrate")
                record_lifecycle_action(
                    action="rehydrate",
                    node_uuid=node_uuid,
                    trigger="manual",
                    before_freshness=FreshnessState.COMPRESSED,
                    after_freshness=FreshnessState.ACTIVE,
                    llm_used=False,
                )
            return updated

        # R2 CF-329: pending rows name the context's episode by source_uuid and never store its
        # text; a later rehydrate gets fresh episode content from its caller.
        if self.llm is None:
            await asyncio.to_thread(
                self.pending_actions.upsert,
                node_uuid,
                "rehydrate",
                source_uuid=source_uuid,
                failure_reason="no_llm",
            )
            return False

        # Base: the body the last compression replaced (see _trusted_rehydration_base); failing
        # that the summary read with the erasure epoch. Neither the oldest archive row nor the
        # unmasked candidate metadata is used: the G-copy fence cannot see an SQLite source.
        archived_content = base
        existing_content = archived_content or str(read_summary or "").strip()

        # Log which source was used for debugging/audit
        if archived_content:
            logger.debug(
                "Rehydration: using archived original content for node=%s (archive_len=%d)",
                node_uuid,
                len(archived_content),
            )

        if not existing_content:
            await asyncio.to_thread(
                self.pending_actions.upsert,
                node_uuid,
                "rehydrate",
                source_uuid=source_uuid,
                failure_reason="missing_existing_content",
            )
            return False

        try:
            merged = await self._merge_context(
                existing_content, context_text,
                sent={node_uuid, *([source_uuid] if source_uuid else [])}, since=erasure_epochs,
            )
        except SendRefused:
            await asyncio.to_thread(
                self.pending_actions.upsert,
                node_uuid,
                "rehydrate",
                source_uuid=source_uuid,
                failure_reason="erase_in_progress",
            )
            return False
        except TimeoutError:
            logger.warning("Rehydrate LLM merge timed out for node=%s; queueing llm_failed", node_uuid)
            merged = None
        if merged is None:
            await asyncio.to_thread(
                self.pending_actions.upsert,
                node_uuid,
                "rehydrate",
                source_uuid=source_uuid,
                failure_reason="llm_failed",
            )
            return False

        # G-copy (CF-338): the merge copies the archived original and the context's episode.
        updated = await asyncio.to_thread(
            self.graph_adapter.complete_rehydration,
            node_uuid,
            merged,
            read_summary=read_summary,
            read_base=read_base,
            source_uuids=tuple(u for u in (source_uuid,) if u),
            read_epoch=read_epoch,
            **scope,
        )
        if updated:
            await asyncio.to_thread(self.pending_actions.complete, node_uuid, "rehydrate")
            record_lifecycle_action(
                action="rehydrate",
                node_uuid=node_uuid,
                trigger="manual",
                before_freshness=FreshnessState.COMPRESSED,
                after_freshness=FreshnessState.ACTIVE,
                llm_used=True,
            )
            await asyncio.to_thread(
                record_memory_revision_unless_erased,
                node_uuid=node_uuid,
                field="content",
                old_value=existing_content,
                new_value=merged,
                changed_by="consolidation",
                read_epoch=read_epoch,
            )
        else:
            await asyncio.to_thread(
                self.pending_actions.upsert,
                node_uuid,
                "rehydrate",
                source_uuid=source_uuid,
                failure_reason="complete_rehydration_failed",
            )
        return updated

    async def _covered_by_erase(self, uuid: str, candidate: dict[str, Any]) -> bool:
        """Whether an erase has covered the candidate since the listing read its text."""
        since = {str(candidate.get("fence_key") or ""): int(candidate.get("fence_epoch") or 0)}
        return uuid not in await asyncio.to_thread(
            self.graph_adapter.readable_ids, [uuid], since=since
        )

    async def _compress_candidate(
        self, candidate: dict[str, Any], uuid: str, consecutive_llm_failures: int
    ) -> tuple[bool, int]:
        """Compress one decay candidate; returns (compressed, updated consecutive LLM failures)."""
        raw = candidate.get("content") or candidate.get("summary") or ""
        if not raw.strip():
            # Nothing to compress. Name-only entity nodes (~52% of the entity layer) carry no
            # content/summary body: their value is in their edges and the episodes that reference
            # them. Skip without calling the LLM and without recording a pending action:
            # compress_content("") hits the empty-prompt guard and returns None, which was being
            # mislabeled failure_reason="llm_failed" and re-selected every sweep.
            return False, consecutive_llm_failures
        if self.llm is None:
            await asyncio.to_thread(self.pending_actions.upsert, uuid, "compress", failure_reason="no_llm")
            return False, consecutive_llm_failures
        if consecutive_llm_failures >= _MAX_CONSECUTIVE_LLM_FAILURES:
            await asyncio.to_thread(self.pending_actions.upsert, uuid, "compress", failure_reason="llm_breaker_open")
            return False, consecutive_llm_failures
        if await self._covered_by_erase(uuid, candidate):
            return False, consecutive_llm_failures
        guard = ids_readable_guard(
            self.graph_adapter.readable_ids,
            [uuid],
            since={str(candidate.get("fence_key") or ""): int(candidate.get("fence_epoch") or 0)},
        )
        try:
            with bind_send_guard(guard):
                summary = await self.llm.compress_content(raw)
        except SendRefused:
            return False, consecutive_llm_failures
        if not summary or not summary.strip():
            await asyncio.to_thread(self.pending_actions.upsert, uuid, "compress", failure_reason="llm_failed")
            return False, consecutive_llm_failures + 1
        # G-copy (CF-338): the epoch was read with the content the summary came from. The node
        # type's own idle window is re-checked under the node lock, not the sweep's flat floor.
        compress_days = get_policy(str(candidate.get("type") or "SEMANTIC")).compress_days
        if not await asyncio.to_thread(
            self.graph_adapter.compress_node,
            uuid,
            summary,
            read_content=candidate.get("content"),
            read_summary=candidate.get("summary"),
            min_days_since_accessed=compress_days,
            read_epoch=int(candidate.get("fence_epoch") or 0),
            fence_key=str(candidate.get("fence_key") or "") or None,
        ):
            return False, 0
        await asyncio.to_thread(self.pending_actions.complete, uuid, "compress")
        # The archive row is written only AFTER the fenced graph write committed: a vetoed
        # compression leaves no copy of erased text in SQLite. compress_node itself keeps the body
        # on the node (original_content + digest), so a crash before this row loses nothing; the
        # insert is conditional on the node not being an erasure subject, so an erase that
        # committed after the graph write cannot be followed by a late archive row.
        await asyncio.to_thread(
            record_memory_revision_unless_erased,
            node_uuid=uuid,
            field="content",
            old_value=raw,
            new_value=summary,
            changed_by="decay",
            read_epoch=int(candidate.get("fence_epoch") or 0),
        )
        record_lifecycle_action(
            action="compress",
            node_uuid=uuid,
            trigger="decay_sweep",
            before_freshness=FreshnessState.ACTIVE,
            after_freshness=FreshnessState.COMPRESSED,
            llm_used=True,
        )
        return True, 0

    async def _run_decay(self) -> DecayResult:
        """Internal decay implementation."""
        edge_counts_synced = await asyncio.to_thread(self.graph_adapter.sync_edge_counts)
        sharpness_recalculated = 0
        compressed = 0
        deleted = 0
        edges_bridged = 0

        active_candidates = await asyncio.to_thread(
            self.graph_adapter.fetch_decay_candidates,
            FreshnessState.ACTIVE,
            min_days_since_accessed=_DEFAULT_COMPRESS_DAYS,
            max_edge_count=_DEFAULT_COMPRESS_EDGE_COUNT,
        )
        # Persist the whole selection before processing. Skips and temporary failures still
        # yield their place next run; a marker-write failure aborts instead of hiding stalled progress.
        if active_candidates:
            await asyncio.to_thread(
                self.graph_adapter.mark_decay_candidates_selected,
                [str(row["uuid"]) for row in active_candidates],
            )

        consecutive_llm_failures = 0
        for candidate in active_candidates:
            uuid = str(candidate.get("uuid") or "")
            query = str(candidate.get("content") or candidate.get("summary") or candidate.get("name") or "")
            if await self._covered_by_erase(uuid, candidate):
                continue  # its text must not reach the search embedder; a later run lists it again
            guard = ids_readable_guard(
                self.graph_adapter.readable_ids,
                [uuid],
                since={str(candidate.get("fence_key") or ""): int(candidate.get("fence_epoch") or 0)},
            )
            try:
                with bind_send_guard(guard):
                    similar_count = await self._count_similar_nodes(
                        query, exclude_uuid=uuid,
                        namespace=str(candidate.get("namespace") or "default"),
                    )
            except SendRefused:
                continue  # covered by an erase that began mid-count; a later run lists it again
            if similar_count < 0:
                logger.warning("Skipping decay sharpness update for %s - similar count unavailable", uuid)
                continue
            sharpness = self.compute_sharpness(similar_count)
            await asyncio.to_thread(self.graph_adapter.update_sharpness, uuid, sharpness)
            sharpness_recalculated += 1

            candidate["sharpness"] = sharpness
            candidate["last_accessed_days_ago"] = days_ago(candidate.get("last_accessed"))
            if self.should_compress(candidate):
                did_compress, consecutive_llm_failures = await self._compress_candidate(
                    candidate, uuid, consecutive_llm_failures
                )
                compressed += int(did_compress)

        delete_candidates = await asyncio.to_thread(
            self.graph_adapter.fetch_decay_candidates,
            FreshnessState.COMPRESSED,
            min_days_since_accessed=_DEFAULT_GONE_DAYS,
            max_edge_count=_DEFAULT_GONE_EDGE_COUNT,
            max_sharpness=_DEFAULT_GONE_SHARPNESS,
        )
        if delete_candidates:
            await asyncio.to_thread(
                self.graph_adapter.mark_decay_candidates_selected,
                [str(row["uuid"]) for row in delete_candidates],
            )
        proposed_deletes: list[tuple[str, str | None, str]] = []
        delete_refusals: dict[str, str] = {}
        delete_failures = 0
        skipped_hubs: list[str] = []
        for candidate in delete_candidates:
            candidate["last_accessed_days_ago"] = days_ago(candidate.get("last_accessed"))
            if self.should_delete(candidate):
                del_uuid = str(candidate.get("uuid") or "")
                # Automatic deletion is gated by MENHIR_AUTO_DELETE_MODE: only "on" deletes.
                delete_mode = amp.auto_delete_mode()
                if delete_mode != "on":
                    if delete_mode == "propose" and del_uuid:
                        proposed_deletes.append((
                            del_uuid, None,
                            amp.proposal_context(
                                amp.AUTO_DELETE_PROPOSED, "decay_sweep",
                                edge_count=candidate.get("edge_count"),
                                sharpness=candidate.get("sharpness"),
                            ),
                        ))
                    continue
                # Journaled: snapshot, PREPARE, one re-checking statement, verify, commit.
                try:
                    outcome = await asyncio.to_thread(
                        self._delete_coordinator().delete_decayed_node,
                        del_uuid,
                        candidate=candidate,
                        min_days=_DEFAULT_GONE_DAYS,
                        max_edge_count=_DEFAULT_GONE_EDGE_COUNT,
                        max_sharpness=_DEFAULT_GONE_SHARPNESS,
                    )
                except Exception:  # noqa: BLE001 -- one node's failure must not end the sweep
                    delete_failures += 1
                    logger.exception("decay delete of %s failed; continuing the sweep", del_uuid)
                    continue
                deleted_uuids = outcome.get("deleted") or []
                deleted += len(deleted_uuids)
                edges_bridged += int(outcome.get("edges_bridged", 0))
                skipped_hubs.extend(str(u) for u in outcome.get("bridge_skipped_hubs") or [])
                if deleted_uuids:
                    await asyncio.to_thread(amp.complete_proposals, amp.DELETE_PROPOSAL, [del_uuid])
                    record_lifecycle_action(
                        action="gone",
                        node_uuid=del_uuid,
                        trigger="decay_sweep",
                        before_freshness=FreshnessState.COMPRESSED,
                        after_freshness="gone",
                        llm_used=False,
                    )
                else:
                    reason = str(outcome.get("reason") or "not_deleted")
                    if reason in _DELETE_FAILURE_REASONS:
                        # The snapshot or the PREPARE row could not be written, so nothing ever
                        # refused the delete: the coordinator failed. Counted and logged as such.
                        delete_failures += 1
                        logger.warning("decay delete of %s failed: %s", del_uuid, reason)
                    else:
                        delete_refusals[del_uuid] = reason
                        logger.info("decay delete of %s declined: %s", del_uuid, reason)

        if proposed_deletes:
            await asyncio.to_thread(amp.record_proposals, amp.DELETE_PROPOSAL, proposed_deletes)
            logger.info("auto delete: decay proposed %d node(s), none deleted", len(proposed_deletes))

        # Degree-zero orphan cleanup was REMOVED (2026-07-13). It inferred physical-deletion
        # eligibility from node isolation alone -- bypassing freshness, memory type, age,
        # sharpness, and the deletion gate -- and destroyed ~24 unrecoverable production
        # memories. A normal decay sweep must never delete a node for being isolated; an
        # isolated node (e.g. a sole neighbour left after bridge_and_delete) is benign.
        # orphan_subgraphs_cleaned is retained as a hard-pinned 0 for output/telemetry/replay
        # compatibility (removing the field is a separate follow-up). Physical deletion, if
        # ever built, goes through an explicit terminal-state reaper -- see
        # .agent/plans/menhir-terminal-reaper.md and the merge/decay lifecycle review (P0).
        orphan_subgraphs_cleaned = 0
        logger.info(
            "Decay selection: active_selected=%d compressed_selected=%d sharpness=%d compressed=%d deleted=%d",
            len(active_candidates), len(delete_candidates), sharpness_recalculated, compressed, deleted,
        )
        if delete_refusals or delete_failures or skipped_hubs:
            logger.warning(
                "Decay delete: refused=%d failed=%d bridge_skipped_hubs=%s",
                len(delete_refusals), delete_failures, skipped_hubs,
            )
        return DecayResult(
            edge_counts_synced=edge_counts_synced,
            sharpness_recalculated=sharpness_recalculated,
            compressed=compressed,
            deleted=deleted,
            edges_bridged=edges_bridged,
            orphan_subgraphs_cleaned=orphan_subgraphs_cleaned,
            delete_refused=len(delete_refusals),
            delete_failed=delete_failures,
            bridge_skipped_hubs=tuple(skipped_hubs),
        )
