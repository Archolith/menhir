"""The hint an empty recall adds about the namespace's memory state (#1109).

Namespace-wide counts show the states of stored memories, not why this recall was empty.
The session-scope total does not tell the caller what this session can see or what will
be consolidated.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from menhir.domain.namespace import DEFAULT_NAMESPACE

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 2.0


def _count(overview: dict[str, Any], key: str) -> int:
    try:
        return max(0, int(overview.get(key) or 0))
    except (TypeError, ValueError):
        return 0


async def memory_state_hint(
    backend: Any, namespace: str | None, *, has_source_memories: bool = False
) -> str | None:
    """Report namespace counts when something is enriching or pending, else ``None``.

    Best-effort: one bounded overview call, never raises. ``namespace`` empty means the default
    silo, the one a namespace-less recall reads, not every silo.
    """
    ns = namespace or DEFAULT_NAMESPACE
    try:
        overview = await asyncio.wait_for(
            backend.fetch_memory_overview(namespace=ns), timeout=_TIMEOUT_SECONDS
        )
    except Exception:  # includes timeout: no hint rather than a slower or failed recall
        logger.debug("memory state hint unavailable for %r", ns, exc_info=True)
        return None
    if not isinstance(overview, dict):
        return None
    enriching = _count(overview, "enriching_count")
    pending = _count(overview, "pending_count")
    session = _count(overview, "session_count")
    # Only when something is in flight: session scope alone does not indicate processing.
    if not (enriching or pending):
        return None
    parts: list[str] = []
    if enriching:
        who = "1 memory is" if enriching == 1 else f"{enriching} memories are"
        parts.append(f"{who} still enriching")
    if pending:
        parts.append(f"{pending} pending")
    text = "No ranked results. In this namespace, " + ", ".join(parts) + "."
    if session:
        text += f" Namespace-wide session-scope total: {session}."
    if has_source_memories:
        text += " Source memories below may already answer."
    return text
