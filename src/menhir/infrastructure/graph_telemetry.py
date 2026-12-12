"""Graph execution telemetry: backend, operation, fingerprint, outcome (#1257).

Emitted once per store ``execute`` call at DEBUG. The record deliberately carries
no query text and no parameters -- only a SHA-256 fingerprint of the statement
text (first 16 hex chars), so logs can group/compare statements without ever
containing graph data.

The operation name comes from a context variable (:func:`graph_operation_scope`)
when a caller sets one; until producers thread real operation names through, the
boundary reports ``store.execute``. The variable is the threading mechanism --
mirroring the saga revocation predicate in ``neo4j.py`` -- so a future producer
does not have to change every ``execute`` signature to publish its name.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterator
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


def log_graph_execution(
    backend: str,
    query: str,
    outcome: str,
    *,
    rows: int | None = None,
    error_class: str | None = None,
) -> None:
    """Emit one DEBUG record for a finished store execution. Never logs graph data."""
    logger.debug(
        "graph_execute backend=%s operation=%s fingerprint=%s outcome=%s rows=%s error=%s",
        backend,
        current_graph_operation(),
        query_fingerprint(query),
        outcome,
        rows,
        error_class,
    )
