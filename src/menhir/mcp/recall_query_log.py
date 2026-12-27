"""Opt-in recall query log: record each recall query and its ordered result ids."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def log_recall_query(
    operation: str, payload: dict, log_context: dict | None = None
) -> None:
    """Record the query and ordered result ids when the opt-in flag is on.

    Best-effort: any failure is swallowed so logging can never break a recall.
    """
    try:
        from menhir.config import MemorySettings

        settings = MemorySettings.from_env()
        if not settings.telemetry_record_recall_queries:
            return
        context = log_context or {}
        query = context.get("query", payload.get("query"))
        if not isinstance(query, str) or not query:
            return
        from menhir.mcp.service_access import get_request_session
        from menhir.mcp.telemetry import telemetry_store

        session = get_request_session()
        item_key, score_key = {
            "recall_context_memories": ("relevant", "similarity"),
            "recall_history": ("memories", "cosine"),
            "recall_timeline": ("entries", "score"),
        }.get(operation, ("items", "score"))
        # Keep ids and score slots aligned; unscored history/timeline/context entries
        # get None, not a fabricated score. BuildContext returns only packed memory IDs.
        rows = context.get("result_rows", payload.get(item_key))
        items = [
            item for item in (rows or [])
            if isinstance(item, dict) and isinstance(item.get("uuid"), str) and item["uuid"]
        ]
        sources = [s for s in (payload.get("source_memories") or []) if isinstance(s, dict)]
        telemetry_store.record_recall_query(
            query=query,
            operation=operation,
            client_id=session.client_id if session and session.client_id else "",
            session_id=session.session_id if session and session.session_id else "",
            namespace=context.get("namespace"),
            preset=payload.get("preset"),
            limit=context.get("limit"),
            result_ids=[i.get("uuid") for i in items],
            result_scores=[i.get(score_key) for i in items],
            source_memory_ids=[s.get("id") or s.get("uuid") for s in sources],
            store_query_text=not settings.privacy_redact,
        )
    except Exception:  # noqa: BLE001 - query logging must never break recall
        logger.debug("recall query log skipped for %s", operation, exc_info=True)
