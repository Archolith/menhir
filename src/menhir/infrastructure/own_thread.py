"""Run one blocking call on a short-lived thread of its own.

``asyncio.to_thread`` shares the loop's default pool with every sync graph call, and those can all
be waiting on a namespace fence lock. A call that the lock's holder waits for must not queue there.
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import threading
from collections.abc import Callable
from typing import ParamSpec, TypeVar

_P = ParamSpec("_P")
_T = TypeVar("_T")


def on_own_thread(
    name: str, call: Callable[_P, _T], *args: _P.args, **kwargs: _P.kwargs
) -> concurrent.futures.Future[_T]:
    """Start ``call`` on a new daemon thread, in a copy of the caller's context like
    ``asyncio.to_thread`` (CF-79). The caller bounds how many run at once."""
    future: concurrent.futures.Future[_T] = concurrent.futures.Future()
    context = contextvars.copy_context()

    def _run() -> None:
        if not future.set_running_or_notify_cancel():
            return
        try:
            result = context.run(call, *args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 -- delivered to the awaiting caller
            future.set_exception(exc)
        else:
            future.set_result(result)

    threading.Thread(target=_run, name=name, daemon=True).start()
    return future
