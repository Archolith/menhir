"""Run a blocking write on a worker thread and wait for it even when the caller is cancelled."""

from __future__ import annotations

import asyncio
from typing import Callable, ParamSpec, TypeVar

_P = ParamSpec("_P")
_T = TypeVar("_T")


async def finish_in_thread(
    func: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
) -> tuple[_T, asyncio.CancelledError | None]:
    """Return ``func``'s result and the cancellation that arrived while it ran, if any.

    ``asyncio.to_thread`` alone returns at once on a cancel while the thread keeps writing. The
    caller must re-raise the returned cancellation once it has done what depends on the result.
    When ``func`` fails after a cancel, the cancellation is raised from that failure.
    """
    task = asyncio.ensure_future(asyncio.to_thread(func, *args, **kwargs))
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None and not task.cancelled() and (error := task.exception()) is not None:
        raise cancelled from error
    return task.result(), cancelled
