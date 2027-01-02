"""Guard checking, just before a request leaves, that no erase covers the text it carries.

A guard is bound in the current context (``bind_send_guard``) and runs before every request that
carries a memory's text to the model or the embedder: on the first attempt, on a 429 backoff
retry, on a resend the OpenAI SDK makes itself, and on a later attempt of an outer retry loop. A
refusal is a control decision, not a provider fault, so nothing retries, counts or wraps it.

Accepted limit: an erase that starts between the check and the bytes leaving is not caught. Only
the one request already in flight at that moment can go out.

This module imports nothing from ``observability`` or ``openai_rate_limit``: both import it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol

__all__ = [
    "ERASE_IN_PROGRESS",
    "SEND_CHECK_FAILED",
    "LlmUsageControlSignal",
    "ReadableIdsLookup",
    "SendRefused",
    "acheck_send",
    "bind_send_guard",
    "check_send",
    "epochs_unchanged_guard",
    "guarded_by",
    "ids_readable_guard",
]

#: Reason of a refusal: an erase covering the text the request carries has started.
ERASE_IN_PROGRESS = "erase_in_progress"
#: Reason of a refusal: the check itself failed, so the send fails closed.
SEND_CHECK_FAILED = "send_check_failed"


class LlmUsageControlSignal(Exception):
    """Raised BY a usage callback to REFUSE the call it is being notified about.

    The emitter below swallows exceptions from usage callbacks, and that is correct for what it
    was written for: an instrumentation fault must never take down the caller it is observing.
    But a budget REFUSAL is not an instrumentation fault -- it is a control decision whose entire
    purpose is to affect the caller, and the blanket `except Exception` swallowed it identically.

    That made CF-79's per-job reservation ineffective in production: `_record_episode_llm_usage`
    raised, this module logged it at DEBUG, and the call proceeded -- which is precisely the
    "counts and warns, never stops a call" behaviour CF-79 was filed about, one layer further
    down than anyone looked.

    Opting in explicitly, rather than narrowing the `except` to a specific type, keeps the
    original principle intact: anything a callback raises by ACCIDENT is still swallowed, and
    only a signal deliberately declaring itself control flow propagates.
    """


class SendRefused(LlmUsageControlSignal):
    """A request was not sent because the bound send guard refused it.

    The message names the reason only, never the text the request was carrying.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"send refused: {reason}")


_SEND_GUARD: ContextVar[Callable[[], None] | None] = ContextVar(
    "menhir_send_guard", default=None
)


@contextmanager
def bind_send_guard(guard: Callable[[], None] | None) -> Iterator[None]:
    """Check the sends in this context (and the tasks/threads it spawns) with ``guard``.

    Nested binds both hold: the guard bound outside runs first, then the one bound inside.
    ``None`` binds nothing.
    """
    if guard is None:
        yield
        return
    outer = _SEND_GUARD.get()

    def _chained() -> None:
        if outer is None:
            guard()
            return
        first: BaseException | None = None
        for check in (outer, guard):
            try:
                check()
            except BaseException as exc:
                if first is None:
                    first = exc
        if first is not None:
            raise first

    token = _SEND_GUARD.set(_chained)
    try:
        yield
    finally:
        _SEND_GUARD.reset(token)


@contextmanager
def guarded_by(
    check: Callable[[], None] | None, *passes: type[Exception]
) -> Iterator[None]:
    """Bind ``check`` for the block; a refusal caused by one of ``passes`` re-raises that cause.

    Any other failure of ``check`` (a database error, say) stays a ``SendRefused``, so a caller
    cannot mistake it for a failed model call.
    """
    try:
        with bind_send_guard(check):
            yield
    except SendRefused as refused:
        cause = refused.__cause__
        if isinstance(cause, passes):
            raise cause from None
        raise


def check_send() -> None:
    """Run the bound guard; raise ``SendRefused`` when it refuses, or when it fails at all.

    A guard that is not bound lets the send through. A guard that fails (a database error, say)
    refuses with ``send_check_failed``: failing open would send text an erase may cover.
    """
    guard = _SEND_GUARD.get()
    if guard is None:
        return
    try:
        guard()
    except SendRefused:
        raise
    except Exception as exc:
        raise SendRefused(SEND_CHECK_FAILED) from exc


async def acheck_send() -> None:
    """``check_send`` for async callers: the guard reads the database, so it runs off the loop."""
    if _SEND_GUARD.get() is None:
        return
    await asyncio.to_thread(check_send)


class ReadableIdsLookup(Protocol):
    """``readable_ids`` bound with the erase epochs to compare against."""

    def __call__(self, ids: list[str], *, since: Mapping[str, int] | None) -> set[str]: ...


def ids_readable_guard(
    readable_ids: ReadableIdsLookup,
    ids: Iterable[str],
    *,
    since: Mapping[str, int] | None,
) -> Callable[[], None]:
    """A guard refusing while any of ``ids`` is no longer readable.

    ``since`` is the erase epochs from before the text was read; an erase that started after it
    leaves the id out of ``readable_ids``.
    """
    wanted = sorted({str(value) for value in ids if value})

    def _guard() -> None:
        if not wanted:
            return
        readable = readable_ids(list(wanted), since=since)
        if any(id_ not in readable for id_ in wanted):
            raise SendRefused(ERASE_IN_PROGRESS)

    return _guard


def epochs_unchanged_guard(
    read_epochs: Callable[[], Mapping[str, int] | Iterable[tuple[str, int]]],
    expected: Mapping[str, int],
) -> Callable[[], None]:
    """A guard refusing once any namespace in ``expected`` has moved to another erase epoch."""

    def _guard() -> None:
        current = dict(read_epochs())
        for key, epoch in expected.items():
            if current.get(key, 0) != epoch:
                raise SendRefused(ERASE_IN_PROGRESS)

    return _guard
