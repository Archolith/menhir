"""Whether a failed HTTP call may still have been carried out by the server."""

from __future__ import annotations

import httpx

#: The request was sent, or partly sent, and then no complete answer came back. The server may have
#: done the work, may still be doing it, or may never have seen it.
_REPLY_LOST = (
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.ReadError,
    httpx.WriteError,
    httpx.CloseError,
    httpx.RemoteProtocolError,
)


def reply_lost(exc: BaseException) -> bool:
    """True when the outcome of the call is unknown.

    False for a call that never reached the server (a refused connection, no free connection), and
    for any answer the server did give.
    """
    return isinstance(exc, _REPLY_LOST)


__all__ = ["reply_lost"]
