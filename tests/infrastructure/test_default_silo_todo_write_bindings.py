"""Separate the stored TODO scope from the scope used by existing callers."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from menhir.infrastructure import todo_repository_create as neo4j_writer
from menhir.infrastructure.falkor_backend import todos_and_artifacts_todo_create as falkor_writer
from menhir.infrastructure.falkor_backend.todos_and_artifacts import FalkorTodoRepository
from menhir.infrastructure.todo_repository import TodoRepository
from tests._erasure_fence_fakes import admit_copies

NOW = "2026-01-02T03:04:05+00:00"
TODO_ID = "fixture-todo"
REMINDER_ID = "fixture-reminder"
PROJECT = "FixtureProject"
PATH = "src/demo.py"
DUE = "2026-01-05"
CONTENT = "Review the fixture parser"

CASES = [
    pytest.param({}, "default", "", id="omitted"),
    pytest.param({"namespace": None}, "default", "", id="null"),
    pytest.param({"namespace": ""}, "default", "", id="blank"),
    pytest.param({"namespace": " \t "}, "default", "", id="whitespace"),
    pytest.param({"namespace": "default"}, "default", "", id="logical-default"),
    pytest.param({"namespace": " default "}, "default", "", id="padded-default"),
    pytest.param({"namespace": "DEFAULT"}, "DEFAULT", "DEFAULT", id="case-sensitive"),
    pytest.param({"namespace": "Mixed-Case"}, "Mixed-Case", "Mixed-Case", id="named"),
    pytest.param({"namespace": " Fixture Team "}, "Fixture Team", "Fixture Team", id="padded-named"),
]


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        admit_copies(self)

    def execute(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        snapshot = dict(params)
        if "rows" in snapshot:
            snapshot["rows"] = [dict(row) for row in snapshot["rows"]]
        self.calls.append((query, snapshot))
        if "RETURN DISTINCT e.structure_project AS p" in query:
            return [{"p": PROJECT}]
        if "CREATE (t)-[:HAS_LOCATION]->(l:TodoLocation)" in query:
            return [{
                "ordinal": 0, "project": PROJECT, "path": PATH, "resolution_status": "resolved",
                "linked_project": PROJECT, "linked_path": PATH,
            }]
        if "MERGE (n:Todo {uuid: $uuid})" in query:
            return [{"uuid": TODO_ID}]
        assert "MERGE (t)-[:HAS_REMINDER]->(r)" in query, query
        return []


class _FixedClock:
    @staticmethod
    def now(tz: Any) -> datetime:
        return datetime.fromisoformat(NOW).astimezone(tz)


def _record_create(
    monkeypatch: pytest.MonkeyPatch, engine: str, scope_input: dict[str, str | None],
) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]:
    recorder = _Recorder()
    ids = iter((TODO_ID, REMINDER_ID))
    repo: TodoRepository | FalkorTodoRepository
    if engine == "neo4j":
        writer = neo4j_writer
        repo = TodoRepository(recorder)
        monkeypatch.setattr(writer, "datetime", _FixedClock)
    else:
        writer = falkor_writer
        repo = FalkorTodoRepository(recorder)
        monkeypatch.setattr(writer, "falkor_now", lambda: NOW)
    monkeypatch.setattr(writer, "uuid4", lambda: next(ids))
    monkeypatch.setattr(writer, "default_workspace_marker", lambda: "fixture-workspace")
    result = repo.create_todo(
        content=CONTENT, code_ref=f"{PATH}:12", structure_project=PROJECT, due_date=DUE, **scope_input,
    )
    return result, recorder.calls


def _assert_neo4j_bindings(
    result: dict[str, Any], calls: list[tuple[str, dict[str, Any]]], logical: str, group_id: str,
) -> None:
    (projects_query, projects), (todo_query, todo), (reminder_query, reminder), (location_query, location) = calls
    assert "MERGE (n:Todo {uuid: $uuid})" in todo_query
    assert "n.namespace" in todo_query and "$namespace" in todo_query
    assert "n.group_id" not in todo_query
    assert "MERGE (r:Entity {uuid: $r_uuid})" in reminder_query
    assert "RETURN DISTINCT e.structure_project AS p" in projects_query
    assert "CREATE (t)-[:HAS_LOCATION]->(l:TodoLocation)" in location_query
    assert todo == {
        "uuid": TODO_ID, "content": CONTENT, "code_ref": f"{PATH}:12", "priority": "normal",
        "source": "claude-code", "namespace": logical, "due_date": DUE, "now": NOW,
    }
    assert reminder == {
        "todo_uuid": TODO_ID, "r_uuid": REMINDER_ID, "r_name": CONTENT, "content": CONTENT,
        "due_date": DUE, "source": "claude-code", "now": NOW,
        "r_group_id": group_id, "r_namespace": logical,
    }
    assert projects == {"namespace": logical, "default_namespace": "default"}
    assert location["namespace"] == logical
    assert location["default_namespace"] == "default"
    assert location["uuid"] == TODO_ID
    assert result["uuid"] == TODO_ID and result["reminder_uuid"] == REMINDER_ID
    assert result["namespace"] == logical and result["linked_file_path"] == PATH


def _assert_falkor_bindings(
    result: dict[str, Any], calls: list[tuple[str, dict[str, Any]]], logical: str, group_id: str,
) -> None:
    (projects_query, projects), (statement_query, statement) = calls
    assert "MERGE (n:Todo {uuid: $uuid})" in statement_query
    assert "n.namespace" in statement_query and "$namespace" in statement_query
    assert "n.group_id" not in statement_query
    assert "MERGE (r:Entity {uuid: $r_uuid})" in statement_query
    assert "RETURN DISTINCT e.structure_project AS p" in projects_query
    assert "CREATE (t)-[:HAS_LOCATION]->(l:TodoLocation)" in statement_query
    assert {key: value for key, value in statement.items() if key != "rows"} == {
        "uuid": TODO_ID, "content": CONTENT, "code_ref": f"{PATH}:12", "priority": "normal",
        "source": "claude-code", "namespace": logical, "due_date": DUE, "now": NOW,
        "r_uuid": REMINDER_ID, "r_name": CONTENT, "r_group_id": group_id,
        "location_namespace": logical, "default_namespace": "default",
    }
    assert [row["path"] for row in statement["rows"]] == [PATH]
    assert projects == {"namespace": logical, "default_namespace": "default"}
    assert result["uuid"] == TODO_ID and result["reminder_uuid"] == REMINDER_ID
    assert result["namespace"] == logical and result["linked_file_path"] == PATH


@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
@pytest.mark.parametrize(("scope_input", "logical", "group_id"), CASES)
def test_todo_create_keeps_current_scope_bindings(
    monkeypatch: pytest.MonkeyPatch, engine: str, scope_input: dict[str, str | None],
    logical: str, group_id: str,
) -> None:
    result, calls = _record_create(monkeypatch, engine, scope_input)
    if engine == "neo4j":
        _assert_neo4j_bindings(result, calls, logical, group_id)
    else:
        _assert_falkor_bindings(result, calls, logical, group_id)


@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
def test_only_persisted_todo_and_reminder_properties_use_the_stamp_encoder(
    monkeypatch: pytest.MonkeyPatch, engine: str,
) -> None:
    writer = neo4j_writer if engine == "neo4j" else falkor_writer
    inputs: list[str] = []

    def synthetic_stamp(namespace: str) -> str:
        inputs.append(namespace)
        return "fixture-physical-stamp"

    monkeypatch.setattr(writer, "stamped_namespace", synthetic_stamp)
    result, calls = _record_create(monkeypatch, engine, {"namespace": " default "})
    assert inputs == ["default", "default"]
    if engine == "neo4j":
        (_, projects), (_, todo), (_, reminder), (_, locations) = calls
        assert todo["namespace"] == reminder["r_namespace"] == "fixture-physical-stamp"
        assert reminder["r_group_id"] == ""
        assert result["namespace"] == projects["namespace"] == locations["namespace"] == "default"
    else:
        (_, projects), (_, statement) = calls
        assert statement["namespace"] == "fixture-physical-stamp"
        assert statement["r_group_id"] == ""
        assert (
            result["namespace"] == projects["namespace"] == statement["location_namespace"]
            == "default"
        )
