"""Make a graph stub admit a fenced copy write, so a test of the statement itself still runs."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.publish_fence import (
    _COPY_RECHECK_CYPHER_NATIVE,
    COPY_ERASED_KEY_CYPHER,
    COPY_FLAGGED_CYPHER,
    COPY_NODE_KEY_CYPHER,
    COPY_RECHECK_CYPHER,
    GateFence,
    fence_lock_cypher,
)

#: The namespace epoch every admitted stub reports; callers pass it as ``read_epoch``.
EPOCH = 0


class FenceAnswering:
    """Answers the fence's own statements as "admit"; every other one reaches ``execute``."""

    def __init__(self, execute: Callable[..., Any]) -> None:
        self._execute = execute

    def execute(self, query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        if query == COPY_NODE_KEY_CYPHER:
            return [{"fence_key": "default"}]
        if query in (COPY_RECHECK_CYPHER, _COPY_RECHECK_CYPHER_NATIVE):
            return [{"epoch": EPOCH, "erasing_ops": 0, "marked": False}]
        if query == COPY_ERASED_KEY_CYPHER:
            return [{"erased": 0}]
        if query == COPY_FLAGGED_CYPHER:
            return [{"flagged": 0}]
        if query == fence_lock_cypher("$namespace_key"):
            return []
        return self._execute(query, params=params, **kwargs)


def admit_copies(store: Any) -> Any:
    """Give ``store`` what ``execute_copy_fenced`` needs on its engine, and return it."""
    if getattr(store, "cypher_engine", None) == "falkor":
        store.fence_locks = SimpleNamespace(hold=lambda keys: nullcontext())
        store.execute = FenceAnswering(store.execute).execute
        return store
    # ``store.execute`` is looked up per call, so a test may still replace it with a spy.
    store.execute_write = lambda work, **_kw: work(
        FenceAnswering(lambda *a, **k: store.execute(*a, **k))
    )
    return store


class OpenGate:
    """Base for a fake View sink: its namespaces list no erase and sit at ``EPOCH``."""

    def read_gate_fence(self, namespace: str | None) -> GateFence:
        return GateFence(epoch=EPOCH, erasing_ops=0)


def row_namespace(row: dict[str, Any]) -> str:
    """A fake assertion row's silo, normalized as the repository returns it."""
    return normalize_namespace(row.get("namespace"))


class NoErase:
    """The erase check of a graph on which no erase has run: every id stays readable."""

    def namespace_erasure_epochs(self) -> list[tuple[str, int]]:
        return []

    def readable_ids(self, ids: Iterable[str], *, since: Mapping[str, int] | None) -> set[str]:
        return set(ids)

    @classmethod
    def on(cls, graph: Any) -> Any:
        """Put the same answers on a mock or a namespace."""
        graph.namespace_erasure_epochs = cls().namespace_erasure_epochs
        graph.readable_ids = cls().readable_ids
        return graph
