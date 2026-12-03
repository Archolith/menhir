"""Test-only audit of fresh driver creation and queries on reused Neo4j connections."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from functools import wraps
from inspect import iscoroutinefunction, isfunction
from pathlib import Path
from types import FrameType
from typing import Any
from urllib.parse import urlsplit

import neo4j
import pytest

from menhir.infrastructure.graph_backend import GraphBackend
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.neo4j_backend import Neo4jBackend

logger = logging.getLogger("menhir.graph_boundary_audit")
_ROOT = Path(__file__).resolve().parents[3]
_APPLICATION_MODULES = tuple(f"menhir.{name}." for name in ("api", "cli", "core", "mcp", "services", "explorer"))


class UnroutedNeo4jQuery(RuntimeError):
    """A query tried to reuse a connection outside a named backend operation."""


@dataclass(frozen=True, slots=True)
class GraphBoundaryFinding:
    kind: str
    api: str
    source: str
    caller: str


def _call_frames() -> Iterator[FrameType]:
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        yield frame
        frame = frame.f_back


def _module(frame: FrameType) -> str:
    return frame.f_globals.get("__name__", "")


def _location(frame: FrameType) -> str:
    path = Path(frame.f_code.co_filename)
    relative = path.relative_to(_ROOT) if path.is_relative_to(_ROOT) else Path(path.name)
    return f"{relative.as_posix()}:{frame.f_lineno} ({frame.f_code.co_name})"


class Neo4jBoundaryAudit:
    """Record bypasses while an in-process workload uses a single disposable Neo4j instance."""

    def __init__(self, uri: str, user: str, stale_password: str) -> None:
        self.findings: list[GraphBoundaryFinding] = []
        self.block_raw_queries = False
        self._endpoint = self._address(uri)
        self._stale_auth = (user, stale_password)
        self._backend_stores: dict[int, Neo4jRepository] = {}
        self._backend_collaborators: dict[int, object] = {}

    @staticmethod
    def _address(uri: str) -> tuple[str | None, int]:
        url = urlsplit(uri)
        return url.hostname, url.port or 7687

    def append_report(self, path: Path) -> None:
        with path.open("a", encoding="utf-8") as report:
            for event in self.findings:
                report.write(json.dumps(asdict(event)) + "\n")

    def _record(self, kind: str, api: str, frames: list[FrameType]) -> GraphBoundaryFinding:
        relevant = [
            frame for frame in frames
            if _module(frame).startswith("menhir.") and _module(frame) != "menhir.infrastructure.neo4j"
        ]
        if not relevant:
            relevant = [frame for frame in frames if _module(frame).startswith(("test_", "tests."))]
            relevant = [frame for frame in relevant if _module(frame) != __name__]
        source = relevant[0] if relevant else frames[0]
        caller = next((frame for frame in relevant if _module(frame).startswith(_APPLICATION_MODULES)), None)
        if caller is None:
            caller = next((frame for frame in relevant if _module(frame) == "menhir.infrastructure.memory_graph_adapter"), source)
        event = GraphBoundaryFinding(kind, api, _location(source), _location(caller))
        self.findings.append(event)
        logger.warning("%s api=%s source=%s caller=%s", event.kind, event.api, event.source, event.caller)
        return event

    def _observe_query(self, api: str) -> None:
        frames = list(_call_frames())
        for frame in frames:
            owner = frame.f_locals.get("self")
            if isinstance(owner, GraphBackend) or id(owner) in self._backend_collaborators:
                return
            if _module(frame) == "menhir.infrastructure.neo4j_backend" and frame.f_code.co_name == "_probe_connection":
                return
        event = self._record("unrouted_query", api, frames)
        if self.block_raw_queries:
            raise UnroutedNeo4jQuery(event.source)

    def _driver_factory(self, api: str, original: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(original)
        def create(uri: str, *, auth: Any = None, **kwargs: Any) -> Any:
            if self._address(uri) == self._endpoint:
                frames = list(_call_frames())
                routed = any(
                    id(frame.f_locals.get("self")) in self._backend_stores
                    or (
                        _module(frame) == "menhir.infrastructure.neo4j_backend"
                        and frame.f_code.co_name in {"_probe_connection", "build_graphiti_driver"}
                    )
                    for frame in frames
                )
                if not routed:
                    self._record("unrouted_connection", api, frames)
                    auth = self._stale_auth
            return original(uri, auth=auth, **kwargs)

        return create

    def _query_method(self, api: str, original: Callable[..., Any]) -> Callable[..., Any]:
        if iscoroutinefunction(original):
            @wraps(original)
            async def execute(*args: Any, **kwargs: Any) -> Any:
                self._observe_query(api)
                return await original(*args, **kwargs)

            return execute

        @wraps(original)
        def execute(*args: Any, **kwargs: Any) -> Any:
            self._observe_query(api)
            return original(*args, **kwargs)

        return execute

    def _backend_method(self, original: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(original)
        def operation(*args: Any, **kwargs: Any) -> Any:
            result = original(*args, **kwargs)
            if original.__name__ == "build_graphiti_driver" or (
                type(result).__module__.startswith("menhir.infrastructure.")
                and not isinstance(result, Neo4jRepository)
            ):
                self._backend_collaborators[id(result)] = result
            return result

        return operation

    @contextmanager
    def installed(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[Neo4jBoundaryAudit]:
        """Install before assembling fresh drivers. Keep setup and teardown queries outside this scope."""
        original_init = Neo4jRepository.__init__

        @wraps(original_init)
        def init(store: Neo4jRepository, *args: Any, **kwargs: Any) -> None:
            original_init(store, *args, **kwargs)
            if any(
                _module(frame) == "menhir.infrastructure.graph_backend" and frame.f_code.co_name == "open_graph_store"
                for frame in _call_frames()
            ):
                self._backend_stores[id(store)] = store

        with monkeypatch.context() as patch:
            patch.setattr(Neo4jRepository, "__init__", init)
            for backend in (GraphBackend, Neo4jBackend):
                for name, operation in vars(backend).items():
                    if not name.startswith("_") and isfunction(operation):
                        patch.setattr(backend, name, self._backend_method(operation))
            for factory in (neo4j.GraphDatabase, neo4j.AsyncGraphDatabase):
                patch.setattr(factory, "driver", staticmethod(self._driver_factory(factory.__name__, factory.driver)))
            for runner in (
                neo4j.Session,
                neo4j.Transaction,
                neo4j.ManagedTransaction,
                neo4j.AsyncSession,
                neo4j.AsyncTransaction,
                neo4j.AsyncManagedTransaction,
            ):
                patch.setattr(runner, "run", self._query_method(runner.__name__, runner.run))
            yield self
