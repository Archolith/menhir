"""Offline parity checks for Falkor TodoRepository close operations.

Mirrors tests/test_todo.py (the Neo4j TodoRepository) with a recording stub:
close_todo and close_stale_todos complete linked open TEMPORAL reminders in the
same statement, return Neo4j-shaped preview fields, clamp the stale threshold, and
keep the namespace filter.
"""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.namespace import normalize_namespace, tenant_scope_params
from tests._erasure_fence_fakes import admit_copies
from menhir.infrastructure.falkor_backend.todos_and_artifacts import FalkorTodoRepository
from menhir.infrastructure.todo_repository import TodoRepository

pytestmark = pytest.mark.unit


class _StubFalkor:
    def __init__(self, responses: list[list[dict[str, Any]]] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[tuple[str, dict[str, Any]]] = []
        admit_copies(self)

    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((query, params or {}))
        return self.responses.pop(0) if self.responses else []


def _falkor(
    responses: list[list[dict[str, Any]]] | None = None,
) -> tuple[FalkorTodoRepository, _StubFalkor]:
    stub = _StubFalkor(responses)
    return FalkorTodoRepository(stub), stub


def test_close_todo_closes_and_completes_reminder_in_one_statement() -> None:
    repo, stub = _falkor([[{ "closed": 1 }]])

    assert repo.close_todo("t-1", namespace="alpha") is True

    assert len(stub.calls) == 1
    query, params = stub.calls[0]
    assert "MATCH (n:Todo {uuid: $uuid})" in query
    assert "n.status = 'open'" in query
    assert "SET n.status = 'closed', n.closed_at = $now" in query
    assert "WITH n" in query
    assert "OPTIONAL MATCH (n)-[:HAS_REMINDER]->(r:Entity {type: 'TEMPORAL'})" in query
    assert "SET r.status = 'completed', r.last_accessed = $now" in query
    assert "RETURN count(n) AS closed" in query
    assert params["uuid"] == "t-1"
    assert params["tenant_namespaces"] == ["alpha"]
    assert "now" in params
    assert "datetime()" not in query
    assert "duration(" not in query


def test_close_todo_returns_false_when_nothing_closed() -> None:
    repo, stub = _falkor([[]])

    assert repo.close_todo("missing") is False
    assert repo.close_todo("already-closed", namespace="beta") is False

    assert len(stub.calls) == 2
    assert stub.calls[0][1]["tenant_namespaces"] is None
    assert stub.calls[1][1]["tenant_namespaces"] == ["beta"]
    for query, _ in stub.calls:
        assert "HAS_REMINDER" in query


def test_close_todo_preserves_namespace_filter() -> None:
    repo, stub = _falkor([[{ "closed": 1 }]])

    repo.close_todo("t-1", namespace="default")

    assert stub.calls[0][1]["tenant_namespaces"] == ["default", ""]
    assert "n.namespace IN $tenant_namespaces" in stub.calls[0][0]


def test_close_stale_todos_default_is_sixty_days() -> None:
    repo, stub = _falkor([[]])

    result = repo.close_stale_todos()

    assert result == {
        "dry_run": True,
        "closed_count": 0,
        "preview_count": 0,
        "preview": [],
        "older_than_days": 60,
    }
    assert "stale_count" not in result
    query, params = stub.calls[0]
    assert "$cutoff" in query
    assert "toString(n.created_at) <= $cutoff" in query
    assert params["tenant_namespaces"] is None


@pytest.mark.parametrize("older_than_days,expected", [(0, 1), (60, 60), (400, 365)])
def test_close_stale_todos_clamps_threshold(
    older_than_days: int, expected: int
) -> None:
    repo, stub = _falkor([[]])

    result = repo.close_stale_todos(older_than_days=older_than_days)

    assert result["older_than_days"] == expected
    assert stub.calls[-1][1]["cutoff"]


def test_close_stale_todos_dry_run_previews_without_closing() -> None:
    repo, stub = _falkor([[{ "uuid": "t1" }, { "uuid": "t2" }]])

    result = repo.close_stale_todos(older_than_days=90, dry_run=True, namespace="beta")

    assert result == {
        "dry_run": True,
        "closed_count": 0,
        "preview_count": 2,
        "preview": ["t1", "t2"],
        "older_than_days": 90,
    }
    assert len(stub.calls) == 1
    query, params = stub.calls[0]
    assert "SET n.status" not in query
    assert "toString(n.created_at) <= $cutoff" in query
    assert params["tenant_namespaces"] == ["beta"]
    assert "n.namespace IN $tenant_namespaces" in query


def test_close_stale_todos_returns_actual_modified_count() -> None:
    repo, stub = _falkor(
        [[{ "uuid": "t1" }, { "uuid": "t2" }, { "uuid": "t3" }], [{ "closed": 2 }]]
    )

    result = repo.close_stale_todos(older_than_days=60, dry_run=False)

    assert result == {
        "dry_run": False,
        "closed_count": 2,
        "preview_count": 3,
        "preview": ["t1", "t2", "t3"],
        "older_than_days": 60,
    }
    assert len(stub.calls) == 2
    close_query, close_params = stub.calls[1]
    assert close_params["uuids"] == ["t1", "t2", "t3"]
    assert close_params["tenant_namespaces"] is None
    assert "MATCH (n:Todo)" in close_query
    assert "n.uuid IN $uuids" in close_query
    assert "n.status = 'open'" in close_query
    assert "SET n.status = 'closed', n.closed_at = $now" in close_query
    assert "WITH n" in close_query
    assert "OPTIONAL MATCH (n)-[:HAS_REMINDER]->(r:Entity {type: 'TEMPORAL'})" in close_query
    assert "SET r.status = 'completed', r.last_accessed = $now" in close_query
    assert "RETURN count(DISTINCT n) AS closed" in close_query


def test_close_stale_todos_bulk_close_preserves_namespace_filter() -> None:
    repo, stub = _falkor([[{ "uuid": "t1" }], [{ "closed": 1 }]])

    repo.close_stale_todos(older_than_days=60, dry_run=False, namespace="alpha")

    assert len(stub.calls) == 2
    for query, params in stub.calls:
        assert params["tenant_namespaces"] == ["alpha"]
        assert "n.namespace IN $tenant_namespaces" in query
    close_query = stub.calls[1][0]
    assert "OPTIONAL MATCH (n)-[:HAS_REMINDER]->(r:Entity {type: 'TEMPORAL'})" in close_query
    assert "SET r.status = 'completed', r.last_accessed = $now" in close_query


def test_create_todo_location_query_preserves_invalid_line_range_marker() -> None:
    """The HAS_LOCATION CASE keeps row.unresolved_reason for a resolved row.

    A resolved location may still carry ``invalid_line_range`` (zero/reversed line
    numbers keep the file reference). The CASE must fall through to
    ``row.unresolved_reason`` when exactly one candidate matches, so the marker
    survives; ``file_not_found`` and ``ambiguous_file`` still win.
    """
    repo, stub = _falkor()

    repo.create_todo(content="Fix handler", code_ref="src/api/routes.py:0")

    location_query, _ = stub.calls[-1]
    # The CASE must keep row.unresolved_reason when exactly one candidate matches,
    # so a resolved location's invalid_line_range marker survives; file_not_found
    # and ambiguous_file still win above it.
    assert "WHEN candidate_count = 0 THEN 'file_not_found'" in location_query
    assert "WHEN candidate_count > 1 THEN 'ambiguous_file'" in location_query
    assert "ELSE row.unresolved_reason END" in location_query


class _WriteTx:
    def __init__(self, store: _FalkorWriteStore) -> None:
        self._store = store

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kw: Any
    ) -> list[dict[str, Any]]:
        return self._store.execute(query, params)


class _FalkorWriteStore:
    """Falkor-shaped store that records statements and answers CREATED_FROM rows."""

    cypher_engine = "falkor"

    def __init__(
        self,
        episode_responses: list[list[dict[str, Any]]] | None = None,
        *,
        runs: int = 1,
    ) -> None:
        self.episode_responses = list(episode_responses or [[]])
        self.runs = runs
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.execute_write_calls = 0
        self.fence_locks = SimpleNamespace(hold=lambda keys: nullcontext())

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kw: Any
    ) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        if "CREATED_FROM" in query:
            return self.episode_responses.pop(0) if self.episode_responses else []
        return []

    def execute_write(self, work: Any, **_kw: Any) -> Any:
        self.execute_write_calls += 1
        tx = _WriteTx(self)
        result: Any = None
        for _ in range(self.runs):
            result = work(tx)
        return result


def _write_repo(
    episode_responses: list[list[dict[str, Any]]] | None = None,
    *,
    runs: int = 1,
) -> tuple[FalkorTodoRepository, _FalkorWriteStore]:
    store = _FalkorWriteStore(episode_responses, runs=runs)
    admit_copies(store)
    return FalkorTodoRepository(store), store


def _created_from_call(store: _FalkorWriteStore) -> tuple[str, dict[str, Any]]:
    return next((query, params) for query, params in store.calls if "CREATED_FROM" in query)


def test_create_todo_reports_linked_when_row_returned() -> None:
    repo, store = _write_repo([[{"episode_uuid": "episode-1"}]])

    result = repo.create_todo(
        "link me", episode_uuid="episode-1", namespace="team"
    )

    assert result["episode_linked"] is True
    query, _ = _created_from_call(store)
    assert "ep.uuid AS linked_episode_uuid" in query
    assert query.rstrip().endswith("linked_episode_uuid AS episode_uuid")


def test_create_todo_reports_unlinked_when_no_row_and_todo_merged() -> None:
    repo, store = _write_repo([[]])

    result = repo.create_todo(
        "link me", episode_uuid="episode-1", namespace="team"
    )

    assert result["episode_linked"] is False
    todo_query, todo_params = store.calls[0]
    assert "MERGE (n:Todo" in todo_query
    assert todo_params["uuid"] == result["uuid"]


def test_create_todo_link_statement_params_scope_to_todo_namespace() -> None:
    repo, store = _write_repo([[{"episode_uuid": "episode-1"}]])

    result = repo.create_todo(
        "link me", episode_uuid="episode-1", namespace="team"
    )

    _, params = _created_from_call(store)
    scope = tenant_scope_params(normalize_namespace("team"))
    expected = {"uuid": result["uuid"], "ep": "episode-1", **scope}
    assert {key: params[key] for key in expected} == expected
    # The link shares its statement with the todo; nothing beyond the todo's own values is sent.
    todo_keys = {"content", "code_ref", "priority", "source", "namespace", "due_date", "now"}
    assert set(params) == set(expected) | todo_keys
    assert params["namespace"] == "team"


def test_create_todo_blank_content_refuses_with_no_statement_run() -> None:
    repo, store = _write_repo([[]])

    with pytest.raises(ValueError):
        repo.create_todo("   ", episode_uuid="episode-1")

    assert store.calls == []
    assert store.execute_write_calls == 0


class _RerunStore(_FalkorWriteStore):
    """Non-native store whose execute_write runs work twice, finding the episode once."""

    cypher_engine = "neo4j"


def test_create_todo_rerun_finding_no_episode_reports_unlinked() -> None:
    store = _RerunStore([[{"episode_uuid": "episode-1"}], []], runs=2)
    write_twice = store.execute_write
    admit_copies(store)
    store.execute_write = write_twice
    repo = FalkorTodoRepository(store)

    result = repo.create_todo(
        "link me", episode_uuid="episode-1", namespace="team"
    )

    assert result["episode_linked"] is False
    assert store.execute_write_calls == 1
    assert len([query for query, _ in store.calls if "CREATED_FROM" in query]) == 2


def test_neo4j_create_todo_rerun_finding_no_episode_reports_unlinked() -> None:
    store = _RerunStore([[{"episode_uuid": "episode-1"}], []], runs=2)
    repo = TodoRepository(store)

    result = repo.create_todo(
        content="link me", episode_uuid="episode-1", namespace="team"
    )

    assert result["episode_linked"] is False
    assert store.execute_write_calls == 1
    assert len([query for query, _ in store.calls if "CREATED_FROM" in query]) == 2
