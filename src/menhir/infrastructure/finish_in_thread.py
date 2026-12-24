"""Run a blocking write on a worker thread and wait for it even when the caller is cancelled."""

from __future__ import annotations

import asyncio
import contextvars
import functools
from typing import Callable, ParamSpec, TypeVar

import anyio

_P = ParamSpec("_P")
_T = TypeVar("_T")

_LOOP_CALLER_WAITS: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "menhir_loop_caller_waits", default=False
)


def loop_caller_waits() -> bool:
    """True inside ``finish_in_thread``: a coroutine is waiting for this thread's work."""
    return _LOOP_CALLER_WAITS.get()


def _run_for_loop_caller(func: Callable[[], _T]) -> _T:
    _LOOP_CALLER_WAITS.set(True)  # in the copied context only
    return func()


async def finish_in_thread(
    func: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
) -> tuple[_T, asyncio.CancelledError | None]:
    """Return ``func``'s result and the cancellation that arrived while it ran, if any.

    ``asyncio.to_thread`` alone returns at once on a cancel while the thread keeps writing. The
    caller must re-raise the returned cancellation once it has done what depends on the result.
    When ``func`` fails after a cancel, the cancellation is raised from that failure. A cancel from
    an anyio scope is not returned: anyio delivers it again at the caller's next await.

    ``func`` must be bounded: the caller, and so shutdown, waits for as long as it runs.
    """
    work = functools.partial(func, *args, **kwargs)
    call = functools.partial(contextvars.copy_context().run, _run_for_loop_caller, work)
    # A bare executor future, not a task: ``asyncio.run`` cancels every task as it closes.
    future = asyncio.get_running_loop().run_in_executor(None, call)
    cancelled: asyncio.CancelledError | None = None
    # Required because a cancelled anyio scope repeats its cancel on every loop pass, which would
    # spin this loop until ``func`` returned.
    with anyio.CancelScope(shield=True):
        while not future.done():
            try:
                await asyncio.wait({future})
            except asyncio.CancelledError as exc:
                cancelled = exc
    if cancelled is not None and (error := future.exception()) is not None:
        raise cancelled from error
    return future.result(), cancelled
