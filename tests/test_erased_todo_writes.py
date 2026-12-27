"""Todo writes through the erase write admission (ADR 0028), offline."""

from __future__ import annotations

import re
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.namespace import normalize_namespace, stamped_namespace
from menhir.infrastructure.erasure_fence import fence_lock_cypher
from menhir.infrastructure.falkor_backend.todos_and_artifacts import FalkorTodoRepository
from menhir.infrastructure.publish_fence import (
    COPY_ERASED_KEY_CYPHER,
    COPY_FLAGGED_CYPHER,
    COPY_RECHECK_CYPHER,
)
from menhir.infrastructure.todo_repository import TodoRepository
from tests._erasure_fence_fakes import admit_copies

pytestmark = [pytest.mark.unit]

NAMESPACE = "team"
NORMALIZED_NAMESPACE = normalize_namespace(NAMESPACE)
STAMPED_NAMESPACE = stamped_namespace(NORMALIZED_NAMESPACE)
EPISODE_UUID = "episode-1"
DUE_DATE = "2027-02-16"
CODE_REF = "src/menhir/infrastructure/todo_repository_create.py"

#: The statements create_todo runs inside its one admission, in order: the Todo, its reminder,
#: CREATED_FROM and the code-ref locations. FalkorDB sends all four as one statement.
WRITER_STATEMENTS = {"neo4j": 4, "falkor": 1}

#: Markers of a statement that creates a Todo, its reminder, CREATED_FROM or a location.
_CREATE_MARKERS = (":Todo", "HAS_REMINDER", "CREATED_FROM", "HAS_LOCATION")

#: The parameter neo4j binds the Todo's uuid to in its CREATED_FROM statement.
_CREATED_FROM_TODO_PARAM = {"neo4j": "todo_uuid"}


class _StatementFailed(Exception):
    """The i-th of the writer's own statements raised."""

    def __init__(self, index: int) -> None:
        super().__init__(f"statement {index} failed")
        self.index = index


class _Tx:
    def __init__(self, store: _Store) -> None:
        self._store = store

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any) -> list:
        return self._store.execute(query, params)


class _Store:
    """Records every statement and answers the admission's own reads for one engine."""

    cypher_engine = "neo4j"

    def __init__(
        self,
        *,
        erasing_ops: int = 0,
        marked: tuple[str, ...] = (),
        fail_at: int | None = None,
    ) -> None:
        self.erasing_ops = erasing_ops
        self.marked = frozenset(marked)
        self.fail_at = fail_at
        #: Every statement the store ran, fence reads included.
        self.queries: list[tuple[str, dict[str, Any]]] = []
        #: Only the writer's own statements, in order.
        self.writes: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kw: Any
    ) -> list[dict[str, Any]]:
        recorded = dict(params or {})
        self.queries.append((query, recorded))
        if _is_admission_read(query):
            return self._admission_row(query, recorded)
        if _is_known_projects_read(query):
            return []
        return self._write(query, recorded)

    def _write(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        index = len(self.writes)
        if index == self.fail_at:
            raise _StatementFailed(index)
        self.writes.append((query, params))
        return []

    def _admission_row(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if query == fence_lock_cypher("$namespace_key"):
            return []
        if query == COPY_ERASED_KEY_CYPHER:
            return [{"erased": 0}]
        if query == COPY_FLAGGED_CYPHER:
            return [{"flagged": 0}]
        cited = [str(uuid) for uuid in params.get("sources") or []]
        return [{
            "epoch": 0,
            "erasing_ops": self.erasing_ops,
            "marked": [uuid for uuid in cited if uuid in self.marked],
        }]

    def execute_write(self, work: Any, **_kw: Any) -> Any:
        return work(_Tx(self))


class _FalkorStore(_Store):
    cypher_engine = "falkor"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.fence_locks = SimpleNamespace(hold=lambda keys: nullcontext())


def _is_admission_read(query: str) -> bool:
    """True for a statement the G-copy admission issues itself, on either dialect."""
    return (
        query == fence_lock_cypher("$namespace_key")
        or query in (COPY_RECHECK_CYPHER, COPY_ERASED_KEY_CYPHER, COPY_FLAGGED_CYPHER)
        or ("AS erasing_ops" in query and "AS marked" in query)
    )


def _is_known_projects_read(query: str) -> bool:
    """True for ``_known_projects``, which create_todo runs before the admission."""
    return "RETURN DISTINCT e.structure_project" in query


@pytest.fixture(params=["neo4j", "falkor"])
def engine(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _store(engine: str, **kwargs: Any) -> _Store:
    return _FalkorStore(**kwargs) if engine == "falkor" else _Store(**kwargs)


def _repo(engine: str, store: _Store) -> Any:
    return FalkorTodoRepository(store) if engine == "falkor" else TodoRepository(store)


def _create_todo(repo: Any) -> dict[str, Any]:
    return repo.create_todo(
        content="write down the todo the erase admission must refuse",
        code_ref=CODE_REF,
        due_date=DUE_DATE,
        episode_uuid=EPISODE_UUID,
        namespace=NAMESPACE,
    )


def _creating_statements(store: _Store) -> list[str]:
    """Every recorded statement that creates a Todo, its reminder, CREATED_FROM or a location."""
    return [query for query, _ in store.queries if any(m in query for m in _CREATE_MARKERS)]


def _recheck_params(store: _Store) -> list[dict[str, Any]]:
    """The params of every G-copy recheck the admission ran."""
    return [params for query, params in store.queries if "AS marked" in query]


def _assert_falkor_stamped_or_reachable(query: str, params: dict[str, Any]) -> None:
    """The one statement stamps its Todo and reminder and hangs the rest off that same Todo."""
    assert "MERGE (n:Todo {uuid: $uuid})" in query
    assert params["namespace"] == STAMPED_NAMESPACE
    # The reminder is in the same statement, bound to the Todo, and stamped the same way.
    assert "MERGE (r:Entity {uuid: $r_uuid})" in query and "HAS_REMINDER" in query
    assert re.search(r"r\.namespace\s*=\s*\$namespace", query)
    # CREATED_FROM creates no node; it is created from the Todo this statement made.
    assert "MERGE (n)-[:CREATED_FROM]->(e)" in query
    assert "todo_uuid" not in params
    # A :TodoLocation holds no namespace; it is reachable only through that same Todo.
    assert "CREATE (t)-[:HAS_LOCATION]->(l:TodoLocation)" in query
    assert [row["path"] for row in params["rows"]] == [CODE_REF]
    assert all("namespace" not in row for row in params["rows"])


def _assert_stamped_or_reachable(engine: str, ran: list[tuple[str, dict[str, Any]]]) -> None:
    """Every node the statements that ran created carries the todo's namespace or is reachable.

    FalkorDB sends the Todo, its reminder, CREATED_FROM and the locations as one statement, so
    that statement is checked as a whole. Neo4j sends one statement per part: a statement that
    creates a node either stamps it with the todo's namespace, or matches the Todo by the uuid
    its own statement created it with and creates the relationship from that Todo in the same
    statement.
    """
    if engine == "falkor":
        for query, params in ran:
            _assert_falkor_stamped_or_reachable(query, params)
        return
    todo_uuid: str | None = None
    for position, (query, params) in enumerate(ran):
        if position == 0:
            # The Todo itself: stamped with the todo's namespace.
            assert "MERGE (n:Todo {uuid: $uuid})" in query
            assert params["namespace"] == STAMPED_NAMESPACE
            todo_uuid = str(params["uuid"])
        elif position == 1:
            # The reminder: stamped, and hung off the same Todo in the same statement.
            assert "MERGE (r:Entity {uuid: $r_uuid})" in query and "HAS_REMINDER" in query
            assert params["r_namespace"] == STAMPED_NAMESPACE
            assert params["todo_uuid"] == todo_uuid
        elif position == 2:
            # CREATED_FROM creates no node; the edge is created from the matched Todo.
            assert "CREATED_FROM" in query
            assert params[_CREATED_FROM_TODO_PARAM[engine]] == todo_uuid
        else:
            # A :TodoLocation holds no namespace; it is reachable only through the matched Todo.
            assert "CREATE (t)-[:HAS_LOCATION]->(l:TodoLocation)" in query
            assert params["uuid"] == todo_uuid
            assert [row["path"] for row in params["rows"]] == [CODE_REF]
            assert all("namespace" not in row for row in params["rows"])


def test_an_erase_listed_on_the_namespace_refuses(engine: str) -> None:
    store = _store(engine, erasing_ops=1)

    with pytest.raises(ErasedWriteRefusedError) as raised:
        _create_todo(_repo(engine, store))

    assert raised.value.code == "erase_in_progress"
    assert raised.value.reason == "erasing_ops"
    assert _recheck_params(store) == [
        {"namespace_key": NORMALIZED_NAMESPACE, "sources": [EPISODE_UUID]}
    ]
    assert _creating_statements(store) == []
    assert store.writes == []


def test_a_marked_episode_refuses(engine: str) -> None:
    store = _store(engine, marked=(EPISODE_UUID,))

    with pytest.raises(ErasedWriteRefusedError) as raised:
        _create_todo(_repo(engine, store))

    assert raised.value.code == "erased"
    assert raised.value.reason == "source_marked"
    assert _recheck_params(store) == [
        {"namespace_key": NORMALIZED_NAMESPACE, "sources": [EPISODE_UUID]}
    ]
    assert _creating_statements(store) == []
    assert store.writes == []


def test_a_partial_write_leaves_only_stamped_or_reachable_nodes(engine: str) -> None:
    planned = _store(engine)
    admit_copies(planned)

    result = _create_todo(_repo(engine, planned))

    plan = [query for query, _ in planned.writes]
    assert len(plan) == WRITER_STATEMENTS[engine]
    assert result["reminder_uuid"] is not None
    assert len(result["locations"]) == 1
    # The complete write too: on FalkorDB it is one statement, so a failure below leaves nothing.
    _assert_stamped_or_reachable(engine, planned.writes)

    for index in range(len(plan)):
        store = _store(engine, fail_at=index)
        admit_copies(store)

        with pytest.raises(_StatementFailed) as raised:
            _create_todo(_repo(engine, store))

        assert raised.value.index == index
        assert [query for query, _ in store.writes] == plan[:index]
        if index:
            assert store.writes, "the statements before the failure must be recorded"
        _assert_stamped_or_reachable(engine, store.writes)
