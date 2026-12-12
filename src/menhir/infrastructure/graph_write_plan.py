"""The backend-neutral write plan: stage writes, resolve reads, commit once.

A plan is not a transaction object that remembers inverse operations. Nothing is undone,
because nothing is dispatched until commit:

* Neo4j runs the plan inside one real transaction, so reads and writes both go straight
  through and the server provides atomicity and isolation.
* FalkorDBLite has no multi-statement transaction, so the plan answers reads live, remembers
  what they returned, stages the writes, and commits everything as ONE native command. The
  reads are re-run inside that command and compared against what the plan saw, so a decision
  made on stale input rolls the whole command back instead of committing.

That difference is why a read must be declared with ``snapshot`` rather than ``execute``:
the plan needs to know how to re-ask it deterministically at commit time. On Neo4j the
declaration is harmless -- it is a plain read -- so one host code path works on both backends.

Writes are blind: their returned rows are never available to the callback, because Falkor
cannot know them before commit. A host that must branch on a write's outcome has to express
that outcome as a read it can snapshot, or keep using an operation-specific native command.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from menhir.infrastructure.graph_tx_types import GraphExecutor


@runtime_checkable
class GraphWritePlan(Protocol):
    """One unit of graph work that commits atomically on either backend."""

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **kwargs: object
    ) -> object:
        """Stage a blind write. Its rows must not be inspected."""
        ...

    def snapshot(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        *,
        order_by: Sequence[str],
    ) -> list[dict[str, Any]]:
        """Read rows the callback may branch on, re-checked at commit time.

        ``order_by`` names the returned columns that give the read a deterministic order, so
        the commit-time re-read can be compared against these rows. An empty result needs no
        ordering: the plan only has to prove it is still empty.
        """
        ...


class Neo4jWritePlan:
    """Neo4j adapter: a real transaction already gives atomicity and a stable read view."""

    __slots__ = ("transaction",)

    def __init__(self, transaction: GraphExecutor) -> None:
        self.transaction = transaction

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **kwargs: object
    ) -> object:
        return self.transaction.execute(query, params, **kwargs)

    def snapshot(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        *,
        order_by: Sequence[str],
    ) -> list[dict[str, Any]]:
        # The transaction's read view is already stable, so no re-check is needed. order_by is
        # accepted for parity with Falkor, where it is what makes the re-check comparable.
        _ = order_by
        return self.transaction.execute(query, params)
