"""Scheduler task: advance structured candidate approvals that wait on an evidence episode."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["advance_candidate_approvals"]


async def advance_candidate_approvals(
    candidate_service: Any,
    graph_adapter: Any,
    *,
    limit: int = 20,
    binding_stale_s: float = 300.0,
) -> dict[str, int]:
    """Resume ``ingesting`` candidates and ``binding`` ones whose claim went stale.

    The cutoff is built with ``datetime.now(UTC).isoformat()``, the format the claim stores in
    ``approval_started_at``, because the listing statement compares the strings. No
    ``evidence_tier`` is passed: a resume uses the stored tier, and a ``pending`` or ``failed``
    candidate is never listed, so the scheduler never starts an approval.
    """
    cutoff = (datetime.now(UTC) - timedelta(seconds=binding_stale_s)).isoformat()
    rows = await asyncio.to_thread(
        graph_adapter.list_stuck_candidate_approvals, binding_older_than=cutoff, limit=limit
    )
    advanced = in_progress = failed = errors = 0
    for row in rows:
        uuid = str(row.get("uuid") or "")
        try:
            result = await candidate_service.approve(uuid, namespace=row.get("namespace"))
        except Exception:
            errors += 1
            logger.warning("advance_candidate_approvals: candidate=%s raised", uuid, exc_info=True)
            continue
        status = result.get("status") if isinstance(result, dict) else None
        if status in ("approved", "already_approved"):
            advanced += 1
        elif status == "approval_in_progress":
            in_progress += 1
        else:
            failed += 1
    return {
        "listed": len(rows),
        "advanced": advanced,
        "in_progress": in_progress,
        "failed": failed,
        "errors": errors,
    }
