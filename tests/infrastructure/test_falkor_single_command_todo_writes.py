"""Falkor's one-statement todo write, alongside the unchanged Neo4j statements."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
from menhir.domain.todo_location import code_ref_file_predicate
from menhir.infrastructure import todo_repository_create as neo4j_writer
from menhir.infrastructure.falkor_backend import todos_and_artifacts_todo_create as falkor_writer
from menhir.infrastructure.falkor_backend.todos_and_artifacts import FalkorTodoRepository
from menhir.infrastructure.publish_fence import (
    COPY_ERASED_KEY_CYPHER,
    COPY_FLAGGED_CYPHER,
    COPY_RECHECK_CYPHER,
    fence_lock_cypher,
)
from menhir.infrastructure.todo_repository import TodoRepository
from tests._erasure_fence_fakes import admit_copies

pytestmark = [pytest.mark.unit]

NOW = "2026-01-02T03:04:05+00:00"
TODO_ID = "fixture-todo"
REMINDER_ID = "fixture-reminder"
EPISODE = "fixture-episode"
PROJECT = "FixtureProject"
RETURNED_PROJECT = "ReturnedProject"
PATH = "src/demo.py"
RETURNED_PATH = "returned/demo.py"
LINKED_PATH = "linked/demo.py"
DUE = "2026-01-05"
CONTENT = "Review the fixture parser"
SENTINEL = "fixture-physical-stamp"

LOCATION_ROW = {
    "ordinal": 0,
    "project": RETURNED_PROJECT,
    "path": RETURNED_PATH,
    "resolution_status": "resolved",
    "unresolved_reason": None,
    "candidate_count": 1,
    "linked_path": LINKED_PATH,
    "linked_project": RETURNED_PROJECT,
    "episode_uuid": EPISODE,
}

_NEO4J_TODO_STATEMENT = """
                // CF-158 criterion 1. `:Todo.uuid` carries no uniqueness constraint either
                // (verified against the disposable instance: 13 constraints, none on this
                // label), so this is the same hazard as the :Entity and :Episodic writes. It also
                // matters to the reminder statement below: that one MERGEs its HAS_REMINDER edge,
                // and an edge MERGE cannot stay single if the :Todo it hangs off duplicates
                // first.
                MERGE (n:Todo {uuid: $uuid})
                ON CREATE SET
                    n.content    = $content,
                    n.code_ref   = $code_ref,
                    n.priority   = $priority,
                    n.status     = 'open',
                    n.source     = $source,
                    n.created_at = $now,
                    n.closed_at  = null,
                    n.due_date   = $due_date,
                    n.namespace  = $namespace
                """

_NEO4J_REMINDER_STATEMENT = """
                    MATCH (t:Todo {uuid: $todo_uuid})
                    // CF-158 criterion 1: see `temporal_repository.create_temporal_memory`.
                    // This reminder is the same TEMPORAL :Entity shape and inherits the same
                    // hazard -- a re-executed CREATE would leave two nodes under one uuid, on a
                    // property that cannot carry a uniqueness constraint. The edge MERGEs for the
                    // same reason: re-execution must not leave a second HAS_REMINDER between the
                    // same two nodes.
                    MERGE (r:Entity {uuid: $r_uuid})
                    ON CREATE SET
                        r.name          = $r_name,
                        r.summary       = '',
                        r.content       = $content,
                        r.group_id      = $r_group_id,
                        r.type          = 'TEMPORAL',
                        r.target_date   = $due_date,
                        r.status        = 'open',
                        r.source        = $source,
                        r.scope         = 'PERSISTENT',
                        r.namespace     = $r_namespace,
                        r.created_at    = datetime($now),
                        r.last_accessed = datetime($now),
                        r.freshness     = 'ACTIVE',
                        r.edge_count    = 0,
                        r.sharpness     = 1.0
                    MERGE (t)-[:HAS_REMINDER]->(r)
                    """

_NEO4J_CREATED_FROM_STATEMENT = f"""
                    MATCH (todo:Todo {{uuid: $todo_uuid}}), (ep:Episodic {{uuid: $episode_uuid}})
                    WHERE {tenant_scope_cypher("ep")}
                    CREATE (todo)-[:CREATED_FROM]->(ep)
                    RETURN ep.uuid AS uuid
                    """

_NEO4J_LOCATION_STATEMENT = f"""
            MATCH (t:Todo {{uuid: $uuid}})
            UNWIND $rows AS row
            OPTIONAL MATCH (f:Entity)
            WHERE row.resolution_status = 'resolved'
              AND f.structure_role IN ['file', 'entrypoint', 'config', 'test']
              AND {code_ref_file_predicate('f', 'row.path')}
              AND (row.project IS NULL OR f.structure_project = row.project)
              AND (f.namespace IS NULL OR f.namespace IN [$namespace, $default_namespace])
            WITH t, row, collect(DISTINCT f) AS candidates
            WITH t, row, candidates, size(candidates) AS candidate_count
            CREATE (t)-[:HAS_LOCATION]->(l:TodoLocation)
            SET l += row,
                l.project = CASE WHEN candidate_count = 1
                    THEN head(candidates).structure_project ELSE row.project END,
                l.path = CASE WHEN candidate_count = 1
                    THEN head(candidates).structure_path ELSE row.path END,
                l.resolution_status = CASE
                    WHEN row.resolution_status <> 'resolved' THEN row.resolution_status
                    WHEN candidate_count = 1 THEN 'resolved'
                    ELSE 'unresolved' END,
                l.unresolved_reason = CASE
                    WHEN row.resolution_status <> 'resolved' THEN row.unresolved_reason
                    WHEN candidate_count = 0 THEN 'file_not_found'
                    WHEN candidate_count > 1 THEN 'ambiguous_file'
                    ELSE row.unresolved_reason END
            FOREACH (chosen IN CASE WHEN candidate_count = 1 THEN candidates ELSE [] END |
                MERGE (t)-[:REFERENCES_FILE]->(chosen))
            RETURN row.ordinal AS ordinal,
                   l.project AS project,
                   l.path AS path,
                   l.resolution_status AS resolution_status,
                   l.unresolved_reason AS unresolved_reason,
                   candidate_count AS candidate_count,
                   CASE WHEN candidate_count = 1 THEN head(candidates).structure_path END AS linked_path,
                   CASE WHEN candidate_count = 1 THEN head(candidates).structure_project END AS linked_project
            ORDER BY ordinal
            """


class _Recorder:
    cypher_engine = "neo4j"

    def __init__(self, write_rows: list[dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.write_rows = write_rows
        if getattr(type(self), "cypher_engine", None) == "falkor":
            self.fence_locks = SimpleNamespace(hold=lambda keys: nullcontext())
        else:
            admit_copies(self)

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kw: Any
    ) -> list[dict[str, Any]]:
        snapshot = dict(params or {})
        if "rows" in snapshot:
            snapshot["rows"] = [dict(row) for row in snapshot["rows"]]
        self.calls.append((query, snapshot))
        if _is_admission_read(query):
            return self._admission_row(query)
        if _is_known_projects_read(query):
            return []
        return self._write(query)

    def _admission_row(self, query: str) -> list[dict[str, Any]]:
        if query == fence_lock_cypher("$namespace_key"):
            return []
        if query == COPY_ERASED_KEY_CYPHER:
            return [{"erased": 0}]
        if query == COPY_FLAGGED_CYPHER:
            return [{"flagged": 0}]
        return [{"epoch": 0, "erasing_ops": 0, "marked": []}]

    def _write(self, query: str) -> list[dict[str, Any]]:
        if self.write_rows is not None:
            return [dict(row) for row in self.write_rows]
        if "TodoLocation" in query:
            return [dict(LOCATION_ROW)]
        if "CREATED_FROM" in query:
            return [{"episode_uuid": EPISODE}]
        return []


class _FalkorRecorder(_Recorder):
    cypher_engine = "falkor"


class _FixedClock:
    @staticmethod
    def now(tz: Any) -> datetime:
        return datetime.fromisoformat(NOW).astimezone(tz)


def _is_admission_read(query: str) -> bool:
    return (
        query == fence_lock_cypher("$namespace_key")
        or query in (COPY_RECHECK_CYPHER, COPY_ERASED_KEY_CYPHER, COPY_FLAGGED_CYPHER)
        or ("AS erasing_ops" in query and "AS marked" in query)
    )


def _is_known_projects_read(query: str) -> bool:
    return "RETURN DISTINCT e.structure_project" in query


def _writing_calls(recorder: _Recorder) -> list[tuple[str, dict[str, Any]]]:
    return [
        (query, params)
        for query, params in recorder.calls
        if not _is_admission_read(query) and not _is_known_projects_read(query)
    ]


def _patch_falkor(monkeypatch: pytest.MonkeyPatch, *, stamped: str | None = None) -> None:
    ids = iter((TODO_ID, REMINDER_ID))
    monkeypatch.setattr(falkor_writer, "uuid4", lambda: next(ids))
    monkeypatch.setattr(falkor_writer, "falkor_now", lambda: NOW)
    monkeypatch.setattr(falkor_writer, "default_workspace_marker", lambda: "fixture-workspace")
    if stamped is not None:
        monkeypatch.setattr(falkor_writer, "stamped_namespace", lambda namespace: stamped)


def _falkor_create(
    monkeypatch: pytest.MonkeyPatch,
    write_rows: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> tuple[dict[str, Any], _FalkorRecorder]:
    _patch_falkor(monkeypatch, stamped=kwargs.pop("stamped", None))
    recorder = _FalkorRecorder(write_rows)
    result = FalkorTodoRepository(recorder).create_todo(
        content=CONTENT,
        structure_project=PROJECT,
        due_date=kwargs.pop("due_date", DUE),
        episode_uuid=kwargs.pop("episode_uuid", EPISODE),
        code_ref=kwargs.pop("code_ref", f"{PATH}:12"),
        **kwargs,
    )
    return result, recorder


def test_all_parts_send_one_statement_and_read_the_result_from_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, recorder = _falkor_create(monkeypatch)

    writing = _writing_calls(recorder)
    assert len(writing) == 1
    query, _ = writing[0]
    for marker in ("MERGE (n:Todo", "HAS_REMINDER", "CREATED_FROM", "TodoLocation"):
        assert marker in query

    assert result["episode_linked"] is True
    assert len(result["locations"]) == 1
    assert result["locations"][0]["path"] == RETURNED_PATH
    assert result["locations"][0]["project"] == RETURNED_PROJECT
    assert result["locations"][0]["resolution_status"] == "resolved"
    assert result["linked_file_path"] == LINKED_PATH
    assert result["linked_files"] == [
        {"ordinal": 0, "path": LINKED_PATH, "project": RETURNED_PROJECT}
    ]


def test_default_namespace_keeps_logical_and_stamped_scope_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, recorder = _falkor_create(monkeypatch, stamped=SENTINEL, namespace="default")

    writing = _writing_calls(recorder)
    assert len(writing) == 1
    query, params = writing[0]

    assert params["namespace"] == SENTINEL
    assert params["location_namespace"] == params["default_namespace"] == "default"
    assert "$location_namespace" in query
    assert "IN [$location_namespace, $default_namespace]" in query
    assert "IN [$namespace" not in query
    assert params["tenant_namespaces"] == tenant_scope_params("default")["tenant_namespaces"]


def test_merge_params_rejects_conflict_and_accepts_equal_values() -> None:
    with pytest.raises(ValueError, match="conflicting values for parameter 'key'"):
        falkor_writer._merge_params({"key": "one"}, {"key": "two"})
    assert falkor_writer._merge_params({"key": "one"}, {"key": "one"}) == {"key": "one"}


def test_full_create_does_not_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    result, recorder = _falkor_create(monkeypatch)

    assert len(_writing_calls(recorder)) == 1
    assert result["episode_linked"] is True


def test_parse_zero_locations_plus_episode_uses_the_plain_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(falkor_writer, "parse_code_ref", lambda *args, **kwargs: [])

    result, recorder = _falkor_create(
        monkeypatch,
        write_rows=[{"uuid": TODO_ID, "episode_uuid": EPISODE}],
        due_date=None,
    )

    writing = _writing_calls(recorder)
    assert len(writing) == 1
    query, _ = writing[0]
    assert "UNWIND" not in query
    assert query.rstrip().endswith(
        "RETURN t.uuid AS uuid, linked_episode_uuid AS episode_uuid"
    )
    assert result["episode_linked"] is True
    assert result["locations"] == []
    assert result["linked_files"] == []


@pytest.mark.parametrize(
    "write_rows",
    [
        pytest.param([{"uuid": TODO_ID, "episode_uuid": None}], id="missing-episode"),
        pytest.param([], id="no-rows"),
    ],
)
def test_unresolved_episode_is_reported_unlinked(
    monkeypatch: pytest.MonkeyPatch, write_rows: list[dict[str, Any]]
) -> None:
    result, _ = _falkor_create(
        monkeypatch, write_rows=write_rows, due_date=None, code_ref=None
    )

    assert result["episode_linked"] is False


def test_neo4j_writer_keeps_its_four_statements_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = iter((TODO_ID, REMINDER_ID))
    monkeypatch.setattr(neo4j_writer, "uuid4", lambda: next(ids))
    monkeypatch.setattr(neo4j_writer, "datetime", _FixedClock)
    monkeypatch.setattr(neo4j_writer, "default_workspace_marker", lambda: "fixture-workspace")
    recorder = _Recorder()

    TodoRepository(recorder).create_todo(
        content=CONTENT,
        code_ref=f"{PATH}:12",
        structure_project=PROJECT,
        due_date=DUE,
        episode_uuid=EPISODE,
        namespace="team",
    )

    assert [query for query, _ in _writing_calls(recorder)] == [
        _NEO4J_TODO_STATEMENT,
        _NEO4J_REMINDER_STATEMENT,
        _NEO4J_CREATED_FROM_STATEMENT,
        _NEO4J_LOCATION_STATEMENT,
    ]


@pytest.mark.parametrize("due_date", ["next friday", "2027-01-05T10:00:00Z", "2027-02-30"])
def test_a_due_date_that_is_not_an_iso_date_is_refused_before_any_query(due_date: str) -> None:
    """#1979: FalkorDB stored it without an error, and the reminder never surfaced."""
    recorder = _FalkorRecorder(None)

    with pytest.raises(ValueError, match="due_date must be a valid ISO date"):
        FalkorTodoRepository(recorder).create_todo(content=CONTENT, due_date=due_date)

    assert recorder.calls == []


def test_the_due_date_is_stored_in_one_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    result, recorder = _falkor_create(monkeypatch, due_date="20270216")

    assert result["due_date"] == "2027-02-16"
    assert _writing_calls(recorder)[0][1]["due_date"] == "2027-02-16"
