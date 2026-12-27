"""Conflict, scheduler, telemetry, and mutation operations for the in-process backend adapter."""

from __future__ import annotations

import inspect
import logging
import threading
from typing import TYPE_CHECKING, Any

from menhir.config import redact_uri_credentials
from menhir.core.tenancy import pinned_namespace, require_own_object
from menhir.domain.episode_nodes import EPISODE_RECALL_VISIBLE_FIELD
from menhir.domain.namespace import EPISODE_RECALL_NAMESPACE_FIELD, namespace_spellings
from menhir.infrastructure.providers import ProviderConfig
from menhir.services.embedding_identity import (
    LEGACY_EMBEDDING_MODELS,
    comparable_model,
    embedder_model_name,
)

from .backend_shared import _to_jsonable

if TYPE_CHECKING:
    from menhir.infrastructure import MemoryGraphAdapter
    from menhir.services.merge_coordinator import MergeCoordinator
    from menhir.services.split_coordinator import SplitCoordinator

logger = logging.getLogger(__name__)

#: Graph snapshot for ``get_operator_warnings``: (monotonic deadline, failed count,
#: latest_failed_at, confirmed conflict groups, stale pending groups, conflict attention time). Module-level, because ``RuntimeProvider`` is built per request and an
#: instance attribute never reached a second call, so every write re-ran the full-graph
#: aggregate (#488 F1). Same 60s TTL as ``formatters._stuck_count_cache``.
_FAILED_OVERVIEW_TTL_S = 60.0
_failed_overview_cache: tuple[float, int, str | None, int, int, str | None] | None = None
_EMPTY_OVERVIEW_SNAPSHOT: tuple[int, str | None, int, int, str | None] = (0, None, 0, 0, None)
_failed_overview_lock = threading.Lock()


class SchedulerStartBlockedInBenchmarkMode(RuntimeError):
    """Force-takeover tried to start the maintenance scheduler under benchmark isolation."""


def source_search_status(
    *, eligible: bool, size: object, stamped_model: object, processing_state: object,
    model: str | None, expected_size: int | None,
) -> tuple[str, str | None]:
    """Source-search readiness of one receipt, and why it is not ready (#409).

    ``missing``: no vector yet; the ingest step embeds an in-flight episode and the repair job a
    finished one. ``size_mismatch`` / ``model_mismatch``: a vector exists that recall cannot use;
    only a re-embed (``scripts/backfill_episode_embeddings.py``) changes that.
    """
    if not eligible:
        return "UNAVAILABLE", None
    if not size:
        state = str(processing_state or "").upper()
        return "PENDING", ("missing" if state in {"READY", "FAILED"} else "missing_in_flight")
    if expected_size and size != expected_size:
        return "PENDING", "size_mismatch"
    if model and stamped_model not in (model, *LEGACY_EMBEDDING_MODELS):
        return "PENDING", "model_mismatch"
    if not expected_size:
        return "UNKNOWN", None
    return "READY", None


class RuntimeProviderAdminOpsMixin:
    """Conflict, scheduler, telemetry, and mutation operations for the in-process backend adapter."""

    async def list_conflict_groups(
        self, *, status: str | None = None, limit: int = 25,
        namespace: str | None = None, group_id: str | None = None,
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"status": status, "limit": limit, "namespace": namespace}
        if group_id is not None:
            kwargs["group_id"] = group_id
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.list_conflict_groups,
                **kwargs,
            )
        )

    async def resolve_conflict_group(
        self,
        group_id: str,
        *,
        action: str,
        resolution_status: str,
        keep_uuid: str | None = None,
        remove_uuid: str | None = None,
        allow_promoted_removal: bool = False,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.resolve_conflict_group,
                group_id,
                action,
                keep_uuid=keep_uuid,
                remove_uuid=remove_uuid,
                resolution_status=resolution_status,
                allow_promoted_removal=allow_promoted_removal,
                namespace=namespace,
            )
        )

    async def estimate_bridges_for_nodes(
        self, node_uuids: list[str], *, namespace: str | None = None
    ) -> dict[str, Any]:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.estimate_bridges_for_nodes,
                list(node_uuids),
                namespace=namespace,
            )
        )

    async def requeue_conflicts_for_llm_review(
        self, *, from_status: str = "pending", limit: int = 50,
        namespace: str | None = None,
    ) -> int:
        return int(
            await self._off_loop(
                self.built.graph_adapter.requeue_conflicts_for_llm_review,
                from_status=from_status,
                limit=limit,
                namespace=namespace,
            )
        )

    async def scan_for_conflicts(
        self, *, limit: int = 150, cursor: str | None = None,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return _to_jsonable(
            await self.built.lifecycle_service.scan_for_conflicts(
                limit=limit, cursor=cursor, namespace=namespace
            )
        )

    async def confirm_pending_conflicts(
        self, *, limit: int = 10, verbose: bool = False,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return _to_jsonable(
            await self.built.lifecycle_service.confirm_pending_conflicts(
                limit=limit, verbose=verbose, namespace=namespace
            )
        )

    async def _episode_in_scope(self, episode_uuid: str, namespace: str | None) -> bool:
        """Whether *episode_uuid* exists inside the caller's namespace scope.

        Enforced here, inside the backend op, so REST, MCP, CLI and scheduler callers all get it.
        A pinned caller's pin wins over the passed ``namespace``. ``namespace=None`` with no pin
        is the explicit unscoped operator/scheduler call (every silo). A uuid outside the scope
        answers exactly like a missing uuid: the caller must not learn it exists elsewhere. A node
        with no provable namespace is outside every scope (fail closed).
        """
        scope: str | None = pinned_namespace(getattr(self.built, "settings", None)) or namespace
        spellings = namespace_spellings(scope)
        if spellings is None:
            return True
        owners = await self._off_loop(
            self.built.graph_adapter.fetch_node_namespaces, [episode_uuid]
        )
        return owners.get(episode_uuid) in spellings

    async def fetch_episode_processing(
        self, episode_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        if not await self._episode_in_scope(episode_uuid, namespace):
            return None
        row = await self._off_loop(
            self.built.graph_adapter.fetch_episode_processing, episode_uuid
        )
        if row is None:
            return None
        row = dict(row)
        row.pop(EPISODE_RECALL_NAMESPACE_FIELD, None)
        row.pop(EPISODE_RECALL_VISIBLE_FIELD, None)
        # Internal fields for candidate approval (spec E3c-2); not part of this admin shape.
        for internal in ("retry_parked_reason", "retry_parked_for", "failed_at", "erased_or_marked"):
            row.pop(internal, None)
        if "source_search_eligible" not in row:
            return _to_jsonable(row)
        from menhir.infrastructure.embedding_dimensions import (
            expected_graphiti_embedding_dimension,
        )

        status, reason = source_search_status(
            eligible=bool(row.pop("source_search_eligible")),
            size=row.pop("source_embedding_size"),
            stamped_model=row.pop("source_embedding_model"),
            processing_state=row.get("processing_state"),
            model=comparable_model(embedder_model_name(self.built.graphiti_client)),
            # Recall compares against the live query vector; this is the size that vector has.
            # None (an embedder whose size is not known) reports UNKNOWN, never a false PENDING.
            expected_size=expected_graphiti_embedding_dimension(self.built.settings),
        )
        row["source_search_status"] = status
        if reason:
            row["source_search_reason"] = reason
        return _to_jsonable(row)

    async def list_episode_processing(
        self, *, states: list[str] | None = None, limit: int = 25,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.list_episode_processing,
                processing_states=states,
                limit=limit,
                namespace=namespace,
            )
        )

    async def get_queue_depth(self) -> int:
        return int(await self._off_loop(self.built.ingest_service.get_queue_depth))

    async def get_failed_enrichment_count(self) -> int:
        return int(
            await self._off_loop(self.built.ingest_service.get_failed_enrichment_count)
        )

    async def force_reset_failed_episode(
        self, episode_uuid: str, *, namespace: str | None = None
    ) -> bool:
        if not await self._episode_in_scope(episode_uuid, namespace):
            return False
        return bool(
            await self._off_loop(
                self.built.graph_adapter.force_reset_failed_episode, episode_uuid
            )
        )

    async def force_release_episode_lease(
        self, episode_uuid: str, *, max_attempts: int | None = None,
        namespace: str | None = None,
    ) -> bool:
        if not await self._episode_in_scope(episode_uuid, namespace):
            return False
        attempts = (
            max_attempts
            if max_attempts is not None
            else await self._off_loop(
                self.built.ingest_service.get_max_enrichment_attempts
            )
        )
        return bool(
            await self._off_loop(
                self.built.graph_adapter.force_release_episode_lease,
                episode_uuid,
                max_attempts=attempts,
            )
        )

    async def fetch_stale_enriching_episodes(
        self, limit: int = 25
    ) -> list[dict[str, Any]]:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.fetch_stale_enriching_episodes, limit=limit
            )
        )

    async def recover_stale_enrichment_leases(self, limit: int = 10) -> dict[str, int]:
        (
            stale_reset,
            requeued,
        ) = await self.built.ingest_service.recover_stale_enrichment_leases(limit=limit)
        return {"stale_reset": int(stale_reset), "requeued_pending": int(requeued)}

    async def get_max_enrichment_attempts(self) -> int:
        return int(self.built.ingest_service.get_max_enrichment_attempts())

    async def recover_orphans(self, *, max_age_hours: float = 24.0, dry_run: bool = False) -> dict[str, Any]:
        if dry_run:
            return await self.built.lifecycle_service.preview_orphan_recovery(max_age_hours=max_age_hours)
        return _to_jsonable(
            await self.built.lifecycle_service.recover_orphans(
                max_age_hours=max_age_hours
            )
        )

    async def fetch_session_entities(
        self, *, session_id: str | None = None, max_age_hours: float = 24.0
    ) -> list[dict[str, Any]]:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.fetch_session_entities,
                session_id=session_id or self._effective_session_id(),
                max_age_hours=max_age_hours,
                leave_out_erasing=True,
            )
        )

    async def scheduler_force_takeover(self, reason: str) -> bool:
        scheduler = getattr(self.built, "scheduler", None)
        if scheduler is None:
            # Only the START is gated. Benchmark isolation forbids creating a maintenance
            # scheduler mid-measurement (same guarantee startup enforces in core/runtime.py);
            # takeover of a scheduler that already exists is not what it forbids -- and under
            # benchmark mode startup never created one, so this branch is the only reachable
            # path here. Refusing is visible: raise rather than return a bare False that would
            # be indistinguishable from "takeover attempted and lost".
            settings = getattr(self.built, "settings", None)
            if getattr(settings, "benchmark_mode", False):
                raise SchedulerStartBlockedInBenchmarkMode(
                    "cannot start the maintenance scheduler while benchmark_mode is set "
                    "(MENHIR_BENCHMARK_MODE=1); starting it would void the benchmark isolation "
                    "guarantee. Takeover of an already-running scheduler is not affected."
                )
            from menhir.core.runtime import _start_scheduler

            scheduler = await _start_scheduler(self.built)
        return bool(await scheduler.force_takeover(reason=reason))

    async def scheduler_status_snapshot(self) -> dict[str, Any] | None:
        scheduler = getattr(self.built, "scheduler", None)
        if scheduler is None:
            return None
        return _to_jsonable(await self._off_loop(scheduler.status_snapshot))

    async def scheduler_pause(self) -> bool:
        scheduler = getattr(self.built, "scheduler", None)
        if scheduler is None:
            return False
        return bool(await scheduler.stop())

    async def scheduler_resume(self) -> bool:
        scheduler = getattr(self.built, "scheduler", None)
        if scheduler is None:
            return False
        return bool(await scheduler.start())

    async def fetch_operation_stats(
        self, since_hours: int = 24
    ) -> list[dict[str, Any]]:
        return _to_jsonable(
            await self._off_loop(
                self.telemetry.fetch_operation_stats, since_hours=since_hours
            )
        )

    async def fetch_failure_summary(self, since_hours: int = 24) -> dict[str, Any]:
        return _to_jsonable(
            await self._off_loop(
                self.telemetry.fetch_failure_summary, since_hours=since_hours
            )
        )

    async def fetch_enrichment_rate(self, since_hours: int = 24) -> dict[str, Any]:
        return _to_jsonable(
            await self._off_loop(
                self.telemetry.fetch_enrichment_rate, since_hours=since_hours
            )
        )

    async def fetch_lifecycle_summary(self, since_hours: int = 24) -> dict[str, Any]:
        return _to_jsonable(
            await self._off_loop(
                self.telemetry.fetch_lifecycle_summary, since_hours=since_hours
            )
        )

    async def fetch_episode_task_events(
        self, episode_uuid: str, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        return _to_jsonable(
            await self._off_loop(
                self.telemetry.fetch_episode_task_events,
                episode_uuid=episode_uuid,
                limit=limit,
            )
        )

    async def fetch_recent_failures(
        self, *, limit: int = 20, episode_uuid: str | None = None
    ) -> list[dict[str, Any]]:
        return _to_jsonable(
            await self._off_loop(
                self.telemetry.fetch_recent_failures,
                limit=limit,
                episode_uuid=episode_uuid,
            )
        )

    async def fetch_recent_lifecycle_events(
        self, *, limit: int = 20, episode_uuid: str | None = None
    ) -> list[dict[str, Any]]:
        return _to_jsonable(
            await self._off_loop(
                self.telemetry.fetch_recent_lifecycle_events,
                limit=limit,
                episode_uuid=episode_uuid,
            )
        )

    async def record_conflict_resolution(
        self,
        *,
        uuid_a: str,
        uuid_b: str,
        status: str,
        group_id: str,
        action: str,
        reviewed_by: str,
    ) -> None:
        await self._off_loop(
            self.telemetry.record_conflict_resolution,
            uuid_a=uuid_a,
            uuid_b=uuid_b,
            status=status,
            group_id=group_id,
            action=action,
            reviewed_by=reviewed_by,
        )

    async def fetch_memory_overview(self, namespace: str | None = None) -> dict[str, Any]:
        # Threaded, not dropped: CF-239 was this exact method shape forgetting its namespace on
        # the runtime limb while the HTTP limb forwarded it.
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.fetch_memory_overview, namespace
            )
        )

    async def _failed_overview_snapshot(
        self, fresh: bool
    ) -> tuple[int, str | None, int, int, str | None]:
        """FAILED and conflict counts from one overview read, shared across instances for the TTL."""
        global _failed_overview_cache
        from time import monotonic

        with _failed_overview_lock:
            cached = _failed_overview_cache
        if cached is not None and not fresh and monotonic() < cached[0]:
            return cached[1:]  # type: ignore[return-value]
        try:
            overview = (await self.fetch_memory_overview()) or {}
            snapshot = (
                int(overview.get("failed_count") or 0),
                overview.get("latest_failed_at"),
                int(overview.get("unresolved_conflict_groups") or 0),
                int(overview.get("stale_pending_conflict_groups") or 0),
                overview.get("latest_conflict_attention_at"),
            )
        except Exception:  # noqa: BLE001 - provider warnings must still be reported
            logger.debug("could not read FAILED count for operator warnings", exc_info=True)
            # Keep the last known count rather than reporting none while the graph is failing,
            # and hold it for the TTL so a slow graph is not re-aggregated on every write (F7).
            snapshot = cached[1:] if cached is not None else _EMPTY_OVERVIEW_SNAPSHOT  # type: ignore[assignment]
        with _failed_overview_lock:
            _failed_overview_cache = (monotonic() + _FAILED_OVERVIEW_TTL_S, *snapshot)
        return snapshot

    async def get_operator_warnings(self, _fresh: bool = False) -> dict[str, Any]:
        from menhir.core.request_context import get_request_tier
        from menhir.core.tenancy import pinned_namespace
        from menhir.infrastructure.telemetry.operator_warnings_store import (
            redact_operator_warnings_for_caller,
        )

        warnings = await self._operator_warnings_unredacted(_fresh)
        return {
            "warnings": redact_operator_warnings_for_caller(
                warnings, pinned=bool(pinned_namespace()), tier=get_request_tier()
            )
        }

    async def _operator_warnings_unredacted(self, fresh: bool) -> list[dict[str, Any]]:
        from menhir.infrastructure.observability import (
            last_provider_auth_failure,
            last_provider_quota_exhaustion,
        )
        from menhir.infrastructure.telemetry.operator_warnings_store import (
            build_operator_warnings,
        )

        rows = await self._off_loop(self.telemetry.list_operator_warnings)
        # The overview is a full-graph aggregate and add_memory polls this on every write, so
        # it is shared for 60s (the same TTL the legacy count used). Acks read it fresh.
        (
            failed_count,
            latest_failed_at,
            unresolved_conflicts,
            stale_conflicts,
            conflict_attention_at,
        ) = await self._failed_overview_snapshot(fresh)
        return build_operator_warnings(
            rows,
            auth_failure=last_provider_auth_failure(),
            quota_exhaustion=last_provider_quota_exhaustion(),
            failed_count=failed_count,
            latest_failed_at=latest_failed_at,
            unresolved_conflict_groups=unresolved_conflicts,
            stale_pending_conflict_groups=stale_conflicts,
            latest_conflict_attention_at=conflict_attention_at,
        )

    async def acknowledge_operator_warning(
        self, kind: str, subject: str = "", actor: str = ""
    ) -> dict[str, Any]:
        from menhir.clock import utc_now_iso
        from menhir.infrastructure.telemetry.operator_warnings_store import (
            KIND_CONFLICTS,
            KIND_FAILED_EPISODES,
            WARNING_KINDS,
        )

        if kind not in WARNING_KINDS:
            raise ValueError(f"unknown warning kind {kind!r}; expected one of {list(WARNING_KINDS)}")
        actor = actor.strip() or "unknown"
        # Unredacted: the ack needs the incident pin, and the tool gate already required operator.
        current = await self._operator_warnings_unredacted(True)
        candidates = [
            w for w in current if w["kind"] == kind and (not subject or w["subject"] == subject)
        ]
        acknowledged: list[str] = []
        already: list[str] = []
        for w in candidates:
            if w["acked"]:
                already.append(w["subject"])
                continue
            if not w["durable"]:
                await self._off_loop(
                    self.telemetry.record_operator_warning_occurrence, kind, w["subject"]
                )
            watermark = None
            if kind == KIND_FAILED_EPISODES:
                watermark = w.get("latest_failed_at") or utc_now_iso()
            elif kind == KIND_CONFLICTS:
                watermark = w.get("latest_conflict_attention_at") or utc_now_iso()
            ok = await self._off_loop(
                self.telemetry.ack_operator_warning,
                kind,
                w["subject"],
                actor,
                watermark,
                w["first_seen_at"] if w["durable"] else None,
            )
            if ok:
                acknowledged.append(w["subject"])
        return {
            "kind": kind,
            "active": len(candidates),
            "acknowledged": acknowledged,
            "already_acknowledged": already,
        }

    async def circuit_breaker_snapshots(self) -> dict[str, dict[str, Any]]:
        return _to_jsonable(
            await self._off_loop(self.built.graphiti_client.circuit_breaker_snapshots)
        )

    async def embedding_cache_stats(self) -> dict[str, int]:
        return _to_jsonable(
            await self._off_loop(self.built.graphiti_client.embedding_cache_stats)
        )

    async def get_provider_config(self) -> dict[str, Any]:
        settings = self.built.settings
        chat_provider = ProviderConfig.for_chat(settings)
        graphiti_llm_provider = ProviderConfig.for_graphiti_llm(settings)
        graphiti_embed_provider = ProviderConfig.for_graphiti_embedder(settings)
        graphiti_reranker_provider = ProviderConfig.for_graphiti_reranker(settings)
        # Every URL in this dict is disclosed to callers through SystemMetadataResource, so
        # userinfo is stripped HERE rather than at each consumer -- one choke point, and a new
        # consumer cannot reintroduce the leak by forgetting to redact.
        return {
            "neo4j_uri": redact_uri_credentials(getattr(settings, "neo4j_uri", "")),
            "chat_provider": chat_provider.kind.value,
            "graphiti_provider": graphiti_llm_provider.kind.value,
            "graphiti_embed_provider": graphiti_embed_provider.kind.value,
            "graphiti_reranker_provider": graphiti_reranker_provider.kind.value,
            "neo4j_database": getattr(settings, "neo4j_database", ""),
            "local_llm_base_url": redact_uri_credentials(
                getattr(settings, "local_llm_base_url", "")
            ),
            "local_llm_embed_base_url": redact_uri_credentials(
                getattr(settings, "local_llm_embed_base_url", "")
            ),
            "chat_model": chat_provider.chat_model,
            "graphiti_llm_chat_model": graphiti_llm_provider.chat_model,
            "embed_model": chat_provider.embed_model,
            "graphiti_embed_model": graphiti_embed_provider.embed_model,
            "backend_url": redact_uri_credentials(getattr(settings, "backend_url", "")),
        }

    async def create_todo(
        self,
        *,
        content: str,
        code_ref: str | None = None,
        priority: str = "normal",
        source: str = "claude-code",
        episode_uuid: str | None = None,
        structure_project: str | None = None,
        due_date: str | None = None,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.create_todo,
                content=content,
                code_ref=code_ref,
                priority=priority,
                source=source,
                episode_uuid=episode_uuid,
                structure_project=structure_project,
                due_date=due_date,
                namespace=namespace,
            )
        )

    async def list_todos(
        self, *, status: str = "open", limit: int = 50, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.list_todos,
                status=status,
                limit=limit,
                namespace=namespace,
            )
        )

    async def get_todo(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.get_todo, uuid, namespace=namespace
            )
        )

    async def get_artifact(
        self, artifact_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.get_artifact, artifact_uuid, namespace=namespace
            )
        )

    async def list_artifacts(
        self,
        *,
        artifact_type: str | None = None,
        status: str | None = None,
        namespace: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.list_artifacts,
                artifact_type=artifact_type,
                status=status,
                namespace=namespace,
                limit=limit,
            )
        )

    async def list_artifact_questions(
        self,
        *,
        artifact_uuid: str | None = None,
        status: str | None = None,
        namespace: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.list_artifact_questions,
                artifact_uuid=artifact_uuid,
                status=status,
                namespace=namespace,
                limit=limit,
            )
        )

    async def get_artifact_relationships(
        self, artifact_uuid: str, *, namespace: str | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        kwargs = {"namespace": namespace} if namespace is not None else {}
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.get_artifact_relationships, artifact_uuid, **kwargs
            )
        )

    async def _require_own_artifact(self, artifact_uuid: str, *, exact: bool = True) -> None:
        """Refuse a pinned caller that named an artifact it may not change (#941).

        The MCP tools check first, and `/api/internal/backend` refuses a pinned caller these
        namespace-less operations outright. This is the check that does not depend on either:
        it holds if that route rule is ever relaxed, and its lookup is a direct call that no
        route can re-pin to the caller's widened read, which a remote-mode tool lookup can be.
        The same layering as `_require_own_todo`, and the same cost: in-process, a pinned call
        looks each artifact up in the tool and again here. That is accepted as defense in depth;
        an unpinned call does neither lookup.

        ``exact`` is the write rule: the artifact must be in the pinned namespace itself, not the
        shared default silo that `get_artifact` widens a scoped read to. ``exact=False`` is the
        read rule, for an artifact the write only reaches (a link's target).
        """
        await require_own_object(
            uuid=artifact_uuid,
            lookup=lambda uuid, **kw: self.get_artifact(uuid, **kw),
            label="artifact",
            exact=exact,
        )

    async def link_artifacts(
        self, source_uuid: str, target_uuid: str, relation: str
    ) -> dict[str, Any]:
        # The declaration is written on the source, so it is the caller's exactly; the target is
        # only reached, and may be shared (`namespaces_are_compatible`, CF-48).
        await self._require_own_artifact(source_uuid)
        await self._require_own_artifact(target_uuid, exact=False)
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.link_artifacts, source_uuid, target_uuid, relation
            )
        )

    async def supersede_artifact(self, new_uuid: str, old_uuid: str) -> dict[str, Any]:
        # Both are written: the old one's status moves, the new one's revision bumps.
        await self._require_own_artifact(new_uuid)
        await self._require_own_artifact(old_uuid)
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.supersede_artifact, new_uuid, old_uuid
            )
        )

    async def transition_artifact_status(
        self, artifact_uuid: str, to_status: str, *, namespace: str | None = None
    ) -> dict[str, Any]:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.transition_artifact_status,
                artifact_uuid,
                to_status,
                namespace=namespace,
            )
        )

    async def fetch_artifact_corpus_audit(
        self,
        *,
        repo_path: str,
        repository: str,
        from_commit: str | None = None,
        conflict_limit: int = 25,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        # Both the in-process adapter transport and the HTTP route (which dispatches onto this
        # same method by operation name) funnel through here, so this is the only place the
        # namespace pin can be honoured.
        from menhir.core.ingest_guard import ensure_ingest_path_allowed
        from menhir.core.request_context import get_request_tier

        # The audit walks a caller-named directory on the server, so it gets the same path
        # containment as every other server-side read (SEC-02).
        ensure_ingest_path_allowed(repo_path, tier=get_request_tier())
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.fetch_artifact_corpus_audit,
                repo_path=repo_path,
                repository=repository,
                from_commit=from_commit,
                conflict_limit=conflict_limit,
                namespace=namespace,
            )
        )

    async def relocate_artifact_source(
        self,
        *,
        artifact_uuid: str,
        old_path: str,
        new_path: str,
        repository: str | None = None,
        medium: str = "markdown",
        expected_old_integrity: str = "",
        observed_integrity: str = "",
    ) -> dict[str, Any]:
        await self._require_own_artifact(artifact_uuid)
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.relocate_artifact_source,
                artifact_uuid=artifact_uuid,
                old_path=old_path,
                new_path=new_path,
                repository=repository,
                medium=medium,
                expected_old_integrity=expected_old_integrity,
                observed_integrity=observed_integrity,
            )
        )

    async def close_todo(self, uuid: str) -> bool:
        await self._require_own_todo(uuid)
        return bool(await self._off_loop(self.built.graph_adapter.close_todo, uuid))

    async def _require_own_todo(self, todo_uuid: str, *, exact: bool = True) -> None:
        """Refuse a pinned caller that named another silo's todo.

        Here rather than only in the MCP tools for the reason `_require_own_memory`
        states: these ops are reachable from the generic dispatch at
        `/api/internal/backend/{operation}` as well, and that path injects a namespace
        only into methods whose signature declares one. None of these do, so a
        tool-only guard leaves the dispatch surface unguarded -- the exact
        per-caller-fix pattern that cluster has already produced four times.

        The in-query namespace rule is not a substitute: it is RELATIVE (it stops
        linking ACROSS silos) and is equally satisfied by two todos that both belong
        to someone else.

        ``exact`` is the write rule (#941), for a todo the call changes: a shared default-silo
        todo is refused too, because `get_todo` widens a scoped read to the shared silo and
        closing a shared todo closes it for every client. ``exact=False`` is the read rule,
        for a todo the call only points at (a supersession's replacement, a memory link's todo).
        """
        await require_own_object(
            uuid=todo_uuid,
            lookup=lambda uuid, **kw: self.get_todo(uuid, **kw),
            label="todo",
            exact=exact,
        )

    async def supersede_todo(self, old_uuid: str, new_uuid: str) -> dict[str, Any]:
        await self._require_own_todo(old_uuid)
        # Only pointed at; the domain lets the replacement be shared.
        await self._require_own_todo(new_uuid, exact=False)
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.supersede_todo, old_uuid, new_uuid
            )
        )

    async def resolve_todo(self, todo_uuid: str, memory_uuid: str) -> dict[str, Any]:
        await self._require_own_todo(todo_uuid)
        await self._require_own_memory(memory_uuid)
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.resolve_todo, todo_uuid, memory_uuid
            )
        )

    async def reopen_todo(self, todo_uuid: str, memory_uuid: str) -> dict[str, Any]:
        await self._require_own_todo(todo_uuid)
        await self._require_own_memory(memory_uuid)
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.reopen_todo, todo_uuid, memory_uuid
            )
        )

    async def link_memory_to_todo(
        self, memory_uuid: str, todo_uuid: str, relation: str
    ) -> dict[str, Any]:
        # The edge runs from the memory and sets nothing on the todo, which may be shared.
        await self._require_own_todo(todo_uuid, exact=False)
        await self._require_own_memory(memory_uuid)
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.link_memory_to_todo,
                memory_uuid,
                todo_uuid,
                relation,
            )
        )

    async def delete_todo(self, uuid: str) -> bool:
        await self._require_own_todo(uuid)
        return bool(await self._off_loop(self.built.graph_adapter.delete_todo, uuid))

    async def close_stale_todos(
        self, *, older_than_days: int = 60, dry_run: bool = True, namespace: str | None = None
    ) -> dict[str, Any]:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.close_stale_todos,
                older_than_days=older_than_days,
                dry_run=dry_run,
                namespace=namespace,
            )
        )

    async def create_temporal(
        self,
        *,
        content: str,
        target_date: str,
        source: str = "claude-code",
        name: str | None = None,
        flagged: bool = False,
        bootstrap_scope: str | None = None,
        namespace: str | None = None,
        turn_evidence_uuid: str | None = None,
    ) -> dict[str, Any]:
        from menhir.services.ingest_limits import validate_memory_payload

        validate_memory_payload(content)
        kwargs: dict[str, Any] = {
            "content": content,
            "target_date": target_date,
            "source": source,
            "name": name,
            "flagged": flagged,
            "namespace": namespace,
            "turn_evidence_uuid": turn_evidence_uuid,
        }
        if bootstrap_scope is not None:
            kwargs["bootstrap_scope"] = bootstrap_scope
        return _to_jsonable(
            await self._off_loop(self.built.graph_adapter.create_temporal, **kwargs)
        )

    async def list_temporal_in_window(
        self,
        *,
        window_days: int = 30,
        namespace: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"window_days": window_days, "namespace": namespace}
        if limit is not None:
            kwargs["limit"] = limit
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.list_temporal_in_window,
                **kwargs,
            )
        )

    async def complete_temporal(self, uuid: str) -> bool:
        return bool(
            await self._off_loop(self.built.graph_adapter.complete_temporal, uuid)
        )

    async def create_candidate(
        self,
        *,
        content: str,
        source: str,
        cluster_id: str,
        label: str,
        kind: str = "memory",
        candidate_type: str = "other",
        type: str = "SEMANTIC",
        evidence_strength: str = "REPEATED",
        distinct_sessions: int = 0,
        first_seen: str | None = None,
        last_seen: str | None = None,
        notes: list[str] | None = None,
        source_confidence: float = 0.5,
        namespace: str | None = None,
        structured: object = None,
        applies_to: str | None = None,
        project: str | None = None,
        situation: str | None = None,
        explicit: bool = False,
        user_statement: str | None = None,
        source_projects: list[dict[str, Any]] | None = None,
        update_only: bool = False,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        from menhir.domain.structured_candidate import coerce_structured_candidate

        parsed = coerce_structured_candidate(structured)
        if not isinstance(update_only, bool):
            raise ValueError("update_only must be a boolean")
        fields: dict[str, Any] = {}
        if update_only:
            fields["update_only"] = True
        if expected_revision is not None:
            if not update_only or not isinstance(expected_revision, str) or not expected_revision.strip():
                raise ValueError("expected_revision requires a pending refresh and a nonempty token")
            fields["expected_revision"] = expected_revision
        scoped = applies_to is not None or project is not None or situation is not None or explicit or bool(user_statement)
        if scoped or source_projects is not None:
            from menhir.domain.preference_input import preference_input
            from menhir.infrastructure.preference_scopes import resolve_preference

            if scoped and parsed is not None:
                raise ValueError("Stage typed assertions separately from scoped preferences.")
            preference = preference_input(
                applies_to if scoped else "unknown", project, situation, explicit, user_statement,
                source_projects=source_projects, candidate=True,
            )
            resolved = await self._off_loop(resolve_preference, self.built.graph_adapter, preference)
            if scoped:
                type = "PREFERENCE"
                fields["preference"] = resolved
            elif source_projects is not None:
                fields["source_projects"] = resolved.source_projects
        result = _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.create_candidate,
                content=content,
                source=source,
                cluster_id=cluster_id,
                label=label,
                kind=kind,
                candidate_type=candidate_type,
                type=type,
                evidence_strength=evidence_strength,
                distinct_sessions=distinct_sessions,
                first_seen=first_seen,
                last_seen=last_seen,
                notes=notes,
                source_confidence=source_confidence,
                namespace=namespace,
                structured=parsed,
                **fields,
            )
        )
        if scoped and not result.get("skipped"):
            from menhir.domain.preference_input import preference_receipt

            result["preference_receipt"] = (
                "Earlier scope retained. Review the existing candidate before replacing it."
                if result.get("preference_conflict") else "Evidence updated. Explicit scope retained."
                if result.get("explicit_retained") else preference_receipt(resolved)
            )
        return result

    async def list_candidates(
        self, *, source: str | None = None, limit: int = 100, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        # Forwarded only when set, so an unscoped call is the same adapter call it always was.
        scope = {"namespace": namespace} if namespace else {}
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.list_candidates,
                source=source,
                limit=limit,
                **scope,
            )
        )

    async def host_repository(
        self, remote_url: str, *, hosted_by: str = ""
    ) -> dict[str, Any]:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.backend.hosted_repositories().host,
                remote_url,
                hosted_by=hosted_by,
            )
        )

    async def apply_project_observation(
        self,
        observation: dict[str, Any],
        *,
        host_label: str,
        root_path: str,
        name: str,
        scan_started_at: int,
        principal: str,
        upload_id: str,
    ) -> dict[str, Any]:
        from menhir.core.request_context import request_write_auth
        from menhir.services.observation_apply import apply_observation

        # Captured HERE, on the request's context, and passed explicitly: `apply_observation`
        # runs on a worker thread, and attribution must not depend on a ContextVar crossing it.
        write_auth = request_write_auth()
        result = await self._off_loop(
            apply_observation,
            self.built.graph_adapter,
            observation,
            host_label=host_label,
            root_path=root_path,
            name=name,
            scan_started_at=scan_started_at,
            principal=principal,
            upload_id=upload_id,
            write_auth=write_auth,
        )
        if inspect.isawaitable(result):
            result = await result
        return _to_jsonable(result)

    async def unhost_repository(self, remote_url: str) -> dict[str, Any]:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.backend.hosted_repositories().unhost,
                remote_url,
            )
        )

    async def list_hosted_repositories(
        self, *, include_unhosted: bool = False
    ) -> list[dict[str, Any]]:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.backend.hosted_repositories().list,
                include_unhosted=include_unhosted,
            )
        )

    async def fetch_candidate(
        self, uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        scope = {"namespace": namespace} if namespace else {}
        return _to_jsonable(
            await self._off_loop(self.built.graph_adapter.fetch_candidate, uuid, **scope)
        )

    async def promote_candidate(self, uuid: str, *, namespace: str | None = None) -> bool:
        scope = {"namespace": namespace} if namespace else {}
        return bool(
            await self._off_loop(self.built.graph_adapter.promote_candidate, uuid, **scope)
        )

    async def reject_candidate(
        self, uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any]:
        # Routed through the service so a mention-form candidate's evidence episodes are erased
        # before the candidate is deleted (S5); returns the service's status dict.
        scope = {"namespace": namespace} if namespace else {}
        return _to_jsonable(await self.built.candidate_service.reject(uuid, **scope))

    async def approve_candidate(
        self, uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any]:
        # Service-level approval: name embedding + promote + synchronous contradiction check.
        # The evidence tier is computed here, at the trusted boundary, never from a payload.
        from menhir.core.request_context import get_request_tier

        tier = "user" if get_request_tier() == "operator" else "agent"
        scope = {"namespace": namespace} if namespace else {}
        return _to_jsonable(
            await self.built.candidate_service.approve(uuid, evidence_tier=tier, **scope)
        )

    async def decide_merge_proposal(
        self,
        keep_uuid: str,
        merge_uuid: str,
        *,
        decision: str,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        # Delegate to the proposal service, which owns the visibility/kind gate and the decision table.
        # The coordinator is the correlation service's own merge_coordinator property -- the one
        # every confirmed merge already goes through -- never a second MergeCoordinator built here.
        # Resolve the namespace exactly as list_merge_proposals does; the client pin is forced
        # upstream (_apply_pinned_namespace over MCP, _pin_backend_invoke_namespace over REST).
        from menhir.domain.namespace import optional_recall_namespace
        from menhir.services.merge_proposal_service import decide_merge_proposal

        adapter = getattr(self.built, "graph_adapter", None)
        if adapter is None:
            raise RuntimeError("merge proposal decision unavailable: no graph adapter")
        namespace = optional_recall_namespace(namespace)
        coordinator = self._merge_coordinator_for(adapter)
        # The decision store write, journal reads and the merge saga are blocking; run them off
        # the event loop as the neighbours do.
        return _to_jsonable(
            await self._off_loop(
                decide_merge_proposal,
                adapter,
                coordinator,
                keep_uuid=keep_uuid,
                merge_uuid=merge_uuid,
                decision=decision,
                namespace=namespace,
            )
        )

    def _merge_coordinator_for(self, adapter: MemoryGraphAdapter) -> MergeCoordinator:
        """The correlation service's own ``merge_coordinator`` property for this graph adapter.

        The coordinator is never built here directly: it is read off a ``CorrelationService`` (the
        one the pipeline already uses for pair classification), so its ``merge_coordinator``
        property is the single owner of the decision store, snapshot ceiling and journal vetoes.
        The service is built the same way ``LifecycleService._build_correlation_service`` builds it
        and cached on this provider, so two decisions in one runtime share one coordinator. The
        Graphiti client and LLM come from the built artifacts when present; a test or a read-only
        runtime that lacks them still resolves a coordinator over the adapter.
        """
        from menhir.services.correlation_service import CorrelationService

        service = getattr(self, "_merge_correlation_service", None)
        if service is None:
            built = self.built
            service = getattr(built, "correlation_service", None)
            if service is None:
                service = CorrelationService(
                    adapter,
                    getattr(built, "graphiti_client", None),
                    llm=getattr(built, "llm", None),
                )
            self._merge_correlation_service = service
        return service.merge_coordinator

    def _split_coordinator_for(self, adapter: MemoryGraphAdapter) -> SplitCoordinator:
        """One cached split coordinator over ``adapter`` and a fresh SQLite journal.

        Its scalar service uses the scheduler's history setting so a split or undo reports
        scalar repair through the same mode the scheduled pass would.
        """
        coordinator = getattr(self, "_split_coordinator", None)
        if coordinator is None:
            from menhir.infrastructure.graph_operations import GraphOperationsJournal
            from menhir.services.split_coordinator import SplitCoordinator

            settings = getattr(self.built, "settings", None)
            coordinator = SplitCoordinator(
                graph_adapter=adapter,
                journal=GraphOperationsJournal(),
                scalar_state=adapter.scalar_state_service(
                    scalar_history_enabled=getattr(
                        settings, "personal_memory_scalar_history_enabled", False
                    )
                ),
            )
            self._split_coordinator = coordinator
        return coordinator

    async def decide_split_suggestion(
        self,
        entity_uuid: str,
        conflict_key: str,
        *,
        decision: str,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        # Delegate to the split suggestion service, which owns the visibility gate and the
        # decision store. There is no coordinator here: a split suggestion is answered by a
        # recorded decision, never by a merge. Resolve the namespace exactly as
        # list_split_suggestions does; the client pin is forced upstream
        # (_apply_pinned_namespace over MCP, _pin_backend_invoke_namespace over REST).
        from menhir.domain.namespace import optional_recall_namespace
        from menhir.services.split_suggestion_service import decide_split_suggestion

        adapter = getattr(self.built, "graph_adapter", None)
        if adapter is None:
            raise RuntimeError("split suggestion decision unavailable: no graph adapter")
        namespace = optional_recall_namespace(namespace)
        # The decision store write is blocking; run it off the event loop as the neighbours do.
        return _to_jsonable(
            await self._off_loop(
                decide_split_suggestion,
                adapter,
                entity_uuid=entity_uuid,
                conflict_key=conflict_key,
                decision=decision,
                namespace=namespace,
            )
        )

    async def request_entity_split(
        self,
        entity_uuid: str,
        *,
        episode_uuids: list[str],
        new_name: str,
        namespace: str | None = None,
        execute: bool = False,
    ) -> dict[str, Any]:
        # REST bodies are untyped: only a real bool may reach the service, and "false"/1
        # must not execute a write.
        if not isinstance(execute, bool):
            return {"status": "refused", "reason": "invalid_argument", "details": {}}
        from menhir.domain.namespace import optional_recall_namespace
        from menhir.services.entity_split_service import request_split

        adapter = getattr(self.built, "graph_adapter", None)
        if adapter is None:
            raise RuntimeError("entity split unavailable: no graph adapter")
        namespace = optional_recall_namespace(namespace)
        coordinator = self._split_coordinator_for(adapter)
        return _to_jsonable(
            await request_split(
                coordinator,
                getattr(self.built, "graphiti_client", None),
                entity_uuid=entity_uuid,
                episode_uuids=episode_uuids,
                new_name=new_name,
                namespace=namespace,
                execute=execute,
                off_loop=self._off_loop,
            )
        )

    async def request_entity_split_undo(
        self,
        split_op_id: str,
        *,
        entity_uuid: str | None = None,
        namespace: str | None = None,
        execute: bool = False,
    ) -> dict[str, Any]:
        # See request_entity_split: a non-bool execute must not undo anything.
        if not isinstance(execute, bool):
            return {"status": "refused", "reason": "invalid_argument", "details": {}}
        from menhir.domain.namespace import optional_recall_namespace
        from menhir.services.entity_split_service import request_undo

        adapter = getattr(self.built, "graph_adapter", None)
        if adapter is None:
            raise RuntimeError("entity split undo unavailable: no graph adapter")
        namespace = optional_recall_namespace(namespace)
        coordinator = self._split_coordinator_for(adapter)
        return _to_jsonable(
            await self._off_loop(
                request_undo,
                coordinator,
                coordinator.journal,
                split_op_id=split_op_id,
                entity_uuid=entity_uuid,
                namespace=namespace,
                execute=execute,
            )
        )
