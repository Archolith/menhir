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

The projection step reaches ``rebuild_scalar_state`` through ``graph_adapter.scalar_state_service()``
(the factory every fold path uses), so ``CandidateService`` needs no new collaborator.
"""

from __future__ import annotations

import asyncio
import logging
import uuid as uuidlib
from datetime import UTC, datetime, timedelta
from typing import Any

from menhir.domain.candidate_write import build_candidate_write, evidence_text_for
from menhir.domain.mention_subject import match_mention_subject
from menhir.domain.session import MemorySession, new_session
from menhir.domain.structured_candidate import StructuredCandidate, parse_structured_candidate

logger = logging.getLogger(__name__)

#: R4.5: an ``ingesting`` candidate whose evidence episode is still not READY after this is failed.
EPISODE_TIMEOUT = timedelta(hours=24)
_EVIDENCE_SOURCE = "candidate-approval"


def _outcome(status: str, uuid: str, **extra: Any) -> dict[str, Any]:
    return {"status": status, "uuid": uuid, **extra}


def _in_progress(uuid: str, phase: str) -> dict[str, Any]:
    return _outcome("approval_in_progress", uuid, phase=phase)


def ingest_available(ingest_service: Any) -> bool:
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


def _parse_instant(raw: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def _project(
    adapter: Any, subject_uuid: str, ids: list[str], *, namespace: str | None
) -> None:
    """Rebuild the subject's scalar state, then clear ``projection_pending`` on ``ids``.

    Best-effort: the rows are already committed with ``projection_pending=true``, so a failure
    here is logged and left for ``repair_pending_bindings`` or the next re-approve.
    """
    if not ids:
        return
    try:
        service = await asyncio.to_thread(adapter.scalar_state_service)
        await asyncio.to_thread(
            service.rebuild_scalar_state, subject_uuid, namespace=namespace
        )
        await asyncio.to_thread(adapter.mark_projection_complete, ids)
    except Exception:  # best-effort: the rows are durable and still marked pending
        logger.warning(
            "Scalar projection failed after candidate approval subject=%s", subject_uuid,
            exc_info=True,
        )


async def _already_approved(
    adapter: Any, uuid: str, subject_uuid: str | None, *, namespace: str | None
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
    adapter: Any,
    uuid: str,
    state: dict[str, Any],
    *,
    namespace: str | None,
    evidence_tier: str,
    ingest_service: Any = None,
) -> dict[str, Any]:
    """Run the approval state machine for one structured candidate; ``state`` is its approval read."""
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
        )
    subject_uuid = str(subject_uuid)

    async def reread() -> dict[str, Any] | None:
        return await asyncio.to_thread(
            adapter.read_candidate_approval, uuid=uuid, namespace=namespace
        )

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
        )
        if claimed is None:
            latest = await reread()
            if latest is None:
                return _outcome("not_found", uuid)
            latest_state = latest.get("approval_state") or "pending"
            if latest_state == "done":
                return await _already_approved(adapter, uuid, subject_uuid, namespace=namespace)
            if latest_state == "binding":
                return _outcome("approval_in_progress", uuid)
            # Still pending/failed: the subject is missing or not an ordinary entity. The claim
            # never happened, so the state is left alone.
            return _outcome("failed", uuid, reason="subject_unavailable")
        state = {**state, **claimed}
    elif current != "binding":
        return _outcome("approval_in_progress", uuid)

    return await _write_phase(
        adapter, uuid, state, structured, subject_uuid, namespace=namespace, extra_sources=()
    )


async def _write_phase(
    adapter: Any,
    uuid: str,
    state: dict[str, Any],
    structured: dict[str, Any],
    fallback_subject: str,
    *,
    namespace: str | None,
    extra_sources: tuple[str, ...],
) -> dict[str, Any]:
    """The E3c-1 binding path: build the write from the STORED fields and run the fenced write."""

    async def reread() -> dict[str, Any] | None:
        return await asyncio.to_thread(
            adapter.read_candidate_approval, uuid=uuid, namespace=namespace
        )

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
    status = result.get("status")
    if status == "written":
        ids = [str(value) for value in result.get("assertion_ids") or []]
        await _project(adapter, stored_subject, ids, namespace=namespace)
        return _outcome("approved", uuid, subject_uuid=stored_subject, assertion_ids=ids)
    if status == "fenced":
        return await fail(f"fenced:{result.get('reason')}")

    # not_written: find out why from the node itself.
    latest = await reread()
    if latest is None:
        return _outcome("not_found", uuid)
    latest_state = latest.get("approval_state") or "pending"
    if latest_state == "done":
        return await _already_approved(adapter, uuid, stored_subject, namespace=namespace)
    if latest_state == "binding" and latest.get("approval_token") == token:
        return await fail("subject_unavailable")
    return _outcome("approval_in_progress", uuid)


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


async def _approve_mention(
    adapter: Any,
    uuid: str,
    state: dict[str, Any],
    structured: dict[str, Any],
    *,
    namespace: str | None,
    evidence_tier: str,
    ingest_service: Any,
) -> dict[str, Any]:
    """The mention-form flow: claim-ingest, evidence episode, advance, bind, write."""

    async def reread() -> dict[str, Any] | None:
        return await asyncio.to_thread(
            adapter.read_candidate_approval, uuid=uuid, namespace=namespace
        )

    current = state.get("approval_state") or "pending"
    if current == "done":
        return await _already_approved(
            adapter, uuid, state.get("approval_subject_uuid"), namespace=namespace
        )
    if current == "rejecting":
        return _in_progress(uuid, "rejecting")

    fresh_claim = False
    if current in ("pending", "failed"):
        # Availability BEFORE the claim, so an unavailable ingest leaves the state untouched.
        if not ingest_available(ingest_service):
            return _outcome("unsupported", uuid, reason="ingest_unavailable")
        claimed = await asyncio.to_thread(
            adapter.claim_candidate_ingest,
            uuid=uuid,
            namespace=namespace,
            token=str(uuidlib.uuid4()),
            tier=evidence_tier,
            started_at=datetime.now(UTC).isoformat(),
        )
        if claimed is None:
            latest = await reread()
            if latest is None:
                return _outcome("not_found", uuid)
            latest_state = latest.get("approval_state") or "pending"
            if latest_state == "done":
                return await _already_approved(
                    adapter, uuid, latest.get("approval_subject_uuid"), namespace=namespace
                )
            if latest_state in ("ingesting", "binding", "rejecting"):
                return _in_progress(uuid, latest_state)
            return _outcome("failed", uuid, reason="claim_failed")
        state = {**state, **claimed}
        current = "ingesting"
        fresh_claim = True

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
        return _in_progress(uuid, "ingesting")
    return await _advance(
        adapter, uuid, state, structured,
        namespace=namespace, ingest_service=ingest_service, fresh_claim=fresh_claim,
    )


async def _advance(
    adapter: Any,
    uuid: str,
    state: dict[str, Any],
    structured: dict[str, Any],
    *,
    namespace: str | None,
    ingest_service: Any,
    fresh_claim: bool,
) -> dict[str, Any]:
    """``ingesting``: ensure the evidence episode, then bind, fail or stay (spec steps 2-4)."""
    token = str(state.get("approval_token") or "")

    async def fail(code: str) -> dict[str, Any]:
        await asyncio.to_thread(
            adapter.fail_candidate_approval, uuid=uuid, namespace=namespace, token=token, code=code
        )
        return _outcome("failed", uuid, reason=code)

    try:
        parsed = parse_structured_candidate(structured)
    except ValueError:
        logger.warning("Stored structured candidate %s is invalid", uuid, exc_info=True)
        return await fail("invalid_candidate")

    episode_uuid = str(state.get("approval_episode_uuid") or "") or None
    proc: dict[str, Any] | None = None
    if episode_uuid and fresh_claim:
        # R4.2: a claim from pending/failed keeps a stored episode only while it is still usable.
        proc = await asyncio.to_thread(adapter.fetch_episode_processing, episode_uuid)
        if _episode_unusable(proc):
            episode_uuid, proc = None, None

    if episode_uuid is None:
        # Re-entrant episode step: also the replay of a crash between enqueue and the CAS (the key
        # carries the STORED attempts, so the replay returns the same episode).
        if not ingest_available(ingest_service):
            # A resume in a process without the enrichment worker: leave the claim for one that has it.
            return _in_progress(uuid, "ingesting")
        started = _parse_instant(state.get("approval_started_at")) or datetime.now(UTC)
        args, kwargs = episode_enqueue_args(
            uuid, parsed, namespace=namespace,
            attempts=int(state.get("approval_attempts") or 0), started_at=started,
        )
        try:
            result = await ingest_service.queue_episode_for_enrichment(*args, **kwargs)
        except Exception:
            logger.warning("Evidence episode enqueue failed for candidate=%s", uuid, exc_info=True)
            return await fail("episode_enqueue_failed")
        status = getattr(getattr(result, "status", None), "value", getattr(result, "status", None))
        episode_id = getattr(result, "episode_id", None)
        if str(status).lower() == "failed" or not episode_id:
            return await fail("episode_enqueue_failed")
        episode_uuid = str(episode_id)
        stored = await asyncio.to_thread(
            adapter.set_candidate_episode,
            uuid=uuid, namespace=namespace, token=token, episode_uuid=episode_uuid,
        )
        if not stored:
            latest = await asyncio.to_thread(
                adapter.read_candidate_approval, uuid=uuid, namespace=namespace
            )
            if latest is None:
                return _outcome("not_found", uuid)
            return _in_progress(uuid, str(latest.get("approval_state") or "ingesting"))

    if proc is None:
        proc = await asyncio.to_thread(adapter.fetch_episode_processing, episode_uuid)
    if _episode_unusable(proc):
        return await fail("episode_failed")
    assert proc is not None

    if str(proc.get("processing_state") or "") != "READY":
        started = _parse_instant(state.get("approval_started_at"))
        if started is not None and datetime.now(UTC) - started > EPISODE_TIMEOUT:
            return await fail("episode_timeout")
        return _in_progress(uuid, "ingesting")

    rows = await asyncio.to_thread(
        adapter.fetch_mention_candidates, episode_uuid=episode_uuid, namespace=namespace
    )
    match = match_mention_subject(
        rows, mention=parsed.mention or "", kind=parsed.kind or "", relation=parsed.relation
    )
    if match.reason == "none":
        return await fail("subject_not_found")
    if match.reason == "ambiguous" or match.uuid is None:
        return await fail("subject_ambiguous")

    bound = await asyncio.to_thread(
        adapter.bind_candidate_subject,
        uuid=uuid, namespace=namespace, token=token, subject_uuid=match.uuid,
    )
    if bound is None:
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
            return await fail("subject_unavailable")
        return _in_progress(uuid, latest_state)

    state = {**state, **bound, "approval_episode_uuid": episode_uuid}
    return await _write_phase(
        adapter, uuid, state, structured, match.uuid,
        namespace=namespace, extra_sources=_episode_sources(episode_uuid, proc),
    )


# ----------------------------------------------------------------------------- reject


async def reject_mention_candidate(
    adapter: Any,
    uuid: str,
    state: dict[str, Any],
    *,
    namespace: str | None,
    erasure_coordinator: Any,
) -> dict[str, Any] | None:
    """Spec R4.4: reject a mention-form candidate that owns an evidence episode.

    Returns None when this flow does not apply (no stored episode, or a state it does not own), so
    the caller falls through to the plain reject. ``state`` is the approval read; the data
    namespace is the candidate's own, as everywhere after the first read.
    """
    structured = state.get("structured") or {}
    episode = state.get("approval_episode_uuid")
    if structured.get("entity_uuid") or not episode:
        return None
    from menhir.services.erasure_coordinator import DELETION_SUCCEEDED_REASONS

    stored_ns = state.get("namespace")
    data_ns: str | None = str(stored_ns) if stored_ns else namespace
    current = state.get("approval_state") or "pending"
    if current in ("pending", "failed"):
        begun = await asyncio.to_thread(
            adapter.begin_candidate_reject, uuid=uuid, namespace=data_ns
        )
        if begun is None:
            latest = await asyncio.to_thread(
                adapter.read_candidate_approval, uuid=uuid, namespace=data_ns
            )
            if latest is None:
                return _outcome("not_found", uuid)
            latest_state = latest.get("approval_state") or "pending"
            if latest_state == "done":
                return _outcome("already_approved", uuid)
            return _in_progress(uuid, latest_state)
        episode = begun.get("approval_episode_uuid") or episode
    elif current != "rejecting":
        return None  # ingesting/binding/done are refused by the caller; nothing to erase here

    result = await asyncio.to_thread(
        erasure_coordinator.erase_memory, str(episode), caller_namespace=data_ns
    )
    reason = (result or {}).get("reason")
    if reason not in DELETION_SUCCEEDED_REASONS:
        code = f"reject_erase_failed:{reason}"
        await asyncio.to_thread(
            adapter.abort_candidate_reject, uuid=uuid, namespace=data_ns, code=code
        )
        return _outcome("failed", uuid, reason=code)
    rejected = await asyncio.to_thread(adapter.reject_candidate, uuid, namespace=data_ns)
    if not rejected:
        return _outcome("not_found", uuid)
    return _outcome("rejected", uuid)
