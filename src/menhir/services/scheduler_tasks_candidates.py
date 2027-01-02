"""Scheduler task: advance structured candidate approvals and fill missing assertion vectors."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta


logger = logging.getLogger(__name__)

__all__ = ["advance_candidate_approvals"]


async def advance_candidate_approvals(
    candidate_service: object,
    graph_adapter: object,
    *,
    limit: int = 20,
    binding_stale_s: float = 300.0,
) -> dict[str, int]:
    """Resume ``ingesting`` candidates, ``binding`` ones whose claim went stale, and stale rejects.

    The cutoff is built with ``datetime.now(UTC).isoformat()``, the format the claim stores in
    ``approval_started_at``, because the listing statement compares the strings. Approvals are
    resumed with ``resume_only=True``: the scheduler never claims, so a candidate that became
    ``failed`` between the listing and the call is reported ``skipped`` and left untouched (it
    would otherwise restart at agent tier). A stale ``rejecting`` candidate is resumed through
    ``CandidateService.reject``, which re-claims it under a new token before it erases and deletes.
    After the loop it fills missing assertion vectors (also when nothing was listed) and reports
    how many were embedded.
    """
    cutoff = (datetime.now(UTC) - timedelta(seconds=binding_stale_s)).isoformat()
    rows = await asyncio.to_thread(
        graph_adapter.list_stuck_candidate_approvals, binding_older_than=cutoff, limit=limit
    )
    advanced = in_progress = failed = skipped = errors = 0
    for row in rows:
        uuid = str(row.get("uuid") or "")
        try:
            if row.get("approval_state") == "rejecting":
                result = await candidate_service.reject(uuid, namespace=row.get("namespace"))
            else:
                result = await candidate_service.approve(
                    uuid, namespace=row.get("namespace"), resume_only=True
                )
        except Exception:
            errors += 1
            logger.warning("advance_candidate_approvals: candidate=%s raised", uuid, exc_info=True)
            continue
        status = result.get("status") if isinstance(result, dict) else None
        if status in ("approved", "already_approved", "rejected"):
            advanced += 1
        elif status == "approval_in_progress":
            in_progress += 1
        elif status in ("skipped", "erase_in_progress", "erased"):
            skipped += 1
        else:
            failed += 1
    embedded = 0
    try:
        embedded = int(await candidate_service.fill_missing_vectors(limit=20))
    except Exception as exc:
        errors += 1
        logger.warning(
            "advance_candidate_approvals: fill_missing_vectors raised (%s)",
            type(exc).__name__,
        )
    return {
        "listed": len(rows),
        "advanced": advanced,
        "in_progress": in_progress,
        "failed": failed,
        "skipped": skipped,
        "errors": errors,
        "embedded": embedded,
    }
