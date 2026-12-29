"""Record the FalkorDB statements with a CALL subquery that ran without error.

Active only when MENHIR_FALKOR_QUERY_LOG names a directory (the CI online job sets it). Called from
tests/conftest.py. Each process writes one JSON list of distinct statements to
``<dir>/queries-<pid>.json`` at session end, an empty list included, so a run where the recorder never
ran leaves no file. scripts/falkor_query_coverage.py reads these files.
"""

from __future__ import annotations

import functools
import json
import os
import re
from pathlib import Path
from typing import Any

ENV_VAR = "MENHIR_FALKOR_QUERY_LOG"
_SUBQUERY = re.compile(r"\bCALL\s*(\([^)]*\))?\s*\{", re.IGNORECASE)

_recorded: set[str] = set()
_installed = False


def _note(query: object) -> None:
    text = str(query)
    if _SUBQUERY.search(text):
        _recorded.add(text)


def _wrap_sync(original: Any) -> Any:
    @functools.wraps(original)
    def run(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
        result = original(self, query, *args, **kwargs)
        _note(query)
        return result

    return run


def _wrap_async(original: Any) -> Any:
    @functools.wraps(original)
    async def run(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
        result = await original(self, query, *args, **kwargs)
        _note(query)
        return result

    return run


def install() -> None:
    """Patch both graph classes once, when the environment variable is set."""
    global _installed
    if not os.environ.get(ENV_VAR) or _installed:
        return
    import falkordb.asyncio.graph as async_graph  # ImportError is the point: do not skip silently
    import falkordb.graph as sync_graph

    for name in ("query", "ro_query"):
        setattr(sync_graph.Graph, name, _wrap_sync(getattr(sync_graph.Graph, name)))
        setattr(async_graph.AsyncGraph, name, _wrap_async(getattr(async_graph.AsyncGraph, name)))
    _installed = True


def write() -> None:
    """Write this process's statements; a no-op when the variable is unset."""
    directory = os.environ.get(ENV_VAR)
    if not directory:
        return
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    (target / f"queries-{os.getpid()}.json").write_text(json.dumps(sorted(_recorded)), encoding="utf-8")
