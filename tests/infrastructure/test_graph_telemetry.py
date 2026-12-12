"""Graph execution telemetry at the store boundary (#1257).

One DEBUG record per ``execute`` carrying backend, operation, query
fingerprint, outcome and row count -- and never the query text or parameters.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from menhir.infrastructure.graph_telemetry import (
    current_graph_operation,
    graph_operation_scope,
    query_fingerprint,
)

pytestmark = pytest.mark.unit

_LOGGER = "menhir.infrastructure.graph_telemetry"


def test_fingerprint_is_stable_and_content_free() -> None:
    query = "MATCH (n:Entity {uuid: $uuid}) RETURN n"
    assert query_fingerprint(query) == query_fingerprint(query)
    assert len(query_fingerprint(query)) == 16
    assert query_fingerprint(query) != query_fingerprint(query + " ")


def test_operation_scope_nests_and_restores() -> None:
    assert current_graph_operation() == "store.execute"
    with graph_operation_scope("todos.close"):
        assert current_graph_operation() == "todos.close"
        with graph_operation_scope("candidates.create"):
            assert current_graph_operation() == "candidates.create"
        assert current_graph_operation() == "todos.close"
    assert current_graph_operation() == "store.execute"


class _Record:
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def data(self) -> dict[str, Any]:
        return dict(self._data)


class _FakeSession:
    def __init__(self, records: list[_Record] | None = None, exc: Exception | None = None) -> None:
        self._records = records or []
        self._exc = exc

    def run(self, _query: Any, **_params: Any) -> list[_Record]:
        if self._exc is not None:
            raise self._exc
        return list(self._records)

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *_args: Any) -> None:
        return None


class _FakeDriver:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    def session(self, database: str | None = None) -> _FakeSession:
        return self._session


def _neo_repo(session: _FakeSession) -> Any:
    from menhir.infrastructure.neo4j import Neo4jRepository

    repo = object.__new__(Neo4jRepository)
    repo.database = "testdb"
    repo._get_driver = lambda: _FakeDriver(session)  # type: ignore[method-assign]
    return repo


def test_neo4j_execute_logs_success_without_query_or_params(
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo = _neo_repo(_FakeSession(records=[_Record({"uuid": "u1"})]))
    secret = "PARAM-SECRET-VALUE"

    with caplog.at_level(logging.DEBUG, logger=_LOGGER), graph_operation_scope("todos.close"):
        rows = repo.execute("RETURN $uuid AS uuid", {"uuid": secret})

    assert rows == [{"uuid": "u1"}]
    messages = [r.getMessage() for r in caplog.records if "graph_execute" in r.getMessage()]
    assert len(messages) == 1
    message = messages[0]
    assert "backend=neo4j" in message
    assert "operation=todos.close" in message
    assert f"fingerprint={query_fingerprint('RETURN $uuid AS uuid')}" in message
    assert "outcome=success" in message
    assert "rows=1" in message
    assert secret not in message
    assert "RETURN $uuid" not in message


def test_neo4j_execute_logs_error_class_without_leaking(
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo = _neo_repo(_FakeSession(exc=RuntimeError("boom PARAM-SECRET-VALUE")))

    with caplog.at_level(logging.DEBUG, logger=_LOGGER), pytest.raises(RuntimeError):
        repo.execute("RETURN $uuid AS uuid", {"uuid": "PARAM-SECRET-VALUE"})

    messages = [r.getMessage() for r in caplog.records if "graph_execute" in r.getMessage()]
    assert len(messages) == 1
    assert "outcome=error" in messages[0]
    assert "error=RuntimeError" in messages[0]
    assert "PARAM-SECRET-VALUE" not in messages[0]
    assert "boom" not in messages[0]


class _FakeFalkorResult:
    header = [(0, "uuid")]
    result_set = [("u1",), ("u2",)]


class _FakeGraph:
    def __init__(self, exc: Exception | None = None) -> None:
        self._exc = exc

    def query(self, _query: str, _params: Any, timeout: Any = None) -> _FakeFalkorResult:
        if self._exc is not None:
            raise self._exc
        return _FakeFalkorResult()


def _falkor_repo(graph: _FakeGraph) -> Any:
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = object.__new__(FalkorLiteRepository)
    repo.database = "testdb"

    class _Db:
        def select_graph(self, _name: str) -> _FakeGraph:
            return graph

    repo._get_db = lambda: _Db()  # type: ignore[method-assign]
    return repo


def test_falkor_execute_logs_success_and_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo = _falkor_repo(_FakeGraph())
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        rows = repo.execute("MATCH (n) RETURN n.uuid AS uuid", {"uuid": "PARAM-SECRET-VALUE"})

    assert rows == [{"uuid": "u1"}, {"uuid": "u2"}]
    messages = [r.getMessage() for r in caplog.records if "graph_execute" in r.getMessage()]
    assert len(messages) == 1
    assert "backend=falkor" in messages[0]
    assert "operation=store.execute" in messages[0]
    assert "outcome=success" in messages[0]
    assert "rows=2" in messages[0]
    assert "PARAM-SECRET-VALUE" not in messages[0]

    failing = _falkor_repo(_FakeGraph(exc=RuntimeError("socket lost PARAM-SECRET-VALUE")))
    with caplog.at_level(logging.DEBUG, logger=_LOGGER), pytest.raises(RuntimeError):
        failing.execute("MATCH (n) RETURN n.uuid AS uuid", {})
    messages = [r.getMessage() for r in caplog.records if "graph_execute" in r.getMessage()]
    assert len(messages) == 2
    assert "outcome=error" in messages[1]
    assert "error=RuntimeError" in messages[1]
    assert "PARAM-SECRET-VALUE" not in messages[1]
    assert "socket lost" not in messages[1]


@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
def test_repository_publishes_operation(engine: str) -> None:
    from unittest.mock import MagicMock

    from menhir.infrastructure.falkor_backend import FalkorBackend
    from menhir.infrastructure.neo4j_backend import Neo4jBackend

    store = MagicMock()
    observed = []

    def execute(*args: object, **kwargs: object) -> list[dict[str, Any]]:
        observed.append(current_graph_operation())
        return []

    store.execute.side_effect = execute
    backend = Neo4jBackend(store) if engine == "neo4j" else FalkorBackend(store)
    with graph_operation_scope("outer"):
        assert not backend.artifacts().promote_artifact("no-evidence")
        assert current_graph_operation() == "outer"
    assert observed == ["artifacts.promote_artifact"]
    assert store.execute.call_args.args[1]["trusted_confidence"] == 0.9


def test_telemetry_is_best_effort() -> None:
    from unittest.mock import patch

    from menhir.infrastructure import graph_telemetry as telemetry

    with (
        patch.object(telemetry, "logger") as log,
        patch.object(telemetry, "query_fingerprint") as fingerprint,
    ):
        log.isEnabledFor.return_value = False
        telemetry.log_graph_execution("neo4j", "query", "ok")
        fingerprint.assert_not_called()
        log.isEnabledFor.return_value = True
        log.debug.side_effect = RuntimeError("broken logging sink")
        telemetry.log_graph_execution("neo4j", "query", "ok")
        log.debug.assert_called_once()
