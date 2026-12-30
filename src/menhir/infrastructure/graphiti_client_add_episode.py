"""Add-episode publication path and its kwargs builders.

Part of menhir.infrastructure.graphiti_client; re-exported by that facade.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from menhir.infrastructure.graph_backend import GraphBackend
import asyncio
import contextlib
import contextvars
import inspect
from dataclasses import replace
from functools import partial
from datetime import datetime
from time import perf_counter
from uuid import uuid4
from menhir.domain.entity_kinds import (
    ENTITY_KINDS,
    kind_for_labels,
)
from menhir.infrastructure.circuit_breaker import (
    CircuitOpenError,
    tag_breaker_origin,
)
from menhir.infrastructure.graphiti_candidate_capture import (
    CandidateCapture,
    active_candidate_capture,
)
from menhir.infrastructure.mention_surfaces import (
    MentionSurfaceTrace,
    SurfaceRecorder,
    surfaces_after_write_extra,
)
from menhir.infrastructure.identity_match_state import (
    IdentityMatchState,
    identity_match_state,
    match_lookup_for,
)
from menhir.infrastructure.fact_ended_by import ended_by_after_write_extra
from menhir.infrastructure.falkor_publish import publish_capture_of
from menhir.infrastructure.graphiti_edge_invalidation import (
    InvalidationGuardState,
    invalidation_guard_state,
    record_kept_conflicts,
    record_kept_conflicts_in_tx,
)
from menhir.infrastructure.publish_fence import (
    AfterWriteExtra,
    MenhirPublishFence,
)
from menhir.infrastructure.graphiti_resolution_policy import (
    flush_resolution_telemetry,
    menhir_resolution_hooks_installed,
)
from menhir.infrastructure.telemetry import record_lifecycle_event
from menhir.infrastructure.graphiti_client_core import (
    logger,
    _SELF_ENTITY_ROLES,
    _self_bind_reserved_uuids,
    _quiet_equivalent_index_errors,
)
from menhir.infrastructure.graphiti_client_core import _ENTITY_TYPES_UNSUPPORTED_WARNED

_MENTION_SURFACES_UNSUPPORTED_WARNED = False
_IDENTITY_MATCH_NO_BACKEND_WARNED = False
_IDENTITY_MATCH_PREREQUISITES_WARNED = False


#: Falkor's in-command form of ``_entity_kind_extra``: ``kind_for_labels`` (the first
#: ``ENTITY_KINDS`` name among the node's labels, compared in its stored case, lower-cased) and
#: both self tiers as ``person``. A node with no kind is skipped, never cleared.
ENTITY_KIND_MIRROR_CYPHER_NATIVE = (
    "MATCH (:Episodic {uuid: $episode_uuid})-[:MENTIONS]->(n:Entity) "
    "WITH n, CASE WHEN n.is_self = true OR n.entity_role IN $self_roles THEN 'person' "
    "ELSE toLower(head([label IN $kind_labels WHERE label IN labels(n)])) END AS kind "
    "WHERE kind IS NOT NULL AND coalesce(n.uuid, '') <> '' "
    "SET n.entity_kind = kind"
)


class AddEpisodeMixin:
    """Add-episode publication path and its kwargs builders."""

    async def _await_add_episode_request(self, *, awaitable: Any) -> Any:
        """Await the Graphiti request, cancelling the inner task if the outer timeout fires."""
        async def request_with_telemetry() -> Any:
            try:
                return await awaitable
            finally:
                # The extraction/resolution hooks create the ContextVar collector in
                # this task. A flush in the parent task cannot see that collector.
                flush_resolution_telemetry()

        pending = asyncio.create_task(request_with_telemetry())
        try:
            return await pending
        except BaseException:
            # Ensure the underlying OpenAI/HTTP task is cancelled when the
            # outer asyncio.wait_for timeout fires (CancelledError injection).
            # Without this, the create_task() runs as an orphan after the
            # timeout, holding connections and emitting unhandled-exception
            # warnings when it eventually completes or fails.
            if not pending.done():
                pending.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await pending
            raise


    async def _count_existing_indices(self) -> int:
        """Count native index records for startup diagnostics, not readiness evidence."""
        from graphiti_core.driver.driver import GraphProvider

        try:
            if getattr(self.client.driver, "provider", None) == GraphProvider.FALKORDB:
                result = await self.client.driver.execute_query("CALL db.indexes() YIELD label RETURN count(label) AS cnt")
                records = result[0] if result else []
                return int(records[0]["cnt"]) if records else 0
            result = await self.client.driver.execute_query("SHOW INDEXES YIELD name RETURN count(*) AS cnt")
            return result.records[0]["cnt"] if result.records else 0
        except (OSError, RuntimeError, AttributeError) as exc:
            logger.debug("Could not count existing indices: %s", exc)
            return -1

    async def build_indices_and_constraints(
        self, *, force: bool = False, timeout: int = 15  # noqa: ASYNC109 -- bounds wait_for
    ) -> None:
        """Initialize Graphiti storage prerequisites once per client instance.

        Graphiti's driver constructor schedules build_indices_and_constraints() in the
        background. Neo4j waits at most ``timeout`` and then assumes that background task is
        handling it; FalkorDB waits until the setup has really finished, so no save starts
        while its index commands are still being sent.
        """
        from graphiti_core.driver.driver import GraphProvider

        if self._indices_ready and not force:
            return

        pre_count = await self._count_existing_indices()
        logger.info("build_indices_and_constraints starting (existing indices: %s)", pre_count)

        driver = getattr(self.client, "driver", None)
        if getattr(driver, "provider", None) == GraphProvider.FALKORDB:
            self._indices_ready = False  # a failed forced rerun must not leave the old answer
            with _quiet_equivalent_index_errors():
                await self._await_falkor_index_setup(driver, timeout=timeout)
            post_count = await self._count_existing_indices()
            logger.info("build_indices_and_constraints completed (indices now: %s)", post_count)
            self._indices_ready = True
            return

        try:
            with _quiet_equivalent_index_errors():
                await asyncio.wait_for(self.client.build_indices_and_constraints(), timeout=timeout)
            post_count = await self._count_existing_indices()
            logger.info("build_indices_and_constraints completed (indices now: %s)", post_count)
        except asyncio.TimeoutError:
            post_count = await self._count_existing_indices()
            logger.warning(
                "build_indices_and_constraints timed out after %ds (indices now: %s) — "
                "assuming Graphiti background init is handling it",
                timeout,
                post_count,
            )
        self._indices_ready = True

    async def _await_falkor_index_setup(self, driver: object, *, timeout: float) -> None:  # noqa: ASYNC109 -- warning interval
        """Wait for FalkorDB index setup to finish; an unfinished build never gets abandoned.

        The FalkorDB driver sends its index commands from a background ``_init_task`` that
        ``driver.close()`` owns, and an abandoned ``build_indices_and_constraints()`` would let
        a save start while the schema is still being written. So wait for the driver's task
        first, then for an explicit call of our own; errors of the explicit call propagate.
        """
        loop = asyncio.get_running_loop()
        init_task = getattr(driver, "_init_task", None)
        if init_task is not None and not init_task.done() and init_task.get_loop() is loop:
            await self._wait_while_pending(
                init_task, timeout=timeout, what="Graphiti driver index init"
            )
            if not init_task.cancelled():
                # The driver owns that task's errors; read the exception so asyncio does not
                # report it as never retrieved.
                init_task.exception()

        pending = asyncio.create_task(self.client.build_indices_and_constraints())
        try:
            await self._wait_while_pending(
                pending, timeout=timeout, what="build_indices_and_constraints"
            )
        except asyncio.CancelledError:
            pending.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pending
            raise
        pending.result()

    async def _wait_while_pending(
        self, task: asyncio.Task[Any], *, timeout: float, what: str  # noqa: ASYNC109 -- warning interval
    ) -> None:
        """Wait for ``task`` in ``timeout`` slices, warning after each slice that it still runs."""
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=timeout)
            if task in done:
                return
            logger.warning(
                "%s has not finished after %ss — startup is still waiting", what, timeout
            )

    async def add_episode(
        self,
        *,
        name: str,
        episode_body: str,
        source_description: str,
        reference_time: datetime,
        episode_uuid: str | None = None,
        attempt: int = 1,
        group_id: str = "",
        new_episode_uuid: str | None = None,
        publish_fence: MenhirPublishFence | None = None,
    ) -> Any:
        """Delegate episode ingestion to Graphiti.

        ``new_episode_uuid`` names the :Episodic Graphiti mints (the claim's reserved twin uuid) and
        ``publish_fence`` runs inside Graphiti's publish transaction. Both are forwarded only when
        the installed native ``add_episode`` accepts them; a fence it cannot accept fails closed.
        With a fence, the anchored-time persist and the kept-conflict records run inside that
        transaction (as fence extras) instead of after it.
        """
        from menhir.infrastructure.graphiti_extraction_policy import (
            AnchoredTimeSlot,
            anchored_time_owner,
            anchored_time_slot,
            get_extraction_receipt,
        )

        # Graphiti 1.0 requires a str group_id: the default namespace is "", never None.
        group_id = "" if group_id is None else group_id
        native_publish_kwargs = self._native_publish_kwargs(new_episode_uuid, publish_fence)
        receipt = get_extraction_receipt()
        native_publish_kwargs.update(self._replay_kwargs(new_episode_uuid, receipt))
        native_publish_kwargs.update(self._entity_types_kwargs())

        # Mention surfaces (E2a): record each extracted name per resolved uuid and write them
        # on the episode's MENTIONS edges inside the fenced publish. The recorder never replaces
        # a trace already passed: the fork writes the trace's own fields, so a bench capture is
        # observed in place. Off without a fence (the extra runs only in the fenced tx).
        surface_recorder: SurfaceRecorder | None = None
        observed_capture: CandidateCapture | None = None
        mention_surfaces_extra = None
        # Identity match (MENHIR_IDENTITY_MATCH) rides inside the surface JSON, so it needs both
        # the mention-surface writer and typed entities. Off otherwise: no state, no graph reads.
        identity_state, identity_binding = self._install_identity_match(
            publish_fence, group_id=group_id
        )
        try:
            if self._mention_surfaces_enabled(publish_fence):
                (
                    surface_recorder,
                    observed_capture,
                    mention_surfaces_extra,
                ) = self._install_mention_surfaces(native_publish_kwargs, identity_state)

            # Only a report this invocation produced may be persisted: a reused receipt can hold an
            # earlier call's report, and a receipt shared by a concurrent call can hold that call's.
            # The per-call slot keeps this call's report even after a concurrent call replaces the
            # receipt's (P3b-3).
            owner = uuid4().hex
            owner_binding = anchored_time_owner.set(owner)
            slot_binding = anchored_time_slot.set(AnchoredTimeSlot(owner=owner))
            state = InvalidationGuardState(owner=owner, source=source_description)
            guard_binding = invalidation_guard_state.set(state)
            try:
                fenced = publish_fence is not None
                if publish_fence is not None:
                    native_publish_kwargs["publish_fence"] = publish_fence.with_extras(
                        *self._fence_extras(
                            receipt,
                            owner,
                            state,
                            group_id=group_id,
                            reference_time=reference_time,
                            mention_surfaces_extra=mention_surfaces_extra,
                        )
                    )
                owned_extra: dict[str, Any] = (
                    {"native_publish_kwargs": native_publish_kwargs, "fenced": fenced}
                    if native_publish_kwargs or fenced
                    else {}
                )
                result = await self._add_episode_owned(
                    receipt, owner,
                    name=name, episode_body=episode_body, source_description=source_description,
                    reference_time=reference_time, episode_uuid=episode_uuid, group_id=group_id,
                    **owned_extra,
                )
                if not fenced:
                    await self._record_kept_conflicts(
                        state, getattr(getattr(result, "episode", None), "uuid", None) or episode_uuid
                    )
                return result
            finally:
                invalidation_guard_state.reset(guard_binding)
                anchored_time_slot.reset(slot_binding)
                anchored_time_owner.reset(owner_binding)
                if observed_capture is not None and surface_recorder is not None:
                    observed_capture.remove_resolution_observer(surface_recorder.record)
        finally:
            if identity_binding is not None:
                identity_match_state.reset(identity_binding)

    def _identity_match_enabled(self, publish_fence: MenhirPublishFence | None) -> bool:
        """Identity match is effective only with typed entities AND mention surfaces both on."""
        return (
            str(getattr(self, "identity_match_mode", "off")).strip().lower() == "on"
            and str(getattr(self, "entity_types_mode", "off")).strip().lower() == "on"
            and self._mention_surfaces_enabled(publish_fence)
        )

    def _warn_identity_match_prerequisites(self) -> None:
        """Say once that identity match is on but a switch it needs is off."""
        global _IDENTITY_MATCH_PREREQUISITES_WARNED
        if _IDENTITY_MATCH_PREREQUISITES_WARNED:
            return

        def _mode(name: str) -> str:
            return str(getattr(self, name, "off")).strip().lower()

        if _mode("identity_match_mode") == "on" and "off" in (
            _mode("entity_types_mode"), _mode("entity_mention_surfaces_mode"),
        ):
            _IDENTITY_MATCH_PREREQUISITES_WARNED = True
            logger.warning(
                "MENHIR_IDENTITY_MATCH is on but needs MENHIR_ENTITY_TYPES and "
                "MENHIR_ENTITY_MENTION_SURFACES on too; identity match is disabled."
            )

    def _install_identity_match(
        self, publish_fence: MenhirPublishFence | None, *, group_id: str
    ) -> tuple[IdentityMatchState | None, contextvars.Token[IdentityMatchState | None] | None]:
        """Create and bind the per-episode identity-match state, or ``(None, None)`` when off.

        The reader closes over the client's ``GraphBackend`` (a named read op) and the call's
        logical namespace, so a single synchronous ``fetch_identity_evidence`` call per candidate
        reaches the graph. Nothing is created or read when the flag is off or either surface/type
        mode is off, so those calls are byte-identical to today.
        """
        if not self._identity_match_enabled(publish_fence):
            self._warn_identity_match_prerequisites()
            return None, None
        backend = self._identity_match_backend()
        if backend is None:
            global _IDENTITY_MATCH_NO_BACKEND_WARNED
            if not _IDENTITY_MATCH_NO_BACKEND_WARNED:
                _IDENTITY_MATCH_NO_BACKEND_WARNED = True
                logger.warning(
                    "MENHIR_IDENTITY_MATCH is on but no GraphBackend is reachable on the client; "
                    "identity match is disabled."
                )
            return None, None
        namespace = self._identity_match_namespace(group_id)
        state = IdentityMatchState(
            reader=lambda node_uuid, ns: backend.fetch_identity_evidence(
                node_uuid=node_uuid, namespace=ns
            ),
            namespace=namespace,
        )
        binding = identity_match_state.set(state)
        return state, binding

    def _identity_match_namespace(self, group_id: str) -> str:
        """The logical namespace for the evidence read: physical ``""`` -> logical ``default``."""
        group = str(group_id or "")
        return "default" if group in ("", "default") else group

    def _identity_match_backend(self) -> GraphBackend | None:
        """The client's ``GraphBackend``, or ``None`` when none is reachable."""
        backend = getattr(self, "graph_backend", None)
        if backend is not None and hasattr(backend, "fetch_identity_evidence"):
            return backend
        return None

    def _mention_surfaces_enabled(self, publish_fence: MenhirPublishFence | None) -> bool:
        """Whether mention surfaces are on for this call (they need a fence to write inside)."""
        return (
            str(getattr(self, "entity_mention_surfaces_mode", "off")).strip().lower() == "on"
            and publish_fence is not None
        )

    def _install_mention_surfaces(
        self, native_publish_kwargs: dict[str, Any], identity_state: IdentityMatchState | None = None
    ) -> tuple[SurfaceRecorder | None, CandidateCapture | None, AfterWriteExtra | None]:
        """Attach the mention-surface recorder to the trace and build its fence extra.

        Returns the recorder, the capture it observes (when it observes one) and the extra.
        """
        try:
            params = inspect.signature(self.client.add_episode).parameters
        except (AttributeError, TypeError, ValueError):
            params = {}
        accepts_trace = "resolution_trace" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        existing_trace = native_publish_kwargs.get("resolution_trace")
        if not (accepts_trace and MentionSurfaceTrace is not None):
            global _MENTION_SURFACES_UNSUPPORTED_WARNED
            if not _MENTION_SURFACES_UNSUPPORTED_WARNED:
                _MENTION_SURFACES_UNSUPPORTED_WARNED = True
                logger.warning(
                    "MENHIR_ENTITY_MENTION_SURFACES is on but the installed graphiti_core "
                    "add_episode has no resolution_trace parameter; not recording mention surfaces."
                )
            return None, None, None
        surface_recorder = SurfaceRecorder(
            match_lookup=match_lookup_for(identity_state) if identity_state is not None else None,
            suggest_same_memory=identity_state is not None,
        )
        observed_capture: CandidateCapture | None = None
        if existing_trace is None:
            native_publish_kwargs["resolution_trace"] = MentionSurfaceTrace(
                recorder=surface_recorder
            )
        elif isinstance(existing_trace, CandidateCapture):
            existing_trace.add_resolution_observer(surface_recorder.record)
            observed_capture = existing_trace
        else:
            logger.warning(
                "Mention surfaces skipped: unknown resolution_trace type %s",
                type(existing_trace).__name__,
            )
            return None, None, None
        return surface_recorder, observed_capture, surfaces_after_write_extra(surface_recorder)

    def _fence_extras(
        self,
        receipt: object,
        owner: str,
        state: InvalidationGuardState,
        *,
        group_id: str,
        reference_time: datetime,
        mention_surfaces_extra: AfterWriteExtra | None,
    ) -> list[Any]:
        """The fence extras for this call, in the order they run inside the publish transaction."""
        extras: list[Any] = [
            self._anchored_time_extra(receipt, owner, group_id, reference_time),
            self._kept_conflicts_extra(state),
        ]
        if str(self.entity_types_mode).strip().lower() == "on":
            extras.append(self._entity_kind_extra())
        if mention_surfaces_extra is not None:
            extras.append(mention_surfaces_extra)
        if str(self.fact_ended_by_mode).strip().lower() == "on":
            extras.append(ended_by_after_write_extra(state))
        return extras
    def _native_publish_kwargs(
        self, new_episode_uuid: str | None, publish_fence: MenhirPublishFence | None
    ) -> dict[str, Any]:
        """Fence kwargs the installed native ``add_episode`` accepts; fail closed on a fence it cannot.

        With a fence, the reserved twin uuid must be present and match ``new_episode_uuid`` before
        any LLM spend, and the installed add_episode must accept ``new_episode_uuid``; otherwise
        the publish is vetoed with PublishFenced("uuid_not_reserved") instead of running unfenced.
        """
        if new_episode_uuid is None and publish_fence is None:
            return {}
        try:
            params = inspect.signature(self.client.add_episode).parameters
        except (TypeError, ValueError):
            params = {}
        accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())

        def accepts(name: str) -> bool:
            return name in params or accepts_kwargs

        if publish_fence is not None:
            from menhir.infrastructure.publish_fence import PublishFenced

            reserved_twin_uuid = str(
                getattr(getattr(publish_fence, "claim", None), "reserved_twin_uuid", "") or ""
            )
            if new_episode_uuid is None or str(new_episode_uuid) != reserved_twin_uuid:
                raise PublishFenced("uuid_not_reserved")
            # The existing RuntimeError for a missing publish_fence parameter already fails closed;
            # only refuse a fence whose new_episode_uuid the installed add_episode cannot accept.
            if not accepts("publish_fence"):
                raise RuntimeError(
                    "A publish fence was requested but the installed graphiti_core add_episode has no "
                    "publish_fence parameter (install the pinned archolith-graphiti-core); "
                    "refusing to publish unfenced."
                )
            if not accepts("new_episode_uuid"):
                raise PublishFenced("uuid_not_reserved")
            return {
                "new_episode_uuid": new_episode_uuid,
                "publish_fence": publish_fence,
            }

        kwargs: dict[str, Any] = {}
        if new_episode_uuid is not None and accepts("new_episode_uuid"):
            kwargs["new_episode_uuid"] = new_episode_uuid
        return kwargs

    def _replay_kwargs(self, new_episode_uuid: str | None, receipt: Any) -> dict[str, Any]:
        """#469 kwargs the installed native ``add_episode`` accepts.

        Nothing without a candidate capture: replay capture is bench-only for now. With one bound:
        ``prompt_attributes='declared'`` (D9), the capture as ``resolution_trace`` (an old fork
        leaves it ``not_captured``) and ``uuid_seed`` set to the twin uuid (D5). When the self bind
        could put a reserved uuid in the extraction, the reserved uuids go in
        ``uuid_seed_preserve`` so the reseed keeps them (the pre-resolution hook matches the bound
        node by that uuid). A fork without that parameter would replace them, so that call runs
        unseeded and its capture is incomplete.
        """
        try:
            params = inspect.signature(self.client.add_episode).parameters
        except (AttributeError, TypeError, ValueError):
            params = {}
        accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())

        def accepts(name: str) -> bool:
            return name in params or accepts_kwargs

        kwargs: dict[str, Any] = {}
        capture = active_candidate_capture()
        if capture is None:
            return kwargs
        if accepts("prompt_attributes"):
            kwargs["prompt_attributes"] = "declared"
        if not accepts("resolution_trace"):
            capture.mark_not_captured()
            return kwargs
        kwargs["resolution_trace"] = capture
        if not accepts("uuid_seed"):
            capture.mark_incomplete("fork_without_uuid_seed")
        elif new_episode_uuid is None:
            capture.mark_incomplete("no_twin_uuid_for_seed")
        else:
            reserved = _self_bind_reserved_uuids(receipt)
            if reserved and not accepts("uuid_seed_preserve"):
                capture.mark_incomplete("uuid_seed_conflicts_with_self_bind")
            else:
                kwargs["uuid_seed"] = new_episode_uuid
                if reserved:
                    kwargs["uuid_seed_preserve"] = reserved
        return kwargs

    def _entity_types_kwargs(self) -> dict[str, Any]:
        """Typed entity extraction kwargs the installed native ``add_episode`` accepts.

        Nothing unless ``entity_types_mode`` is on: the mode is read once from
        settings at client construction and carried on the instance, so a
        mid-process environment change cannot flip extraction. With it on but no
        ``entity_types`` parameter, warn once per process and pass nothing,
        leaving the call exactly as before.
        """
        global _ENTITY_TYPES_UNSUPPORTED_WARNED
        enabled = str(self.entity_types_mode).strip().lower() == "on"
        if not enabled:
            return {}
        try:
            params = inspect.signature(self.client.add_episode).parameters
        except (AttributeError, TypeError, ValueError):
            params = {}
        accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        if "entity_types" not in params and not accepts_kwargs:
            if not _ENTITY_TYPES_UNSUPPORTED_WARNED:
                _ENTITY_TYPES_UNSUPPORTED_WARNED = True
                logger.warning(
                    "MENHIR_ENTITY_TYPES is on but the installed graphiti_core "
                    "add_episode has no entity_types parameter; not passing entity types."
                )
            return {}
        return {"entity_types": ENTITY_KINDS}

    def _anchored_time_extra(
        self, receipt: Any, owner: str, group_id: str, reference_time: datetime
    ) -> Any:
        """Fence extra: persist this call's anchored-time contract inside the publish transaction."""

        async def extra(tx: Any, *, episode_uuid: str, entity_edge_uuids: Sequence[str]) -> None:
            from menhir.infrastructure.anchored_time import _utc_date
            from menhir.infrastructure.anchored_time_persist import (
                persist_anchored_time_in_command,
                persist_anchored_time_in_tx,
            )
            from menhir.infrastructure.graphiti_extraction_policy import owned_anchored_time_report
            from menhir.infrastructure.publish_fence import _tx_run

            report = owned_anchored_time_report(receipt, owner)
            if report is None or report.status != "ok":
                return
            capture = publish_capture_of(tx)
            if capture is not None:
                persist_anchored_time_in_command(
                    capture,
                    report,
                    episode_uuid=episode_uuid,
                    group_id=group_id,
                    edge_uuids=entity_edge_uuids,
                    speech_date=_utc_date(reference_time),
                )
                return
            await persist_anchored_time_in_tx(
                partial(_tx_run, tx),
                report,
                episode_uuid=episode_uuid,
                group_id=group_id,
                edge_uuids=entity_edge_uuids,
                # UTC, like Graphiti's stored valid_at, so rendering can compare them exactly.
                speech_date=_utc_date(reference_time),
            )

        return extra

    def _kept_conflicts_extra(self, state: InvalidationGuardState) -> Any:
        """Fence extra: record the edges the invalidation guard kept, inside the publish transaction."""

        async def extra(tx: Any, *, episode_uuid: str, entity_edge_uuids: Sequence[str]) -> None:
            from menhir.infrastructure.cypher_dialect import FALKOR, dialect_for
            from menhir.infrastructure.publish_fence import _tx_run

            if state.kept:
                # The tx is the engine's own: the Falkor wrapper holds its repository.
                native = dialect_for(getattr(tx, "_falkor_repo", tx)) is FALKOR
                await record_kept_conflicts_in_tx(
                    partial(_tx_run, tx),
                    state.kept,
                    cause_episode_uuid=episode_uuid,
                    native=native,
                )

        return extra

    def _entity_kind_extra(self) -> AfterWriteExtra:
        """Fence extra: mirror each mentioned entity's kind label onto ``entity_kind``."""

        async def extra(tx: object, *, episode_uuid: str, entity_edge_uuids: Sequence[str]) -> None:
            from menhir.infrastructure.publish_fence import _tx_run

            capture = publish_capture_of(tx)
            if capture is not None:
                # One composed Falkor command cannot read the rows back, so the same rule runs
                # server-side: labels matched in their stored case, in ENTITY_KINDS order, and
                # an entity with no kind keeps whatever entity_kind it already has.
                capture.plan.write(
                    ENTITY_KIND_MIRROR_CYPHER_NATIVE,
                    {
                        "episode_uuid": episode_uuid,
                        "kind_labels": list(ENTITY_KINDS),
                        "self_roles": sorted(_SELF_ENTITY_ROLES),
                    },
                    label="entity_kind",
                )
                return
            rows = await _tx_run(
                tx,
                "MATCH (:Episodic {uuid:$episode_uuid})-[:MENTIONS]->(n:Entity) "
                "RETURN n.uuid AS uuid, labels(n) AS labels, "
                "coalesce(n.is_self, false) AS is_self, n.entity_role AS entity_role",
                {"episode_uuid": episode_uuid},
            )
            grouped: dict[str, list[str]] = {}
            for row in rows:
                # Both self tiers are people; a resolved self node need not carry a Person label.
                if row.get("is_self") is True or row.get("entity_role") in _SELF_ENTITY_ROLES:
                    kind: str | None = "person"
                else:
                    kind = kind_for_labels(row.get("labels") or [])
                uuid = row.get("uuid")
                if kind is None or not uuid:
                    continue
                grouped.setdefault(kind, []).append(str(uuid))
            for kind, uuids in grouped.items():
                await _tx_run(
                    tx,
                    "UNWIND $uuids AS u MATCH (n:Entity {uuid:u}) SET n.entity_kind = $kind",
                    {"uuids": uuids, "kind": kind},
                )

        return extra

    async def _record_kept_conflicts(
        self, state: InvalidationGuardState, cause_episode_uuid: str | None = None
    ) -> None:
        """Record unresolved conflicts for edges the guard kept; never fails the episode.

        This path has no erasure fence (a fenced call records inside its publish transaction),
        so it copies no fact text: the record keeps both edge uuids and the facts are read from
        the edges. A failed write is logged with the ids and counted as a lifecycle event; it is
        not raised because the episode is already committed and a retry would re-extract it.
        """
        if not state.kept:
            return
        try:
            await record_kept_conflicts(
                self.client.driver,
                [replace(item, kept_fact="", cause_fact="") for item in state.kept],
                cause_episode_uuid=cause_episode_uuid,
            )
        except Exception:
            pairs = [(item.kept_edge_uuid, item.cause_edge_uuid) for item in state.kept]
            logger.exception(
                "Recording kept-edge conflicts failed; edges stay kept episode=%s pairs=%s",
                cause_episode_uuid, pairs,
            )
            await asyncio.to_thread(
                partial(
                    record_lifecycle_event,
                    component="graphiti_client",
                    event="kept_conflict_write_failed",
                    state="failed",
                    episode_uuid=cause_episode_uuid,
                    details={"pairs": len(pairs)},
                )
            )

    async def _add_episode_owned(
        self,
        receipt: Any,
        owner: str,
        *,
        name: str,
        episode_body: str,
        source_description: str,
        reference_time: datetime,
        episode_uuid: str | None,
        group_id: str,
        native_publish_kwargs: dict[str, Any] | None = None,
        fenced: bool = False,
    ) -> Any:
        if receipt is not None and "enforce" in (
            str(receipt.self_bind_mode),
            str(getattr(receipt, "inferred_bind_mode", "")),
        ):
            # A partial construction must not reopen probabilistic self resolution.
            # Check before the native add_episode call can perform any persistence.
            if not menhir_resolution_hooks_installed(self.client):
                raise RuntimeError(
                    "canonical-self enforce requires the Menhir extraction and resolution "
                    "policy hooks to be installed on the Graphiti instance"
                )
        task = "memory: graphiti add_episode"
        # Graphiti extracts with the LLM before it embeds, so with the embed breaker refusing an
        # episode would pay for extraction on every requeue and then fail. Refuse it up front;
        # the ingest worker requeues a CircuitOpenError for the breaker's remaining cooldown.
        embed_breaker = getattr(self, "_embed_breaker", None)
        embed_refusal = embed_breaker.refusal_snapshot() if embed_breaker is not None else None
        if embed_refusal is not None:
            refused = CircuitOpenError(
                f"Circuit breaker open for {self._embed_breaker.name}; episode needs embeddings",
                snapshot=embed_refusal,
            )
            tag_breaker_origin(refused, self._embed_breaker.name)
            raise refused
        self._note_embedder_bypass()
        child_task_id = f"{(episode_uuid or name).replace('-', '')[:8]}:graphiti:add-episode:{int(perf_counter() * 1000)}"
        request_started = perf_counter()
        logger.debug("Graphiti add_episode request begin name=%s", name)
        await asyncio.to_thread(
            partial(
                record_lifecycle_event,
                component="graphiti_client",
                event="add_episode_request",
                state="started",
                episode_uuid=episode_uuid,
                details={"name": name, "task": task, "child_task_id": child_task_id},
            )
        )
        # ``episode_uuid`` is Menhir's queue-node uuid, used here for telemetry correlation. The
        # :Episodic (twin) Graphiti mints is named by ``new_episode_uuid`` (the claim's reserved
        # twin uuid) when the fork accepts it; otherwise Graphiti picks the uuid itself.
        result = await self._llm_breaker.call(
            lambda: self._await_add_episode_request(
                awaitable=self.client.add_episode(
                    name=name,
                    episode_body=episode_body,
                    source_description=source_description,
                    reference_time=reference_time,
                    group_id=group_id,
                    **(native_publish_kwargs or {}),
                ),
            )
        )
        logger.debug(
            "Graphiti add_episode request complete name=%s duration_ms=%s",
            name,
            int((perf_counter() - request_started) * 1000),
        )
        await asyncio.to_thread(
            partial(
                record_lifecycle_event,
                component="graphiti_client",
                event="add_episode_request",
                state="completed",
                episode_uuid=episode_uuid,
                details={
                    "name": name,
                    "duration_ms": int((perf_counter() - request_started) * 1000),
                    "task": task,
                    "child_task_id": child_task_id,
                },
            )
        )
        from menhir.infrastructure.graphiti_extraction_policy import owned_anchored_time_report

        report = owned_anchored_time_report(receipt, owner)
        if not fenced and report is not None and report.status == "ok":
            from menhir.infrastructure.anchored_time import _utc_date
            from menhir.infrastructure.anchored_time_persist import persist_anchored_time

            episode = getattr(result, "episode", None)
            await persist_anchored_time(
                self.client.driver,
                report,
                episode_uuid=getattr(episode, "uuid", None),
                group_id=group_id,
                edge_uuids=[getattr(e, "uuid", None) for e in (getattr(result, "edges", None) or [])],
                # UTC, like Graphiti's stored valid_at, so rendering can compare them exactly.
                speech_date=_utc_date(reference_time),
            )
        return result
