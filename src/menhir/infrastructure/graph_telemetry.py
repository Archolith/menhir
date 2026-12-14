"""Graph execution telemetry: backend, operation, fingerprint, outcome (#1257).

Emitted once per store ``execute`` call at DEBUG. The record deliberately carries
no query text and no parameters -- only a SHA-256 fingerprint of the statement
text (first 16 hex chars), so logs can group/compare statements without ever
containing graph data.

Repository methods publish their stable family and method name for the
duration of each call. Direct store users can publish a scope explicitly.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

logger = logging.getLogger(__name__)

_current_operation: ContextVar[str] = ContextVar(
    "menhir_graph_operation", default="store.execute"
)


def query_fingerprint(query: str) -> str:
    """Stable, content-free identity for a statement: ``sha256(text)[:16]`` hex."""
    return hashlib.sha256(query.encode("utf-8")).hexdigest()[:16]


def current_graph_operation() -> str:
    """The operation name published for this context, or ``store.execute``."""
    return _current_operation.get()


@contextmanager
def graph_operation_scope(operation: str) -> Iterator[None]:
    """Publish *operation* for every ``execute`` on this context; nesting-safe."""
    token = _current_operation.set(operation or "store.execute")
    try:
        yield
    finally:
        _current_operation.reset(token)


def graph_operations[T: type](family: str) -> Callable[[T], T]:
    """Scope synchronous repository methods, including inherited mixin methods."""

    def decorate(cls: T) -> T:
        for name, method in inspect.getmembers(cls, inspect.isfunction):
            if name.startswith("_") or not inspect.isfunction(
                inspect.getattr_static(cls, name)
            ):
                continue
            if inspect.iscoroutinefunction(method) or inspect.isgeneratorfunction(
                method
            ):
                continue
            setattr(cls, name, graph_operation_scope(f"{family}.{name}")(method))
        return cls

    return decorate


def log_graph_execution(
    backend: str,
    query: str,
    outcome: str,
    *,
    rows: int | None = None,
    error_class: str | None = None,
) -> None:
    """Emit one DEBUG record for a finished store execution. Never logs graph data."""
    try:
        if not logger.isEnabledFor(logging.DEBUG):
            return
        logger.debug(
            "graph_execute backend=%s operation=%s fingerprint=%s outcome=%s rows=%s error=%s",
            backend,
            current_graph_operation(),
            query_fingerprint(query),
            outcome,
            rows,
            error_class,
        )
    except Exception:  # noqa: BLE001 - telemetry must never change a committed result or mask an error
        return
