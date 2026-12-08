"""Structural types for the objects a graph write callback executes Cypher against."""

from __future__ import annotations

from typing import Any, Protocol


class GraphExecutor(Protocol):
    """A transaction or repository that runs one Cypher statement and returns its rows."""

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **kwargs: object
    ) -> list[dict[str, Any]]:
        """Run ``query`` with ``params`` and return the result rows."""
        ...
