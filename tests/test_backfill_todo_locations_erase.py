"""The todo-location backfill goes through the erase write admission (ADR 0028), offline."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.erasure_fence import fence_lock_cypher
from menhir.infrastructure.publish_fence import COPY_RECHECK_CYPHER
from scripts import backfill_todo_locations as backfill

pytestmark = [pytest.mark.unit]


class _Graph:
    """Two todos, one in a namespace being erased; records writes made inside a transaction."""

    def __init__(self) -> None:
        self.admitted: list[tuple[str, dict[str, Any]]] = []
        self.outside: list[str] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any) -> list:
        if "RETURN t.uuid AS uuid" in query:
            assert "t.namespace AS namespace" in query
            return [
                {"uuid": "t-busy", "code_ref": "src/a.py", "namespace": "busy", "current": []},
                {"uuid": "t-free", "code_ref": "src/b.py", "namespace": None, "current": []},
            ]
        if "DETACH DELETE" in query or "CREATE (t)" in query:
            self.outside.append(query)
        return []

    def execute_write(self, work: Any, **_kw: Any) -> Any:
        return work(SimpleNamespace(execute=self._in_transaction))

    def _in_transaction(self, query: str, params: dict[str, Any] | None = None, **_kw: Any) -> list:
        params = params or {}
        if query == fence_lock_cypher("$namespace_key"):
            return []
        if query == COPY_RECHECK_CYPHER:
            busy = int(params["namespace_key"] == "busy")
            return [{"epoch": 0, "erasing_ops": busy, "marked": []}]
        self.admitted.append((query, params))
        return []


def test_a_todo_in_a_namespace_being_erased_is_skipped_and_the_rest_are_written(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    graph = _Graph()
    settings = SimpleNamespace(
        neo4j_uri="bolt://unused", neo4j_user="", neo4j_password="", neo4j_database="neo4j"
    )
    monkeypatch.setattr(backfill, "load_dotenv", lambda: None)
    monkeypatch.setattr(backfill, "MemorySettings", SimpleNamespace(from_env=lambda: settings))
    monkeypatch.setattr(backfill, "Neo4jRepository", lambda **_kw: graph)

    assert backfill.main(["--apply"]) == 0

    assert graph.outside == []
    assert [params["uuid"] for _, params in graph.admitted] == ["t-free", "t-free"]
    assert "DETACH DELETE" in graph.admitted[0][0] and "CREATE (t)" in graph.admitted[1][0]
    out = capsys.readouterr().out
    assert "skipped todo t-busy: erase_in_progress" in out
    assert "applied: 1 locations across 1 todos" in out
