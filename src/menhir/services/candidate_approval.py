"""The structured-candidate approval saga, service side (specs ``spec-e3c1.md``, ``spec-e3c2.md``).

``CandidateService.approve`` hands a structured candidate to :func:`approve_structured_candidate`.
The candidate node is the saga's only owner: every transition is a compare-and-set on
``approval_state`` + ``approval_token`` in the repository, and every step here is idempotent, so
any caller may resume an ``ingesting`` or ``binding`` candidate.

Two forms name the subject:

* ``entity_uuid``: ``pending|failed -> binding -> done|failed`` (E3c-1).
* ``mention`` + ``kind``: ``pending|failed -> ingesting -> binding -> done|failed`` (E3c-2). The
  ``ingesting`` step enqueues one evidence episode holding the approved quotes, waits for
  enrichment, and binds the unique entity that episode mentions. Then the E3c-1 write runs, with
  the evidence episode (and its twin) as extra fence sources so an erase of it refuses the copy.

EVERY graph or scalar-state call below runs through ``asyncio.to_thread``: the fenced write takes
the erasure fence lock, which must never be taken on the event-loop thread
(``FENCE_LOCK_ON_EVENT_LOOP``). The ingest call is async and does its own thread hop
(``IngestIntakeMixin.queue_episode_for_enrichment`` runs ``_record_episode_for_enrichment`` through
``asyncio.to_thread``), so it is awaited directly.

The projection step reaches ``rebuild_scalar_projections`` through the adapter's
``scalar_state_service()`` (the factory every fold path uses), so ``CandidateService`` needs no new
collaborator.
"""

from __future__ import annotations

import asyncio
import logging
import uuid as uuidlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from menhir.domain.candidate_write import build_candidate_write, evidence_text_for
from menhir.domain.erasure import only_saved_queries_unchecked
from menhir.domain.ingest import CopySource, episode_ingest_key
from menhir.domain.mention_subject import match_mention_subject
from menhir.domain.namespace import normalize_namespace
from menhir.domain.session import MemorySession, new_session
from menhir.domain.structured_candidate import StructuredCandidate, parse_structured_candidate
from menhir.infrastructure.candidate_approval_repository import MENTION_LIMIT
from menhir.infrastructure.graph_backend import is_transient_graph_error
from menhir.infrastructure.publish_fence import CopyFenced

if TYPE_CHECKING:
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter as ApprovalAdapter
    from menhir.services.erasure_coordinator import ErasureCoordinator
    from menhir.services.ingest_service import IngestService as IngestQueue

logger = logging.getLogger(__name__)

#: R4.5: an ``ingesting`` candidate whose evidence episode is still not READY after this is failed.
EPISODE_TIMEOUT = timedelta(hours=24)
_EVIDENCE_SOURCE = "candidate-approval"


def _outcome(status: str, uuid: str, **extra: object) -> dict[str, Any]:
    return {"status": status, "uuid": uuid, **extra}


def _in_progress(uuid: str, phase: str) -> dict[str, Any]:
    return _outcome("approval_in_progress", uuid, phase=phase)


def _claim_allowed_from(resume_only: bool) -> tuple[str, ...]:
    """The states a claim may start from: the scheduler (``resume_only``) claims nothing."""
    return () if resume_only else ("pending", "failed")


def _skipped(uuid: str) -> dict[str, Any]:
    """The scheduler's answer for a candidate that is not resumable (pending/failed)."""
    return _outcome("skipped", uuid, reason="not_resumable")


def ingest_available(ingest_service: IngestQueue | None) -> bool:
    """True when evidence episodes can be enqueued: a service whose enrichment worker is enabled.

    The same check ``IngestQueueMixin.enqueue_pending_episode`` (services/ingest_queue.py) makes
    on ``_enrichment_enabled``, read through the public ``enrichment_enabled()`` accessor.
    """
    if ingest_service is None:
        return False
    enabled = getattr(ingest_service, "enrichment_enabled", None)
    return bool(callable(enabled) and enabled())


def episode_enqueue_args(
    uuid: str,
    structured: StructuredCandidate,
    *,
    namespace: str | None,
    attempts: int,
    started_at: datetime,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    """The ``queue_episode_for_enrichment`` arguments of one approval attempt (pure, R4.2).

    Everything that feeds the idempotency digest is a function of ``uuid``, the structured payload
    and the attempt number, so two builds are equal and a retry of one attempt is an idempotent
    replay. Every other argument stays at the ingest default.
    """
    session: MemorySession = new_session(
        _EVIDENCE_SOURCE, session_id=f"candidate:{uuid}", started_at=started_at
    )
    return (
        (evidence_text_for(structured), session, _EVIDENCE_SOURCE),
        {
            "namespace": namespace,
            "idempotency_key": f"{_EVIDENCE_SOURCE}:{uuid}:{attempts}",
        },
    )


def _parse_instant(raw: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def _project(
    adapter: ApprovalAdapter, subject_uuid: str, ids: list[str], *, namespace: str | None
) -> None:
    """Rebuild the subject's scalar projections, clearing ``projection_pending`` only if complete.

    ``rebuild_scalar_projections`` rebuilds the state View and, when the adapter's history flag is
    on, the history Views; only an explicitly ``complete`` result marks ``ids``. Best-effort: the
    rows are already committed with ``projection_pending=true``, so a failure or an incomplete
    rebuild is logged and left for ``repair_pending_bindings`` or the next re-approve.
    """
    if not ids:
        return
    try:
        service = await asyncio.to_thread(adapter.scalar_state_service)
        result = await asyncio.to_thread(
            service.rebuild_scalar_projections, subject_uuid, namespace=namespace,
            history_enabled=bool(adapter.scalar_history_enabled),
        )
        if not isinstance(result, dict) or result.get("complete") is not True:
            logger.warning(
                "Scalar projection incomplete after candidate approval subject=%s", subject_uuid,
            )
            return
        await asyncio.to_thread(adapter.mark_projection_complete, ids)
    except CopyFenced as exc:  # an erase is running: the rows stay marked pending
        logger.info(
            "Scalar projection refused after candidate approval subject=%s namespace=%s: %s",
            subject_uuid, normalize_namespace(namespace), exc.reason,
        )
    except Exception:  # best-effort: the rows are durable and still marked pending
        logger.warning(
            "Scalar projection failed after candidate approval subject=%s", subject_uuid,
            exc_info=True,
        )


async def _already_approved(
    adapter: ApprovalAdapter, uuid: str, subject_uuid: str | None, *, namespace: str | None
) -> dict[str, Any]:
    """``done``: idempotent success, plus the projection recovery for still-pending rows (S6)."""
    try:
        pending = await asyncio.to_thread(
            adapter.pending_candidate_assertion_ids, uuid=uuid, namespace=namespace
        )
    except Exception:
        logger.warning("Pending-projection lookup failed for candidate=%s", uuid, exc_info=True)
        pending = []
    if subject_uuid:
        await _project(adapter, subject_uuid, list(pending or []), namespace=namespace)
    return _outcome("already_approved", uuid)


async def approve_structured_candidate(
    adapter: ApprovalAdapter,
    uuid: str,
    state: dict[str, Any],
    *,
    namespace: str | None,
    evidence_tier: str,
    ingest_service: IngestQueue | None = None,
    resume_only: bool = False,
) -> dict[str, Any]:
    """Run the approval state machine for one structured candidate; ``state`` is its approval read.

    ``resume_only`` (the scheduler) never claims; pending/failed answers skipped without a write;
    only ingesting/binding advance under their stored token.
    """
    structured = state.get("structured") or {}
    # Every call after the first read runs in the CANDIDATE's own namespace, not the caller's
    # (which may be None = no filter, while the write/fence helpers would normalise it to 'default').
    stored_ns = state.get("namespace")
    data_ns: str | None = str(stored_ns) if stored_ns else namespace
    namespace = data_ns

    subject_uuid = structured.get("entity_uuid")
    if not subject_uuid:
        return await _approve_mention(
            adapter, uuid, state, structured,
            namespace=namespace, evidence_tier=evidence_tier, ingest_service=ingest_service,
            resume_only=resume_only,
        )
    subject_uuid = str(subject_uuid)

    current = state.get("approval_state") or "pending"
    if current == "done":
        return await _already_approved(adapter, uuid, subject_uuid, namespace=namespace)

    if current in ("pending", "failed"):
        claimed = await asyncio.to_thread(
            adapter.claim_candidate_approval,
            uuid=uuid,
            namespace=namespace,
            subject_uuid=subject_uuid,
            token=str(uuidlib.uuid4()),
            tier=evidence_tier,
            started_at=datetime.now(UTC).isoformat(),
            allowed_from=_claim_allowed_from(resume_only),
        )
        if claimed is None:
            return await _lost_claim_outcome(
                adapter, uuid, subject_uuid, namespace, resume_only
            )
        state = {**state, **claimed}
    elif current != "binding":
        return _in_progress(uuid, current)
    return await _write_phase(
        adapter, uuid, state, structured, subject_uuid, namespace=namespace, extra_sources=()
    )


async def _lost_claim_outcome(
    adapter: ApprovalAdapter,
    uuid: str,
    subject_uuid: str,
    namespace: str | None,
    resume_only: bool,
) -> dict[str, Any]:
    """The claim matched nothing: reread and answer from the stored state."""
    latest = await asyncio.to_thread(
        adapter.read_candidate_approval, uuid=uuid, namespace=namespace
    )
    if latest is None:
        return _outcome("not_found", uuid)
    latest_state = latest.get("approval_state") or "pending"
    if latest_state == "done":
        return await _already_approved(adapter, uuid, subject_uuid, namespace=namespace)
    if latest_state in ("ingesting", "binding", "rejecting"):
        return _in_progress(uuid, latest_state)
    if resume_only and latest_state in ("pending", "failed"):
        return _skipped(uuid)
    # Still pending/failed: the subject is missing or not an ordinary entity. The claim
    # never happened, so the state is left alone.
    return _outcome("failed", uuid, reason="subject_unavailable")


async def _claim_lost_outcome(
    adapter: ApprovalAdapter,
    uuid: str,
    *,
    namespace: str | None,
    resume_only: bool,
) -> dict[str, Any]:
    """The ingest claim matched nothing: reread and answer from the stored state."""
    latest = await asyncio.to_thread(
        adapter.read_candidate_approval, uuid=uuid, namespace=namespace
    )
    if latest is None:
        return _outcome("not_found", uuid)
    latest_state = latest.get("approval_state") or "pending"
    if latest_state == "done":
        return await _already_approved(
            adapter, uuid, latest.get("approval_subject_uuid"), namespace=namespace
        )
    if latest_state in ("ingesting", "binding", "rejecting"):
        return _in_progress(uuid, latest_state)
    if resume_only and latest_state in ("pending", "failed"):
        return _skipped(uuid)
    return _outcome("failed", uuid, reason="claim_failed")


async def _write_phase(
    adapter: ApprovalAdapter,
    uuid: str,
    state: dict[str, Any],
    structured: dict[str, Any],
    fallback_subject: str,
    *,
    namespace: str | None,
    extra_sources: tuple[str, ...],
) -> dict[str, Any]:
    """The E3c-1 binding path: build the write from the STORED fields and run the fenced write."""

    # The write is built from the STORED fields only (never this call's tier or clock).
    token = str(state.get("approval_token") or "")
    stored_tier = str(state.get("approval_tier") or "agent")
    started_at = str(state.get("approval_started_at") or "")
    epoch = state.get("approval_erasure_epoch")
    stored_subject = str(state.get("approval_subject_uuid") or fallback_subject)

    async def fail(code: str) -> dict[str, Any]:
        await asyncio.to_thread(
            adapter.fail_candidate_approval, uuid=uuid, namespace=namespace, token=token, code=code
        )
        return _outcome("failed", uuid, reason=code)

    profile = await asyncio.to_thread(
        adapter.fetch_profile_entity, node_uuid=stored_subject, namespace=namespace
    )
    if profile is None:
        return await fail("subject_unavailable")
    try:
        write = build_candidate_write(
            candidate_uuid=uuid,
            namespace=namespace,
            structured=parse_structured_candidate(structured),
            subject_uuid=stored_subject,
            subject_display=str(profile.get("name") or ""),
            tier=stored_tier,
            fallback_valid_at=started_at,
            learned_at=started_at,
        )
    except ValueError:
        logger.warning("Stored structured candidate %s is invalid", uuid, exc_info=True)
        return await fail("invalid_candidate")

    write_kwargs: dict[str, Any] = {}
    if extra_sources:
        write_kwargs["extra_source_uuids"] = list(extra_sources)
    try:
        result = await asyncio.to_thread(
            adapter.write_approved_candidate,
            candidate_uuid=uuid,
            approval_token=token,
            namespace=namespace,
            subject_uuid=stored_subject,
            write=write,
            read_epoch=epoch,
            **write_kwargs,
        )
    except Exception as exc:
        if is_transient_graph_error(exc):
            raise  # still 'binding' under this token: the scheduler resumes it
        # The same rows would fail the same way on every resume, so the claim must not stay open.
        logger.exception("Approved candidate %s could not be written", uuid)
        return await _write_not_written_outcome(
            adapter, uuid, stored_subject, token, namespace=namespace, fail=fail,
            code="write_failed",
        )
    status = result.get("status")
    if status == "written":
        ids = [str(value) for value in result.get("assertion_ids") or []]
        await _project(adapter, stored_subject, ids, namespace=namespace)
        return _outcome("approved", uuid, subject_uuid=stored_subject, assertion_ids=ids)
    if status == "fenced":
        return await fail(f"fenced:{result.get('reason')}")
    return await _write_not_written_outcome(
        adapter, uuid, stored_subject, token, namespace=namespace, fail=fail
    )


async def _write_not_written_outcome(
    adapter: ApprovalAdapter,
    uuid: str,
    stored_subject: str,
    token: str,
    *,
    namespace: str | None,
    fail: Callable[[str], Awaitable[dict[str, Any]]],
    code: str = "subject_unavailable",
) -> dict[str, Any]:
    """Nothing was written: answer from the node itself, failing this claim with ``code``."""
    latest = await asyncio.to_thread(
        adapter.read_candidate_approval, uuid=uuid, namespace=namespace
    )
    if latest is None:
        return _outcome("not_found", uuid)
    latest_state = latest.get("approval_state") or "pending"
    if latest_state == "done":
        return await _already_approved(adapter, uuid, stored_subject, namespace=namespace)
    if latest_state == "binding" and latest.get("approval_token") == token:
        return await fail(code)
    return _in_progress(uuid, latest_state)


# ----------------------------------------------------------------------------- mention form


def _terminally_failed(proc: dict[str, Any]) -> bool:
    """FAILED with the retry park of the CURRENT failure marked terminal or exhausted."""
    if str(proc.get("processing_state") or "") != "FAILED":
        return False
    if proc.get("retry_parked_reason") not in ("terminal", "exhausted"):
        return False
    parked_for = proc.get("retry_parked_for")
    return parked_for is not None and str(parked_for) == str(proc.get("failed_at"))


def _episode_unusable(proc: dict[str, Any] | None) -> bool:
    """Missing, erased/marked, or terminally failed (spec step 3 / R4.2)."""
    return proc is None or bool(proc.get("erased_or_marked")) or _terminally_failed(proc)


def _episode_sources(episode_uuid: str, proc: dict[str, Any] | None) -> tuple[str, ...]:
    twin = (proc or {}).get("resolved_episode_uuid")
    return (episode_uuid, str(twin)) if twin else (episode_uuid,)


async def _claim_mention(
    adapter: ApprovalAdapter,
    uuid: str,
    state: dict[str, Any],
    *,
    namespace: str | None,
    evidence_tier: str,
    ingest_service: IngestQueue | None,
    resume_only: bool,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Claim a ``pending``/``failed`` candidate for ingest.

    Returns ``(claimed state, None)``, or ``(state, outcome)`` when the caller must answer with
    ``outcome``.
    """
    # Availability BEFORE the claim, so an unavailable ingest leaves the state untouched.
    if not resume_only and not ingest_available(ingest_service):
        return state, _outcome("unsupported", uuid, reason="ingest_unavailable")
    # R4.2: the claim keeps a stored episode only while it is usable, and clears it otherwise.
    keep = str(state.get("approval_episode_uuid") or "") or None
    if keep and not resume_only:
        stored = await asyncio.to_thread(adapter.fetch_episode_processing, keep)
        if _episode_unusable(stored):
            keep = None
    claimed = await asyncio.to_thread(
        adapter.claim_candidate_ingest,
        uuid=uuid,
        namespace=namespace,
        token=str(uuidlib.uuid4()),
        tier=evidence_tier,
        started_at=datetime.now(UTC).isoformat(),
        allowed_from=_claim_allowed_from(resume_only),
        keep_episode_uuid=keep,
    )
    if claimed is None:
        return state, await _claim_lost_outcome(
            adapter, uuid, namespace=namespace, resume_only=resume_only
        )
    return {**state, **claimed}, None


async def _approve_mention(
    adapter: ApprovalAdapter,
    uuid: str,
    state: dict[str, Any],
    structured: dict[str, Any],
    *,
    namespace: str | None,
    evidence_tier: str,
    ingest_service: IngestQueue | None,
    resume_only: bool = False,
) -> dict[str, Any]:
    """The mention-form flow: claim-ingest, evidence episode, advance, bind, write.

    ``resume_only`` (the scheduler) never claims: the claim is asked with an empty allowed-from
    set, so a ``pending``/``failed`` candidate answers ``skipped`` untouched.
    """

    current = state.get("approval_state") or "pending"
    if current == "done":
        return await _already_approved(
            adapter, uuid, state.get("approval_subject_uuid"), namespace=namespace
        )
    if current == "rejecting":
        return _in_progress(uuid, "rejecting")

    if current in ("pending", "failed"):
        state, outcome = await _claim_mention(
            adapter, uuid, state, namespace=namespace, evidence_tier=evidence_tier,
            ingest_service=ingest_service, resume_only=resume_only,
        )
        if outcome is not None:
            return outcome
        current = "ingesting"

    if current == "binding":
        episode = state.get("approval_episode_uuid")
        proc = None
        if episode:
            proc = await asyncio.to_thread(adapter.fetch_episode_processing, str(episode))
        sources = _episode_sources(str(episode), proc) if episode else ()
        return await _write_phase(
            adapter, uuid, state, structured, "", namespace=namespace, extra_sources=sources
        )
    if current != "ingesting":
        return _in_progress(uuid, current)
    return await _advance(
        adapter, uuid, state, structured,
        namespace=namespace, ingest_service=ingest_service,
    )


async def _fail_candidate(
    adapter: ApprovalAdapter,
    uuid: str,
    token: str,
    code: str,
    *,
    namespace: str | None,
) -> dict[str, Any]:
    """Fail the candidate with ``code`` and report it."""
    await asyncio.to_thread(
        adapter.fail_candidate_approval, uuid=uuid, namespace=namespace, token=token, code=code
    )
    return _outcome("failed", uuid, reason=code)


def _episode_timed_out(state: dict[str, Any]) -> bool:
    """True when the episode step has run past ``EPISODE_TIMEOUT`` (R4.5)."""
    started = _parse_instant(state.get("approval_started_at"))
    return started is not None and datetime.now(UTC) - started > EPISODE_TIMEOUT


def _attempt_key(uuid: str, state: dict[str, Any]) -> str:
    """The idempotency key of the evidence episode of the claim in ``state``."""
    return f"{_EVIDENCE_SOURCE}:{uuid}:{int(state.get('approval_attempts') or 0)}"


async def _find_attempt_episode(
    adapter: ApprovalAdapter, uuid: str, state: dict[str, Any], *, namespace: str | None
) -> str | None:
    """The episode this attempt already committed, if any, whatever its enqueue reported.

    A lookup error propagates: the claim stays ``ingesting`` and is resumed, because failing it
    here could leave an episode no reject can find.
    """
    row = await asyncio.to_thread(
        adapter.find_episode_by_ingest_key,
        episode_ingest_key(_attempt_key(uuid, state), normalize_namespace(namespace)),
    )
    return str(row["uuid"]) if row and row.get("uuid") else None


async def _enqueue_episode(
    adapter: ApprovalAdapter,
    uuid: str,
    state: dict[str, Any],
    parsed: StructuredCandidate,
    token: str,
    *,
    namespace: str | None,
    ingest_service: IngestQueue,
) -> tuple[str | None, dict[str, Any] | None]:
    """Enqueue one evidence episode and store it on the candidate.

    Returns ``(episode_uuid, None)`` on success, or ``(None, outcome)`` when the step must answer
    with ``outcome`` instead of advancing.
    """
    started = _parse_instant(state.get("approval_started_at")) or datetime.now(UTC)
    args, kwargs = episode_enqueue_args(
        uuid, parsed, namespace=namespace,
        attempts=int(state.get("approval_attempts") or 0), started_at=started,
    )
    # The episode text is copied out of the candidate, so it is written under the erasure copy
    # fence, against the epoch the ingest claim read.
    copy_source = CopySource(
        erasure_epoch=int(state.get("approval_erasure_epoch") or 0), source_uuids=(uuid,)
    )
    episode_uuid: str | None = None
    try:
        result = await ingest_service.queue_episode_for_enrichment(
            *args, **kwargs, copy_source=copy_source
        )
        status = getattr(result, "status", None)
        if str(getattr(status, "value", status)).lower() != "failed":
            episode_uuid = str(getattr(result, "episode_id", None) or "") or None
    except CopyFenced as fenced:
        return None, await _fail_candidate(
            adapter, uuid, token, f"fenced:{fenced.reason}", namespace=namespace
        )
    except Exception:
        logger.warning("Evidence episode enqueue failed for candidate=%s", uuid, exc_info=True)
    if episode_uuid is None:
        # A failed enqueue may still have committed the episode.
        episode_uuid = await _find_attempt_episode(adapter, uuid, state, namespace=namespace)
    if episode_uuid is None:
        return None, await _fail_candidate(
            adapter, uuid, token, "episode_enqueue_failed", namespace=namespace
        )
    stored = await asyncio.to_thread(
        adapter.set_candidate_episode,
        uuid=uuid, namespace=namespace, token=token, episode_uuid=episode_uuid,
    )
    if not stored:
        latest = await asyncio.to_thread(
            adapter.read_candidate_approval, uuid=uuid, namespace=namespace
        )
        if latest is None:
            return None, _outcome("not_found", uuid)
        return None, _in_progress(uuid, str(latest.get("approval_state") or "ingesting"))
    return episode_uuid, None


async def _ensure_episode(
    adapter: ApprovalAdapter,
    uuid: str,
    state: dict[str, Any],
    parsed: StructuredCandidate,
    token: str,
    *,
    namespace: str | None,
    ingest_service: IngestQueue | None,
) -> tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Ensure the candidate owns a usable evidence episode (spec step 2).

    Returns ``(episode_uuid, proc, outcome)``: ``outcome`` is set when the step must answer
    instead of advancing.
    """
    episode_uuid = str(state.get("approval_episode_uuid") or "") or None
    if episode_uuid is None:
        # Re-entrant episode step: also the replay of a crash between enqueue and the CAS (the key
        # carries the STORED attempts, so the replay returns the same episode).
        if not ingest_available(ingest_service):
            # A resume in a process without the enrichment worker: leave the claim for one that has
            # it, unless the episode step has already run out of time (R4.5).
            if _episode_timed_out(state):
                # Record an episode enqueued just before a crash, so a reject still erases it.
                found = await _find_attempt_episode(adapter, uuid, state, namespace=namespace)
                if found is not None:
                    await asyncio.to_thread(
                        adapter.set_candidate_episode,
                        uuid=uuid, namespace=namespace, token=token, episode_uuid=found,
                    )
                return None, None, await _fail_candidate(
                    adapter, uuid, token, "episode_timeout", namespace=namespace
                )
            return None, None, _in_progress(uuid, "ingesting")
        assert ingest_service is not None
        episode_uuid, outcome = await _enqueue_episode(
            adapter, uuid, state, parsed, token,
            namespace=namespace, ingest_service=ingest_service,
        )
        if outcome is not None:
            return None, None, outcome

    proc = await asyncio.to_thread(adapter.fetch_episode_processing, episode_uuid)
    if _episode_unusable(proc):
        return None, None, await _fail_candidate(
            adapter, uuid, token, "episode_failed", namespace=namespace
        )
    return episode_uuid, proc, None


async def _await_ready_episode(
    adapter: ApprovalAdapter,
    uuid: str,
    state: dict[str, Any],
    proc: dict[str, Any],
    token: str,
    *,
    namespace: str | None,
) -> dict[str, Any] | None:
    """``None`` when the episode is READY, else the timeout/in-progress answer (spec step 3)."""
    if str(proc.get("processing_state") or "") == "READY":
        return None
    if _episode_timed_out(state):
        return await _fail_candidate(
            adapter, uuid, token, "episode_timeout", namespace=namespace
        )
    return _in_progress(uuid, "ingesting")


async def _bind_subject(
    adapter: ApprovalAdapter,
    uuid: str,
    parsed: StructuredCandidate,
    token: str,
    *,
    namespace: str | None,
    episode_uuid: str,
) -> tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Fetch the episode's mention rows, match the subject and bind it (spec step 4).

    Returns ``(subject_uuid, bound, None)`` on success, or ``(None, None, outcome)`` when the step
    must answer with ``outcome`` instead.
    """
    rows = await asyncio.to_thread(
        adapter.fetch_mention_candidates, episode_uuid=episode_uuid, namespace=namespace
    )
    # B9 / F12: the read is capped at 200 rows, so a full page may hide a second match.
    if len(rows) >= MENTION_LIMIT:
        return None, None, await _fail_candidate(
            adapter, uuid, token, "subject_ambiguous", namespace=namespace
        )
    match = match_mention_subject(
        rows, mention=parsed.mention or "", kind=parsed.kind or "", relation=parsed.relation
    )
    if match.reason == "none":
        return None, None, await _fail_candidate(
            adapter, uuid, token, "subject_not_found", namespace=namespace
        )
    if match.reason == "ambiguous" or match.uuid is None:
        return None, None, await _fail_candidate(
            adapter, uuid, token, "subject_ambiguous", namespace=namespace
        )

    bound = await asyncio.to_thread(
        adapter.bind_candidate_subject,
        uuid=uuid, namespace=namespace, token=token, subject_uuid=match.uuid,
    )
    if bound is None:
        return None, None, await _bind_lost_outcome(
            adapter, uuid, token, namespace=namespace
        )
    return match.uuid, bound, None


async def _bind_lost_outcome(
    adapter: ApprovalAdapter, uuid: str, token: str, *, namespace: str | None
) -> dict[str, Any]:
    """The bind matched nothing: reread and answer from the stored state."""
    latest = await asyncio.to_thread(
        adapter.read_candidate_approval, uuid=uuid, namespace=namespace
    )
    if latest is None:
        return _outcome("not_found", uuid)
    latest_state = latest.get("approval_state") or "pending"
    if latest_state == "done":
        return await _already_approved(
            adapter, uuid, latest.get("approval_subject_uuid"), namespace=namespace
        )
    if latest_state == "ingesting" and latest.get("approval_token") == token:
        return await _fail_candidate(
            adapter, uuid, token, "subject_unavailable", namespace=namespace
        )
    return _in_progress(uuid, latest_state)


async def _advance(
    adapter: ApprovalAdapter,
    uuid: str,
    state: dict[str, Any],
    structured: dict[str, Any],
    *,
    namespace: str | None,
    ingest_service: IngestQueue | None,
) -> dict[str, Any]:
    """``ingesting``: ensure the evidence episode, then bind, fail or stay (spec steps 2-4)."""
    token = str(state.get("approval_token") or "")

    try:
        parsed = parse_structured_candidate(structured)
    except ValueError:
        logger.warning("Stored structured candidate %s is invalid", uuid, exc_info=True)
        return await _fail_candidate(
            adapter, uuid, token, "invalid_candidate", namespace=namespace
        )

    episode_uuid, proc, outcome = await _ensure_episode(
        adapter, uuid, state, parsed, token,
        namespace=namespace, ingest_service=ingest_service,
    )
    if outcome is not None:
        return outcome
    assert episode_uuid is not None and proc is not None

    waiting = await _await_ready_episode(
        adapter, uuid, state, proc, token, namespace=namespace
    )
    if waiting is not None:
        return waiting

    subject_uuid, bound, outcome = await _bind_subject(
        adapter, uuid, parsed, token, namespace=namespace, episode_uuid=episode_uuid
    )
    if outcome is not None:
        return outcome
    assert subject_uuid is not None and bound is not None

    state = {**state, **bound, "approval_episode_uuid": episode_uuid}
    return await _write_phase(
        adapter, uuid, state, structured, subject_uuid,
        namespace=namespace, extra_sources=_episode_sources(episode_uuid, proc),
    )


# ----------------------------------------------------------------------------- reject


async def _reject_reread(
    adapter: ApprovalAdapter, uuid: str, *, namespace: str | None
) -> dict[str, Any] | None:
    """Re-read the approval after a lost compare-and-set, to report where it actually is."""
    return await asyncio.to_thread(
        adapter.read_candidate_approval, uuid=uuid, namespace=namespace
    )


def _reject_lost_outcome(uuid: str, latest: dict[str, Any] | None) -> dict[str, Any]:
    """The answer for a reject step that lost its compare-and-set."""
    if latest is None:
        return _outcome("not_found", uuid)
    if latest.get("approval_state") == "done":
        return _outcome("already_approved", uuid)
    return _in_progress(uuid, latest.get("approval_state") or "pending")


def _reject_episodes(state: dict[str, Any]) -> list[str]:
    """The evidence episodes a reject must erase, in order and de-duplicated."""
    raw = state.get("approval_episode_uuids") or []
    episodes: list[str] = []
    for episode in raw:
        text = str(episode)
        if text and text not in episodes:
            episodes.append(text)
    if not episodes:
        scalar = state.get("approval_episode_uuid")
        if scalar:
            episodes.append(str(scalar))
    return episodes


async def reject_structured_candidate(
    adapter: ApprovalAdapter,
    uuid: str,
    state: dict[str, Any],
    *,
    namespace: str | None,
    erasure_coordinator: ErasureCoordinator,
) -> dict[str, Any] | None:
    """Spec R4.4: reject a candidate that owns one or more evidence episodes.

    Returns None when this flow does not apply (no stored episode, or a state it does not own), so
    the caller falls through to the plain reject. ``state`` is the approval read; the data
    namespace is the candidate's own, as everywhere after the first read.
    """
    from menhir.services.erasure_coordinator import DELETION_SUCCEEDED_REASONS, NOTHING_TO_ERASE

    stored_ns = state.get("namespace")
    data_ns: str | None = str(stored_ns) if stored_ns else namespace
    current = state.get("approval_state") or "pending"
    episodes = _reject_episodes(state)
    if current not in ("pending", "failed", "rejecting"):
        return None  # ingesting/binding/done are refused by the caller; nothing to erase here
    if not episodes and current != "rejecting":
        return None

    begun = await asyncio.to_thread(
        adapter.begin_candidate_reject, uuid=uuid, namespace=data_ns
    )
    if begun is None:
        return _reject_lost_outcome(
            uuid, await _reject_reread(adapter, uuid, namespace=data_ns)
        )
    state = {**state, **begun}
    own = begun.get("approval_reject_token")
    episodes = _reject_episodes(state)

    for episode in episodes:
        result = await asyncio.to_thread(
            erasure_coordinator.erase_memory,
            episode,
            caller_namespace=data_ns,
            include_owner=False,
        )
        outcome = result or {}
        reason = outcome.get("reason")
        finished = reason in DELETION_SUCCEEDED_REASONS or only_saved_queries_unchecked(outcome)
        # Nothing left to erase is what an earlier, interrupted reject leaves behind.
        if not finished and reason != NOTHING_TO_ERASE:
            code = f"reject_erase_failed:{reason}"
            aborted = await asyncio.to_thread(
                adapter.abort_candidate_reject,
                uuid=uuid,
                namespace=data_ns,
                code=code,
                token=own,
            )
            if not aborted:
                return _reject_lost_outcome(
                    uuid, await _reject_reread(adapter, uuid, namespace=data_ns)
                )
            return _outcome("failed", uuid, reason=code)

    rejected = await asyncio.to_thread(
        adapter.reject_candidate, uuid, namespace=data_ns, reject_token=own
    )
    if not rejected:
        return _reject_lost_outcome(
            uuid, await _reject_reread(adapter, uuid, namespace=data_ns)
        )
    return _outcome("rejected", uuid)
