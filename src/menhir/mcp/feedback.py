"""Self-reported recall usefulness feedback (R8 agent_inference grade).

An LLM rating "that recall helped" is the weakest evidence kind under the
retrieval-control rails: it is an *operational* quality signal for the usage
dashboard, and it deliberately never feeds memory heat, promotion, or
reinforcement (those stay gated on external productive outcomes — see
``domain/self_reinforcement.py``).

Flow:
  1. A recall tool calls :func:`attach_recall_receipt` before returning; this mints
     a short ``recall_id`` token, registers a ratable receipt, and stamps the token
     into the response payload.
  2. The agent later calls the ``rate_recall`` tool with a score (and optionally the
     token). :data:`SCORE_SCALE` maps the score label to a numeric value.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

logger = logging.getLogger(__name__)

_receipt_feedback_enabled: ContextVar[bool] = ContextVar("receipt_feedback_enabled", default=True)


def receipt_feedback_enabled() -> bool:
    return _receipt_feedback_enabled.get()


@contextmanager
def suspend_receipt_feedback() -> Iterator[None]:
    """Disable issuance and ratings within a transport call without a real session."""
    token = _receipt_feedback_enabled.set(False)
    try:
        yield
    finally:
        _receipt_feedback_enabled.reset(token)

# Ordinal usefulness scale. ``unused`` carries a null value: it counts toward
# rating coverage but is excluded from the average usefulness score.
SCORE_SCALE: dict[str, float | None] = {
    "useful": 1.0,
    "partial": 0.5,
    "noise": 0.0,
    "unused": None,
}

# Recall operations that mint a ratable receipt.
RATABLE_OPERATIONS: frozenset[str] = frozenset(
    {"recall_memories", "recall_history", "recall_timeline", "recall_context_memories", "read_flagged_memories", "build_context"}
)


def is_valid_score(label: str) -> bool:
    return label in SCORE_SCALE


def score_value(label: str) -> float | None:
    return SCORE_SCALE.get(label)


def _mint_token() -> str:
    # 64 bits of entropy: receipts accumulate across every recall, so a shorter
    # token would hit birthday collisions and INSERT OR IGNORE would then silently
    # point a response's recall_id at an older, unrelated receipt.
    return "r" + secrets.token_hex(8)


def _rating_tool_is_available() -> bool:
    """Do not advertise a receipt where the existing tool gates disallow rating."""
    from menhir.core.request_context import get_request_tool_allowlist
    from menhir.mcp.service_access import (
        get_client_tool_allowlist,
        get_request_tier,
        request_uses_query_auth,
    )
    from menhir.tiers import tier_allows

    if request_uses_query_auth() or not tier_allows(get_request_tier(), "agent"):
        return False
    policy_allowlist = get_request_tool_allowlist()
    if policy_allowlist is not None:
        return "rate_recall" in policy_allowlist
    allowlist = get_client_tool_allowlist()
    return not allowlist or "rate_recall" in allowlist


def mint_recall_receipt(operation: str) -> str | None:
    """Register a ratable receipt for this recall and return its ``recall_id``.

    Best-effort and side-effect isolated: any failure (no session, telemetry
    error) returns ``None`` so feedback plumbing can never break a recall.
    """
    if not receipt_feedback_enabled():
        return None
    try:
        from menhir.mcp.service_access import get_request_session
        from menhir.mcp.telemetry import telemetry_store

        session = get_request_session()
        session_id = session.session_id if session and session.session_id else ""
        if not session_id or not _rating_tool_is_available():
            return None
        client_id = session.client_id if session and session.client_id else ""
        token = _mint_token()
        telemetry_store.record_recall_receipt(
            token=token,
            operation=operation,
            client_id=client_id,
            session_id=session_id,
        )
        return token
    except Exception as exc:  # noqa: BLE001 - feedback must never break recall
        # The exception message can carry DB details; do not expose it or a receipt ID.
        logger.warning("Could not register recall receipt (%s)", type(exc).__name__)
        return None


def _log_recall_query(
    operation: str, payload: dict, token: str | None, log_context: dict | None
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
            token=token,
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


def attach_recall_receipt(
    operation: str, payload: dict, *, log_context: dict | None = None
) -> None:
    """Mint a recall_id, register a ratable receipt, and stamp it into ``payload``."""
    token = mint_recall_receipt(operation)
    if token:
        payload["recall_id"] = token
    _log_recall_query(operation, payload, token, log_context)


def recall_receipt_footer(
    operation: str, *, payload: dict | None = None, log_context: dict | None = None,
) -> str:
    """Return a text footer carrying the recall_id for prose recall tools.

    Empty string when no receipt could be minted (best-effort).
    """
    token = mint_recall_receipt(operation)
    if payload is not None:
        _log_recall_query(operation, payload, token, log_context)
    if not token:
        return ""
    return f"\nrecall_id: {token} (rate with rate_recall)"
