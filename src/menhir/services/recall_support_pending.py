"""Pending-memory notice for recall results.

Recall no longer waits for in-flight episodes; it only reports how many are
still being processed. ``RecallPendingMixin`` keeps the shared session-scope
admission rule; composed by menhir.services.recall_support.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from menhir.domain.models import NodeScope
from menhir.domain.namespace import optional_recall_namespace
from menhir.domain.query_privacy import withheld_exc_info
from menhir.services.recall_pipeline_core import _PROGRAMMING_ERRORS

if TYPE_CHECKING:
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

logger = logging.getLogger(__name__)


class RecallPendingMixin:
    """Session-scope admission shared by the recall reads."""

    @staticmethod
    def _session_scope_admitted(
        scope: str, owner_session_id: object, *, include_session: bool, session_id: str | None,
    ) -> bool:
        """Preserve anonymous opt-in; identified SESSION reads require their own stamp."""
        return scope != NodeScope.SESSION or (
            include_session and (session_id is None or str(owner_session_id or "") == session_id)
        )


async def pending_memories_note(
    graph_adapter: MemoryGraphAdapter,
    *,
    namespace: str | None,
    include_session: bool,
    session_id: str | None,
) -> str | None:
    """Say how many memories for this read are still being processed, else None.

    A failed count logs and returns no note. Programming errors are re-raised, as elsewhere in
    recall, so a broken call cannot pass as "nothing waiting".
    """
    scope = optional_recall_namespace(namespace)
    try:
        count = await asyncio.to_thread(
            graph_adapter.count_waiting_episodes,
            namespace=scope,
            include_session=include_session,
            session_id=session_id,
        )
    except _PROGRAMMING_ERRORS:
        raise
    except Exception as exc:
        logger.error(
            "Pending-memory count failed; continuing without a note: %s",
            exc.__class__.__name__,
            exc_info=withheld_exc_info(exc),
        )
        return None
    return _pending_note(count)


def _pending_note(count: int) -> str | None:
    if count <= 0:
        return None
    if count == 1:
        return "1 memory is still being processed and may be missing from these results."
    return f"{count} memories are still being processed and may be missing from these results."
