"""Event-loop guard for sync fence-lock writes (#602).

A publish holds the fence inside an async transaction only that loop can commit, so a sync wait
for the same lock on the loop never returns. Every sync fence-lock writer calls
:func:`warn_if_on_event_loop` before touching the graph; ``erasure_fence`` re-exports both names
here so the public import surface does not change, and the logger name stays
``menhir.infrastructure.erasure_fence`` for the grep marker and the existing caplog assertions.
"""

from __future__ import annotations

import asyncio
import logging

#: Grep marker for a sync fence-lock write issued on an event-loop thread.
FENCE_LOCK_ON_EVENT_LOOP = "FENCE_LOCK_ON_EVENT_LOOP"

#: Kept as the ``erasure_fence`` module name: the guard moved here but its log records must stay
#: addressable by the loggers and tests that name ``menhir.infrastructure.erasure_fence``.
logger = logging.getLogger("menhir.infrastructure.erasure_fence")


def warn_if_on_event_loop(op: str) -> None:
    """Log an ERROR (with stack) when a sync fence-lock write runs on an event-loop thread.

    A publish holds the fence inside an async transaction only that loop can commit, so a sync
    wait for the same lock on the loop never returns. Logs instead of raising: several callers
    are best-effort and swallow exceptions, which would hide a raise.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    logger.error(
        "%s op=%s: sync fence-lock write on the event loop thread; a same-namespace publish "
        "can hang the process. Run it with asyncio.to_thread.",
        FENCE_LOCK_ON_EVENT_LOOP, op, stack_info=True,
    )
