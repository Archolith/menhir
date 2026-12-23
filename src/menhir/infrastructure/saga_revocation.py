"""The ambient "this saga lost its claim" signal, checked before a statement is dispatched."""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar


class SagaOwnershipRevoked(RuntimeError):
    """A statement was not dispatched because the caller lost ownership of its operation.

    Deliberately NOT a Neo4j error: nothing went wrong with the database, and a caller catching
    driver exceptions to retry must not swallow this one -- retrying is the exact thing it exists
    to stop.
    """


#: Ambient revocation predicate for the saga mutation currently in flight on this context.
#:
#: A ContextVar rather than a parameter threaded through the adapter and repository layers, and that
#: is a correctness argument, not a convenience one. Reaching `execute` from a coordinator means
#: crossing eight signatures across three layers; every one of them is a place a future change can
#: forget to forward the predicate, and a forgotten forward is a SILENT loss of protection that no
#: test of that layer would notice. Set once at the coordinator boundary, the signal cannot be
#: dropped by an intermediate layer that does not know it exists.
#:
#: Copied into worker threads by asyncio.to_thread (which copies the context), so a coordinator
#: dispatched off the event loop still carries it. Deliberately NOT inherited by the heartbeat
#: thread, which is started directly and must not be governed by its own predicate.
REVOCATION: ContextVar[Callable[[], object] | None] = ContextVar(
    "menhir_saga_revocation", default=None
)


def raise_if_revoked(detail: str, should_continue: Callable[[], object] | None = None) -> None:
    """Raise ``SagaOwnershipRevoked(detail)`` when the given or published predicate says stop."""
    revoked = should_continue if should_continue is not None else REVOCATION.get()
    if revoked is not None and not revoked():
        raise SagaOwnershipRevoked(detail)
