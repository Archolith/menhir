"""The structured-candidate approval saga, service side (spec ``spec-e3c1.md``).

``CandidateService.approve`` hands a structured ``entity_uuid`` candidate to
:func:`approve_structured_candidate`. The candidate node is the saga's only owner: every transition
is a compare-and-set on ``approval_state`` + ``approval_token`` in the repository, and every step
here is idempotent, so any caller may resume a ``binding`` candidate.

EVERY graph or scalar-state call below runs through ``asyncio.to_thread``: the fenced write takes
the erasure fence lock, which must never be taken on the event-loop thread
(``FENCE_LOCK_ON_EVENT_LOOP``).

The projection step reaches ``rebuild_scalar_state`` through ``graph_adapter.scalar_state_service()``
(the factory every fold path uses), so ``CandidateService`` needs no new collaborator.
"""

from __future__ import annotations

import asyncio
import logging
import uuid as uuidlib
from datetime import UTC, datetime
from typing import Any

from menhir.domain.candidate_write import build_candidate_write
from menhir.domain.structured_candidate import parse_structured_candidate

logger = logging.getLogger(__name__)


def _outcome(status: str, uuid: str, **extra: Any) -> dict[str, Any]:
    return {"status": status, "uuid": uuid, **extra}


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
    adapter: Any, uuid: str, subject_uuid: str, *, namespace: str | None
) -> dict[str, Any]:
    """``done``: idempotent success, plus the projection recovery for still-pending rows (S6)."""
    try:
        pending = await asyncio.to_thread(
            adapter.pending_candidate_assertion_ids, uuid=uuid, namespace=namespace
        )
    except Exception:
        logger.warning("Pending-projection lookup failed for candidate=%s", uuid, exc_info=True)
        pending = []
    await _project(adapter, subject_uuid, list(pending or []), namespace=namespace)
    return _outcome("already_approved", uuid)


async def approve_structured_candidate(
    adapter: Any,
    uuid: str,
    state: dict[str, Any],
    *,
    namespace: str | None,
    evidence_tier: str,
) -> dict[str, Any]:
    """Run the approval state machine for one structured candidate; ``state`` is its approval read."""
    structured = state.get("structured") or {}
    subject_uuid = structured.get("entity_uuid")
    if not subject_uuid:
        return _outcome("unsupported", uuid, reason="mention_form_not_available")
    subject_uuid = str(subject_uuid)
    # Every call after the first read runs in the CANDIDATE's own namespace, not the caller's
    # (which may be None = no filter, while the write/fence helpers would normalise it to 'default').
    stored_ns = state.get("namespace")
    data_ns: str | None = str(stored_ns) if stored_ns else namespace
    namespace = data_ns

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

    # The write is built from the STORED fields only (never this call's tier or clock).
    token = str(state.get("approval_token") or "")
    stored_tier = str(state.get("approval_tier") or "agent")
    started_at = str(state.get("approval_started_at") or "")
    epoch = state.get("approval_erasure_epoch")
    stored_subject = str(state.get("approval_subject_uuid") or subject_uuid)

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

    result = await asyncio.to_thread(
        adapter.write_approved_candidate,
        candidate_uuid=uuid,
        approval_token=token,
        namespace=namespace,
        subject_uuid=stored_subject,
        write=write,
        read_epoch=epoch,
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
