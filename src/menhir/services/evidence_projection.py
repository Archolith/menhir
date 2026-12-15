"""Project an admitted turn's verbatim text and name the projection to enqueue.

One rule shared by `POST /api/episode-admission` and ingest intake, so the two cannot drift: project
only after the admission link landed (the caller checks), and recover an already-created PENDING
projection that an earlier attempt never enqueued.
"""

from __future__ import annotations

from typing import NamedTuple, Protocol
from uuid import uuid4


class EvidenceProjectionAdapter(Protocol):
    """The adapter surface projection needs; ``find_pending_evidence_projection_uuid`` is optional."""

    def create_evidence_projection(
        self,
        *,
        turn_evidence_uuid: str,
        projection_uuid: str,
        name: str,
        session_id: str,
        user_id: str,
        namespace: str | None,
    ) -> str | None: ...


class ProjectionOutcome(NamedTuple):
    """``queue_uuid``: the projection to enqueue (new or recovered), or None. ``created``: this call
    minted it (False when an earlier request did and only the enqueue is being recovered)."""

    queue_uuid: str | None
    created: bool


def project_admitted_turn(
    adapter: EvidenceProjectionAdapter,
    *,
    turn_evidence_uuid: str,
    session_id: str,
    user_id: str,
    namespace: str | None,
) -> ProjectionOutcome:
    """Create the turn's evidence projection, or find the PENDING one an earlier call left behind.

    Creation is idempotent on the turn: ``create_evidence_projection`` returns None when the node
    already exists. A retry must then recover and enqueue that same node rather than read "already
    exists" as completed work, because the earlier attempt may have created it and failed before
    enqueueing it.

    Sync, and it takes the namespace fence lock: run it off the event loop.
    """
    created_uuid = adapter.create_evidence_projection(
        turn_evidence_uuid=turn_evidence_uuid,
        projection_uuid=str(uuid4()),
        name=f"evidence-projection-{turn_evidence_uuid}",
        session_id=session_id,
        user_id=user_id,
        namespace=namespace,
    )
    if created_uuid:
        return ProjectionOutcome(str(created_uuid), True)
    finder = getattr(adapter, "find_pending_evidence_projection_uuid", None)
    if finder is None:
        return ProjectionOutcome(None, False)
    pending = finder(turn_evidence_uuid=turn_evidence_uuid, namespace=namespace)
    return ProjectionOutcome(str(pending) if pending else None, False)
