"""Episode intake, processing waits, direct ingest, and memory flag operations."""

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
from menhir.domain.erased_write import ErasedWriteRefusedError, erased_write_refusal
from menhir.domain.ingest import (
    EXTRACTION_MODE_STORE_ONLY,
    IDEMPOTENCY_CONFLICT_MESSAGE,
    CopySource,
    IdempotencyKeyConflict,
    episode_ingest_key,
    episode_request_digest,
    is_constraint_violation,
    normalize_idempotency_key,
)
from menhir.domain.models import ProcessingState
from menhir.domain.preference import Preference
from menhir.infrastructure.preference_scopes import resolve_preference
from menhir.domain.secret_scrub import ScrubbedText, prepare_memory_text
from menhir.domain.verbatim_skip_status import effective_processing_row
from menhir.infrastructure import GraphitiClient, LLMAdapter, MemoryGraphAdapter
from menhir.infrastructure.git_log import current_head
from menhir.infrastructure.paths import repo_root_for_project
from menhir.infrastructure.publish_fence import CopyFenced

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
from menhir.services.evidence_projection import project_admitted_turn
from menhir.services.ingest_gate import IngestGate
from menhir.services.ingest_limits import (
    validate_memory_payload,
    validate_redacted_memory_payload,
)

logger = logging.getLogger(__name__)

from menhir.services.ingest_models import (
    _belief_commit_context,
    _parse_occurred_at,
)

class IngestIntakeMixin:
    async def queue_episode_for_enrichment(
        self,
        episode: str,
        session: MemorySession,
        source: str,
        diff: str | None = None,
        flagged: bool = False,
        bootstrap_scope: str | None = None,
        namespace: str | None = None,
        occurred_at: str | None = None,
        turn_evidence_uuid: str | None = None,
        user_statement: str | None = None,
        role: str | None = None,
        idempotency_key: str | None = None,
        store_only: bool = False,
        copy_source: CopySource | None = None,
        preference: Preference | None = None,
    ) -> IngestResult:
        """Durably record a raw episode and queue background enrichment.

        `store_only`: store and embed the episode for the source-memory lane, but never extract
        it and never mint its turn's evidence projection. For turns with nothing to extract (a
        fact-free question), where extraction would collapse and fail the episode.

        Gate user-tier claims (source='user' or 'manual') using turn evidence grounding before
        persistence. If the claim is ungrounded, downgrade to agent_inference tier.

        `user_statement`: the agent-supplied verbatim user words. Recorded as `:TurnEvidence`
        with source_kind='agent_quoted' -- provenance for scalar perception ONLY. It is never
        passed to the admission gate and never counts as user foundation.
        """

        # One thread hop for every graph write. The projection takes the namespace fence lock,
        # which a same-namespace publish holds inside an async transaction only this loop can
        # commit; waiting for it on the loop hangs the process (release PR #599 E2E).
        # test_fence_lock_off_event_loop_online exercises that race.
        outcome = await asyncio.to_thread(
            self._record_episode_for_enrichment, episode, session, source, diff, flagged,
            bootstrap_scope, namespace, occurred_at, turn_evidence_uuid, user_statement, role,
            idempotency_key, store_only, copy_source, preference,
        )
        if isinstance(outcome, IngestResult):
            return outcome
        episode_uuid, evidence_projection_uuid = outcome
        if self._enrichment_enabled:
            try:
                if not await self._ensure_enrichment_worker():
                    # No consumer in this process (it does not hold the scheduler lease). The
                    # episode is durable PENDING; the lease holder's recovery picks it up, so
                    # do not park an id in a queue nothing drains.
                    return self._pending_recovery_result(episode_uuid)
                await self._enqueue_pending_episode(episode_uuid)
            except Exception as exc:  # noqa: BLE001 -- the durable episode must remain recoverable
                logger.error(
                    "Could not schedule saved episode %s for enrichment (%s)",
                    episode_uuid, type(exc).__name__,
                )
                return self._pending_recovery_result(episode_uuid)
            # The companion is also PENDING and can be recovered independently of the memory.
            if evidence_projection_uuid:
                try:
                    await self._enqueue_pending_episode(evidence_projection_uuid)
                except Exception as exc:  # noqa: BLE001 -- projection scheduling cannot undo a saved episode
                    logger.error(
                        "Could not schedule evidence projection %s for saved episode %s (%s)",
                        evidence_projection_uuid,
                        episode_uuid,
                        type(exc).__name__,
                    )

        return IngestResult(
            episode_id=episode_uuid,
            status=IngestStatus.QUEUED,
            nodes_touched=1,
            edges_touched=0,
        )

    def _record_episode_for_enrichment(
        self,
        episode: str,
        session: MemorySession,
        source: str,
        diff: str | None,
        flagged: bool,
        bootstrap_scope: str | None,
        namespace: str | None,
        occurred_at: str | None,
        turn_evidence_uuid: str | None,
        user_statement: str | None,
        role: str | None,
        idempotency_key: str | None,
        store_only: bool,
        copy_source: CopySource | None = None,
        preference: Preference | None = None,
    ) -> IngestResult | tuple[str, str | None]:
        """The synchronous part of ``queue_episode_for_enrichment``; runs on a worker thread.

        Returns an ``IngestResult`` to hand back as-is (idempotent replay, or FAILED), or the
        episode uuid and the evidence projection uuid (or None) to enqueue.
        """

        validate_memory_payload(episode, diff, user_statement=user_statement)

        # #577: scrub before the digest, evidence, or the episode sees the text. Under policy
        # 'refuse' this raises SecretRefused (a ValueError) before anything is persisted.
        episode = prepare_memory_text(episode)
        diff = prepare_memory_text(diff) if diff else diff
        # Redaction can lengthen the text; re-check what is actually stored so preflight never
        # parks an episode that intake accepted (#876).
        validate_redacted_memory_payload(
            episode, diff, getattr(self, "_graphiti_episode_max_estimated_tokens", None)
        )
        user_statement = prepare_memory_text(user_statement) if user_statement else user_statement
        if user_statement is not None:
            # The stored statement is the redacted text; re-check the same bound on it (#876).
            validate_redacted_memory_payload(user_statement)
        redacted_kinds = tuple(dict.fromkeys(
            kind
            for scrubbed in (episode, diff, user_statement)
            if isinstance(scrubbed, ScrubbedText)
            for kind in scrubbed.kinds
        ))
        if redacted_kinds:
            logger.info(
                "secret_redactions session=%s kinds=%s count=%d",
                session.session_id, ",".join(redacted_kinds), len(redacted_kinds),
            )

        from menhir.domain.turn_role import TURN_ROLES

        # Exact match, like the REST Literal, so every transport accepts the same values.
        if role is not None and (not isinstance(role, str) or role not in TURN_ROLES):
            raise ValueError(f"invalid role: {role!r}")
        turn_role = role

        from menhir.domain.namespace import normalize_namespace, stamped_namespace
        from menhir.domain.bootstrap_scope import normalize_bootstrap_scope_for_flag
        from menhir.domain.truth.admission_gate import evaluate_user_tier_claim

        episode_uuid = str(uuid4())
        episode_name = f"episode-{session.session_id}-{episode_uuid}"
        reference_time = _parse_occurred_at(occurred_at)
        normalized_bootstrap_scope = normalize_bootstrap_scope_for_flag(bootstrap_scope, flagged)
        normalized_user_statement = (user_statement or "").strip() or None

        if preference is not None and preference.project_ids is None:
            preference = resolve_preference(self.graph_adapter, preference)

        # Idempotent submit: a repeat of the same key + content returns the existing anchor and
        # does nothing else. Outside the try below so a conflict propagates instead of FAILED.
        # A blank key is treated as absent: no lookup, no anchor.
        ingest_key: str | None = None
        ingest_digest: str | None = None
        if idempotency_key is not None:
            key = normalize_idempotency_key(idempotency_key)
            if key is not None:
                ingest_key = episode_ingest_key(key, normalize_namespace(namespace))
                ingest_digest = episode_request_digest(
                    content=episode,
                    diff=diff,
                    source=source,
                    flagged=flagged,
                    bootstrap_scope=normalized_bootstrap_scope,
                    occurred_at=occurred_at,
                    role=role,
                    turn_evidence_uuid=turn_evidence_uuid,
                    user_statement=normalized_user_statement,
                    store_only=store_only,
                    preference_json=preference.to_json() if preference else None,
                )
                try:
                    existing = self.graph_adapter.find_episode_by_ingest_key(ingest_key)
                except Exception as lookup_exc:  # noqa: BLE001 -- sanitize all lookup errors
                    return self._lookup_failed_result(lookup_exc)
                # An erase may be about to delete the hit, so confirm it under the write admission;
                # a node that is gone goes on to the create, which checks the key. A copied episode
                # (candidate approval) keeps the plain hit: its committed episode is not to be lost
                # to an unrelated erase.
                if existing is not None and copy_source is None:
                    try:
                        existing = self.graph_adapter.find_episode_by_ingest_key(
                            ingest_key, admitted_namespace=normalize_namespace(namespace)
                        )
                    except CopyFenced as fenced:
                        raise self._fenced_write_error(
                            fenced, copy_source, session.session_id
                        ) from None
                    except Exception as lookup_exc:  # noqa: BLE001 -- sanitize all admitted reread errors
                        return self._lookup_failed_result(lookup_exc)
                if existing is not None:
                    return self._idempotent_replay_result(existing, ingest_digest)

        agent_quoted_turn_id: str | None = None
        statement_text = (user_statement or "").strip()

        try:
            # Gate user-tier claims: fetch turn evidence and evaluate.
            # Rewrite source BEFORE persistence so source_confidence_for() naturally derives correct tier.
            # Wrap in try/except so any fetch_turn_evidence errors fail closed (downgrade to agent_inference).
            effective_source = source
            verdict = None
            if source.strip().lower() in ("user", "manual"):
                try:
                    turn_evidence = None
                    if turn_evidence_uuid:
                        turn_evidence = self.graph_adapter.fetch_turn_evidence(turn_evidence_uuid)
                    verdict = evaluate_user_tier_claim(
                        requested_source=source,
                        turn_evidence=turn_evidence,
                        claimed_text=episode,
                        session_id=session.session_id,
                        namespace=namespace,
                    )
                    effective_source = verdict.effective_source
                except Exception as e:  # noqa: BLE001 -- any evidence failure downgrades the source
                    # Fail closed: any gate evaluation error downgrades to agent_inference
                    logger.warning(
                        "Admission gate evaluation failed for session=%s: %s; downgrading to agent_inference",
                        session.session_id, type(e).__name__,
                    )
                    effective_source = "agent_inference"
                    verdict = evaluate_user_tier_claim(
                        requested_source=source,
                        turn_evidence=None,
                        claimed_text=episode,
                        session_id=session.session_id,
                        namespace=namespace,
                    )

            pending_kwargs: dict[str, object] = {}
            if preference is not None:
                pending_kwargs["preference"] = preference
            if normalized_bootstrap_scope is not None:
                pending_kwargs["bootstrap_scope"] = normalized_bootstrap_scope
            if turn_role is not None:
                pending_kwargs["turn_role"] = turn_role
            if ingest_key is not None:
                pending_kwargs["ingest_key"] = ingest_key
                pending_kwargs["ingest_request_sha256"] = ingest_digest
            if store_only:
                pending_kwargs["extraction_mode"] = EXTRACTION_MODE_STORE_ONLY
            if copy_source is not None:
                pending_kwargs["copy_source"] = copy_source
            try:
                self.graph_adapter.create_pending_episode(
                    episode_uuid=episode_uuid,
                    name=episode_name,
                    content=episode,
                    session_id=session.session_id,
                    user_id=session.user_id,
                    source=effective_source,
                    source_confidence=source_confidence_for(effective_source),
                    diff=diff or None,
                    user_flagged=flagged,
                    namespace=stamped_namespace(namespace),
                    reference_time=reference_time,
                    **pending_kwargs,
                )
            except Exception as create_exc:
                if ingest_key is None or not is_constraint_violation(create_exc):
                    raise
                # Lost a concurrent first-submit race: return the winner's anchor.
                existing = (
                    self.graph_adapter.find_episode_by_ingest_key(
                        ingest_key, admitted_namespace=normalize_namespace(namespace)
                    )
                    if copy_source is None
                    else self.graph_adapter.find_episode_by_ingest_key(ingest_key)
                )
                if existing is None:
                    raise
                return self._idempotent_replay_result(existing, ingest_digest)

            # Agent-quoted evidence (best-effort, like every other provenance write below): record
            # the caller's verbatim user words as a role='user' :TurnEvidence stamped
            # source_kind='agent_quoted'. A failure is logged and NEVER fails the ingest; a
            # whitespace-only statement is ignored. The returned turn id feeds ONLY the ungated
            # provenance branch below -- it must never reach the admission gate as grounds.
            if statement_text:
                # One add_memory request is one statement: key the evidence on the request so a repeated
                # identical statement stays a separate observation instead of merging onto the first
                # (#1110). Written only after the episode exists: a request that fails or loses the
                # idempotency race leaves no evidence, so a client's retry is not a second observation.
                try:
                    recorded = self.graph_adapter.record_turn_evidence(
                        text=statement_text,
                        role="user",
                        declarant="user",
                        source_kind="agent_quoted",
                        session_id=session.session_id,
                        namespace=namespace,
                        source_client=(session.client_name or None),
                        prompt_id=ingest_key or episode_uuid,
                    )
                    agent_quoted_turn_id = str(recorded.get("turn_id") or "").strip() or None
                except ErasedWriteRefusedError as exc:
                    logger.warning(
                        "agent_quoted turn evidence refused for session=%s reason=%s; "
                        "memory proceeds without it",
                        session.session_id, exc.reason,
                    )
                except Exception as exc:  # noqa: BLE001 -- the episode already exists
                    logger.warning(
                        "Failed to record agent_quoted turn evidence for session=%s; "
                        "memory proceeds without it (non-fatal, %s)",
                        session.session_id, type(exc).__name__,
                    )

            # Provenance (best-effort): persist the evidence->memory join, so a scalar View founded on
            # this turn can reach the memory built from it (and back).
            #
            # THIS EDGE IS NOT THE TIER DECISION. It records that a memory was written in the context
            # of a captured turn, which is true of EVERY source; the gate above decides whether a
            # client may CLAIM user authority, which is a different question. The two were welded
            # together only because both need the same uuid, and the cost was severe: this block used
            # to live inside the `source in ("user", "manual")` branch, so agent-sourced memories --
            # claude-code, codex, opencode, i.e. all of production -- never drew one. G14's scalar
            # loader hands out `:TurnEvidence.turn_id`s whenever any Turn evidence exists, and
            # `fetch_linked_entities_for_episode` resolves those back to an episode THROUGH THIS EDGE.
            # Absent it, the resolution finds nothing and non-self scalar binding is dead: no entity
            # candidates, so every non-self subject abstains. The benchmark cannot see this because it
            # ingests as source='user'.
            #
            # Two sources for the id, and the gate keeps its veto over the one it owns:
            #  - gated (user/manual): only on a GRANT. A denial means the cited evidence did NOT
            #    support the claim, so drawing the edge would assert the foundation the gate just
            #    refused, and `scalar_view_has_user_foundation` would read it as a real user admission.
            #  - ungated (any other source): no user-tier claim was made, so there is nothing to
            #    refuse and nothing to forge -- the tier is already agent, and this edge cannot raise
            #    it. The caller-supplied id is taken at face value; `link_episode_admission` is
            #    MATCH-only on both endpoints, so an id naming nothing draws nothing.
            #
            # Never block the ingest on it -- the episode is already durable and a missing provenance
            # edge must not fail the write.
            evidence_projection_uuid: str | None = None
            if verdict is not None:
                # On a denial, an agent_quoted turn from this call may still draw a provenance-only
                # edge: foundation queries exclude agent_quoted evidence, so it cannot read as a
                # user admission, and scalar binding needs the edge to reach this memory.
                admitted_on_uuid = (
                    verdict.turn_evidence_uuid if verdict.granted else agent_quoted_turn_id
                )
                # Granted-verdict case: the edge records WHY the elevated tier was granted, so its
                # loss is an auditability gap an operator must be able to see.
                admission_is_load_bearing = verdict.granted
            else:
                # Caller-supplied case, extended to include an agent_quoted turn recorded from
                # `user_statement` this call. Provenance only, the tier was already agent and does
                # not depend on this edge, so a failure stays non-fatal and quiet. A
                # caller-supplied turn_evidence_uuid wins over the agent-quoted id; neither can
                # raise the tier because the gate never sees either one on this branch.
                admitted_on_uuid = (turn_evidence_uuid or "").strip() or agent_quoted_turn_id
                admission_is_load_bearing = False
            if admitted_on_uuid:
                linked = False
                try:
                    linked = bool(self.graph_adapter.link_episode_admission(
                        episode_uuid=episode_uuid,
                        turn_evidence_uuid=admitted_on_uuid,
                        # Scoped, and it was NOT before. `link_episode_admission` filters its two
                        # MATCHes only when a namespace is supplied -- None deliberately means
                        # "do not filter" -- so omitting it here let a non-user source draw
                        # `episode in A -[:ADMITTED_ON]-> TurnEvidence in B`, from a caller-supplied
                        # id taken at face value. CF-225 scoped the QUERY; this is the call site
                        # that was still passing None into it.
                        #
                        # `stamped_namespace` matches the projection call below, which already
                        # passed it: one normalisation, so the edge and the projection cannot
                        # disagree about which silo this write belongs to.
                        namespace=stamped_namespace(namespace),
                    ))
                except Exception as exc:  # noqa: BLE001 -- a failed link must not trigger a duplicate episode
                    if admission_is_load_bearing:
                        logger.warning(
                            "Failed to link episode=%s to turn evidence=%s; episode remains at its "
                            "granted tier with no supporting provenance edge (audit gap, not a transient, %s)",
                            episode_uuid, admitted_on_uuid, type(exc).__name__,
                        )
                    else:
                        logger.debug(
                            "Failed to link episode=%s to turn evidence=%s; provenance edge missing "
                            "(non-fatal, %s)",
                            episode_uuid, admitted_on_uuid, type(exc).__name__,
                        )

                # Evidence projection (best-effort): also enrich the TURN's verbatim text, so entities
                # exist in the user's own vocabulary rather than only in this memory's paraphrase of
                # it. Without it a scalar assertion extracted from "I have 25 postcards" has to bind
                # against entities extracted from whatever the agent wrote instead, and the two
                # vocabularies need not agree. Idempotent on the turn, and fail-closed on declarant --
                # see EpisodeLifecycleRepository.create_evidence_projection.
                #
                # Strictly additive, like the edge above: the memory is already durable, so a failed
                # projection must not fail the write.
                #
                # Never for store-only: the projection is an extraction of the same text, which is
                # exactly what store-only declines.
                #
                # Never after a failed link (False return or exception): a projection for a turn no
                # memory references, or one in another silo, is exactly the enrichment the link
                # refused. Recovery of an already-created PENDING projection is shared with the REST
                # route, and the queue uuid is enqueued by the caller after this returns.
                if linked and not store_only:
                    try:
                        evidence_projection_uuid = project_admitted_turn(
                            self.graph_adapter,
                            turn_evidence_uuid=admitted_on_uuid,
                            session_id=session.session_id,
                            user_id=session.user_id,
                            namespace=stamped_namespace(namespace),
                        ).queue_uuid
                    except Exception as exc:  # noqa: BLE001 -- projection is best effort after the write
                        logger.debug(
                            "Failed to project turn evidence=%s; entities will come only from "
                            "the memory text (non-fatal, %s)",
                            admitted_on_uuid, type(exc).__name__,
                        )

            # Audit trail (best-effort): only DOWNGRADES/DENIALS carry signal and are recorded.
            # A routine grant (granted=True, effective_source==requested_source) previously wrote one
            # "Admission granted: <client> claimed user" node PER user turn — high-volume spam; those
            # now log at debug only. And the kept audits go to the dedicated telemetry silo
            # "agent-status" (same namespace as verifier-sync config registers), NOT the user's
            # namespace — admission telemetry must never pollute user memory or compete for
            # scalar-perception extraction budget. Never block on the audit write.
            if verdict is not None and not verdict.granted:
                try:
                    self.graph_adapter.record_admission_audit(
                        subject=session.user_id or session.session_id,
                        namespace="agent-status",  # telemetry silo, not the user namespace
                        requested_source=source,
                        effective_source=verdict.effective_source,
                        granted=verdict.granted,
                        turn_evidence_uuid=verdict.turn_evidence_uuid,
                        reason=verdict.reason,
                    )
                except CopyFenced as fenced:  # an erase lists the telemetry silo
                    logger.info(
                        "Admission audit refused for session=%s namespace=agent-status: %s",
                        session.session_id, fenced.reason,
                    )
                except Exception as exc:  # noqa: BLE001 -- a missing audit cannot undo a durable write
                    # WARNING, not DEBUG: a dropped denial is a gap in the audit trail (#604).
                    logger.warning(
                        "Failed to record admission audit for session=%s (reason=%s); "
                        "the audit record may be missing (non-fatal, %s)",
                        session.session_id, verdict.reason, type(exc).__name__,
                    )
            elif verdict is not None:
                # Routine grant (admitted exactly as requested): intentionally no audit node.
                logger.debug(
                    "Admission granted as requested (source=%s) for session=%s; routine grant, audit suppressed",
                    source, session.session_id,
                )
        except CopyFenced as fenced:
            raise self._fenced_write_error(fenced, copy_source, session.session_id) from None
        except (IdempotencyKeyConflict, ErasedWriteRefusedError):
            raise
        except Exception as exc:  # noqa: BLE001 -- return a sanitized failure for any driver
            logger.error("Episode queue failed (%s)", type(exc).__name__)
            return IngestResult(
                episode_id="",
                status=IngestStatus.FAILED,
                nodes_touched=0,
                edges_touched=0,
                error=f"the episode could not be recorded ({type(exc).__name__}); see the server log",
            )

        return episode_uuid, evidence_projection_uuid

    @staticmethod
    def _fenced_write_error(
        fenced: CopyFenced, copy_source: CopySource | None, session_id: str
    ) -> CopyFenced | ErasedWriteRefusedError:
        """What to raise for a refused admission (ADR 0028 decision 4).

        Candidate approval records the ``CopyFenced`` reason itself, so a copied write keeps it.
        """
        refusal = None if copy_source is not None else erased_write_refusal(fenced.reason)
        if refusal is None:
            return fenced
        logger.warning("memory write refused for session=%s reason=%s", session_id, refusal.reason)
        return refusal

    @staticmethod
    def _lookup_failed_result(exc: Exception) -> IngestResult:
        """FAILED for a driver error in an ingest-key read; call it from the ``except`` block."""
        logger.error("Idempotency lookup failed (%s)", type(exc).__name__)
        return IngestResult(
            episode_id="",
            status=IngestStatus.FAILED,
            nodes_touched=0,
            edges_touched=0,
            error=f"the episode could not be recorded ({type(exc).__name__}); see the server log",
        )

    @staticmethod
    def _idempotent_replay_result(existing: dict, digest: str | None) -> IngestResult:
        """Replay result for an existing anchor; a different request digest is a conflict."""

        if existing.get("ingest_request_sha256") != digest:
            raise IdempotencyKeyConflict(IDEMPOTENCY_CONFLICT_MESSAGE)
        # A verbatim-skipped client is READY before the projection that extracts it is.
        state = (effective_processing_row(existing) or existing).get("processing_state")
        return IngestResult(
            episode_id=str(existing.get("uuid") or ""),
            status=IngestStatus.QUEUED,
            nodes_touched=0,
            edges_touched=0,
            idempotent_replay=True,
            processing_state=str(getattr(state, "value", state)) if state is not None else None,
        )

    async def wait_for_episode_processing(
        self,
        episode_uuid: str,
        *,
        timeout_s: float,
        poll_interval_s: float = 0.1,
    ) -> dict[str, object] | None:
        """Wait briefly for one episode anchor to leave PENDING/ENRICHING."""

        deadline = perf_counter() + max(0.0, timeout_s)
        while perf_counter() < deadline:
            # A verbatim-skipped client is READY before the projection that extracts it is.
            row = effective_processing_row(
                await asyncio.to_thread(self.graph_adapter.fetch_episode_processing, episode_uuid))
            if row is None:
                return None
            # ProcessingState was a (str, Enum) mixin, whose str(ProcessingState.READY) was
            # the qualified repr "ProcessingState.READY", not the value "READY" -- so
            # wrapping in str() here (as this used to) made the membership check below
            # never match, and this method would always poll for the full timeout_s
            # regardless of the row's actual state. Compare the raw value directly:
            # this matches whether the row holds the enum member itself or a plain
            # string "READY"/"FAILED" (e.g. round-tripped through a real Neo4j driver),
            # since StrEnum members compare equal to their string value either way.
            if row.get("processing_state") in (ProcessingState.READY, ProcessingState.FAILED):
                return row
            await asyncio.sleep(poll_interval_s)
        return effective_processing_row(
            await asyncio.to_thread(self.graph_adapter.fetch_episode_processing, episode_uuid))


    @staticmethod
    def _pending_recovery_result(episode_uuid: str) -> IngestResult:
        return IngestResult(
            episode_id=episode_uuid,
            status=IngestStatus.QUEUED,
            nodes_touched=1,
            edges_touched=0,
            processing_state="PENDING",
            warning="Memory saved. Enrichment is pending queue recovery. Do not resubmit.",
        )

    async def ingest_episode(
        self,
        episode: str,
        session: MemorySession,
        source: str,
        namespace: str | None = None,
        role: str | None = None,
    ) -> IngestResult:
        """Ingest an episode through Graphiti using a session-aware async interface.

        ``role`` is the declared speaker, as on ``queue_episode_for_enrichment``.

        PART 3: Unified queue-backed path. This method now delegates to the background
        enrichment pipeline for consistency with the queued path. Synchronous callers
        keep their semantics — READY within the wait returns INGESTED with real counts;
        timeout returns QUEUED (honest); FAILED returns FAILED.

        The old inline Graphiti extraction body (which had no revision records, no
        correlation, no structural anchoring, no fact repair, no rehydration) is deleted
        in favor of the unified queue path that includes all these steps.
        """

        if not self._enrichment_enabled:
            logger.warning(
                "Direct episode ingest requested while enrichment is disabled: %s",
                self._enrichment_disabled_reason or "enrichment_disabled",
            )
            return IngestResult(
                episode_id="",
                status=IngestStatus.FAILED,
                nodes_touched=0,
                edges_touched=0,
                error=f"enrichment is disabled ({self._enrichment_disabled_reason or 'enrichment_disabled'})",
            )

        try:
            # Queue the episode for background enrichment (durably records it first)
            role_kwargs = {"role": role} if role is not None else {}
            queue_result = await self.queue_episode_for_enrichment(
                episode=episode,
                session=session,
                source=source,
                namespace=namespace,
                **role_kwargs,
            )
            if queue_result.status != IngestStatus.QUEUED:
                # Queueing failed (likely preflight rejection)
                return queue_result

            episode_uuid = queue_result.episode_id

            # Wait for processing with bounded timeout (60s)
            processing_row = await self.wait_for_episode_processing(
                episode_uuid=episode_uuid,
                timeout_s=60.0,
            )

            if processing_row is None:
                # Episode not found in graph
                return IngestResult(
                    episode_id=episode_uuid,
                    status=IngestStatus.FAILED,
                    nodes_touched=0,
                    edges_touched=0,
                    error="the queued episode was not found while waiting for enrichment",
                )

            # Same fix as wait_for_episode_processing above: ProcessingState was a
            # (str, Enum) mixin, and str(ProcessingState.READY) gave the qualified
            # repr "ProcessingState.READY", not the value "READY" -- so comparing that
            # wrapped string against the enum members below could never match, and
            # ingest_episode always fell through to reporting QUEUED even when the
            # episode had actually completed (READY) or failed (FAILED) within the
            # timeout window. Compare the raw value directly.
            processing_state = processing_row.get("processing_state")

            if processing_state == ProcessingState.READY:
                # Enrichment completed within timeout
                return IngestResult(
                    episode_id=episode_uuid,
                    status=IngestStatus.INGESTED,
                    nodes_touched=int(processing_row.get("enriched_nodes_touched", 0) or 0),
                    edges_touched=int(processing_row.get("enriched_edges_touched", 0) or 0),
                )
            elif processing_state == ProcessingState.FAILED:
                # Enrichment failed
                return IngestResult(
                    episode_id=episode_uuid,
                    status=IngestStatus.FAILED,
                    nodes_touched=0,
                    edges_touched=0,
                    error="enrichment failed; get_enrichment_status shows why",
                )
            else:
                # Still PENDING/ENRICHING after timeout — return QUEUED (honest)
                return IngestResult(
                    episode_id=episode_uuid,
                    status=IngestStatus.QUEUED,
                    nodes_touched=0,
                    edges_touched=0,
                    warning=queue_result.warning if processing_state == ProcessingState.PENDING else None,
                )

        except ErasedWriteRefusedError:
            raise
        except Exception as exc:  # noqa: BLE001 -- return a sanitized failure to the caller
            logger.error("Episode ingest failed (%s)", type(exc).__name__)
            return IngestResult(
                episode_id="",
                status=IngestStatus.FAILED,
                nodes_touched=0,
                edges_touched=0,
                error=f"the episode could not be ingested ({type(exc).__name__}); see the server log",
            )

    def flag_memory(self, node_id: str) -> bool:
        """Record the explicit v1 user retention override for a memory node."""

        return self.graph_adapter.flag_memory(node_id)

    def unflag_memory(self, node_id: str) -> bool:
        """Remove the explicit user retention override from a memory node."""

        return self.graph_adapter.unflag_memory(node_id)

    def delete_memory(self, node_id: str) -> bool:
        """Delete a memory node and all its relationships from the graph."""

        return self.graph_adapter.delete_memory(node_id)
