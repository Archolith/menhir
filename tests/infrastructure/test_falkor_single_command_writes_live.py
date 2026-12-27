"""On FalkorDBLite a todo create, a work-artifact write and a twin cleanup are ONE command.

Every ``execute()`` on FalkorDBLite is its own committed command, so a writer that sent its
statements one by one would leave the earlier ones behind when a later one failed. These tests
run the real writers against a real embedded graph with the real UNIQUE constraints installed
and inject a division by zero (``1 / fz.zero`` over a seeded ``(:FaultZero {zero: 0})``) into
the LAST statement of the write, then assert the graph is either fully written or untouched.

How each forced-failure test fails on the old multi-statement code:

* create_todo: the fault lands in the final location clause (marker
  ``[:HAS_LOCATION]->(l:TodoLocation)``), so on the old code the ``Todo``, its reminder and
  ``CREATED_FROM`` were already committed and the census changes.
* create_artifact: the fault lands in the final shape ``SET`` (marker ``shape_checked_at``), so
  on the old code the ``WorkArtifact``, its ``ArtifactSource`` and its ``ArtifactLocation`` were
  already committed and the census changes.
* register_work_artifact: the fault lands in the final observation ``SET``
  (marker ``s.locator_path``), so on the old code the created artifact and its source remain.
* clear_uncompleted_twin_link_falkor: the fault lands in the twin ``DELETE`` (marker
  ``DELETE d``), so on the old code the episode's four ``resolved_*`` properties were already
  removed while the twin survived.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.artifact_reconciliation import SourceObservation
from menhir.domain.namespace import DEFAULT_NAMESPACE, namespace_to_group_id
from menhir.domain.todo_location import parse_code_ref
from menhir.domain.work_artifact import ArtifactSourceSpec, ArtifactType
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
    clear_uncompleted_twin_link_falkor,
)
from menhir.infrastructure.falkor_backend.todos_and_artifacts import FalkorTodoRepository
from menhir.infrastructure.falkor_backend.todos_and_artifacts_work import (
    FalkorWorkArtifactRepository,
)
from menhir.infrastructure.publish_fence import (
    LINK_COMPLETION_OUTCOMES,
    LINK_OUTCOME_POLICY_EMPTY,
)

pytestmark = pytest.mark.online

NAMESPACE = "team"
CODE_REF = "src/menhir/infrastructure/base/work_artifact_base_write.py"
DOCUMENT = "# Plan\n\n## Summary\nbody\n"
TITLE = "one atomic artifact create"
ARTIFACT_UUID = "11111111-1111-4111-8111-111111111111"
EPISODE = "episode-1"
TWIN = "twin-1"

#: The four link properties the twin cleanup removes from the episode.
RESOLVED_PROPS = (
    "resolved_episode_uuid",
    "resolved_extraction_outcome",
    "resolved_policy_empty_reason",
    "resolved_self_bound",
)

#: A query clause that only writes: a read carrying the marker must never be faulted.
_WRITING_CLAUSE = re.compile(
    r"\b(?:CREATE|MERGE|SET|DELETE|DETACH|REMOVE|FOREACH)\b", re.IGNORECASE
)

#: The appended clauses. They divide by the seeded zero property, never by ``range(0,0,0)``.
_FAULT_BLOCK = (
    "\nWITH 1 AS fault_row\n"
    "MATCH (fz:FaultZero)\n"
    "SET fz.fault_probe = 1 / fz.zero\n"
)

#: The ``RETURN`` a composed command appends after a step body, in both composers.
_STEP_TAIL = re.compile(r"\n\s*RETURN 1 AS (?:mx_r\d+|rows\d+) \}")
#: A trailing ``RETURN`` clause, possibly multi-line with ORDER BY, which the fault block replaces.
_TRAILING_RETURN = re.compile(
    r"\n\s*RETURN\b"
    r"(?:(?!\n\s*(?:RETURN|WITH|MATCH|OPTIONAL|MERGE|CREATE|SET|DELETE|DETACH|REMOVE|"
    r"FOREACH|UNWIND|CALL|UNION)\b).)*\Z",
    re.DOTALL,
)


def _fault_query(query: str, marker: str) -> str:
    """``query`` with a division by zero added to the statement that carries ``marker``."""
    position = query.index(marker)
    step = _STEP_TAIL.search(query, position)
    if step is not None:
        return query[: step.start()] + _FAULT_BLOCK + query[step.start() :]
    trailing = _TRAILING_RETURN.search(query)
    body = query[: trailing.start()] if trailing is not None else query
    return body.rstrip() + _FAULT_BLOCK


class FaultingExecutor:
    """Wraps a store so the writing query holding ``marker`` divides by a zero property.

    Everything else is delegated, including ``fence_locks`` and the database handle, so the
    real repository, the real fence admission and the real tx passed to ``work`` all run
    through the wrapper.
    """

    #: ``dialect_for`` reads the engine marker off the type, so the wrapper declares it too.
    cypher_engine = "falkor"

    def __init__(self, delegate: Any, marker: str) -> None:
        self._delegate = delegate
        self._marker = marker
        #: True once the fault was put into one dispatched query.
        self.injected = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        if not self.injected and self._marker in query and _WRITING_CLAUSE.search(query):
            self.injected = True
            query = _fault_query(query, self._marker)
        return self._delegate.execute(query, params, **kwargs)

    def execute_write(self, work: Any, **kwargs: Any) -> Any:
        return self._delegate.execute_write(
            lambda tx: work(FaultingExecutor(tx, self._marker)), **kwargs
        )


@pytest.fixture
def falkor(tmp_path: Path) -> Iterator[FalkorLiteRepository]:
    """An embedded graph with the real artifact UNIQUE constraints installed and online."""
    pytest.importorskip("redislite.falkordb_client")
    store = FalkorLiteRepository(tmp_path / "single-command-writes.rdb")
    try:
        report = FalkorWorkArtifactRepository(store).activate_artifact_reconciliation_schema()
        assert report["ready"] is True, report
        yield store
    finally:
        store.close()


def _census(store: Any) -> dict[str, dict[str, int]]:
    """Node counts by label and edge counts by type, across the whole graph."""
    nodes: dict[str, int] = {}
    for row in store.execute("MATCH (n) RETURN labels(n) AS labels"):
        for label in row["labels"]:
            nodes[str(label)] = nodes.get(str(label), 0) + 1
    edges: dict[str, int] = {}
    for row in store.execute("MATCH ()-[r]->() RETURN type(r) AS type"):
        kind = str(row["type"])
        edges[kind] = edges.get(kind, 0) + 1
    return {"nodes": nodes, "edges": edges}


def _seed_fault_zero(store: Any) -> None:
    """The zero-valued node the injected division reads."""
    store.execute("CREATE (:FaultZero {zero: 0})")


def _seed_episode(store: Any, uuid: str, **props: Any) -> None:
    store.execute(
        "CREATE (n:Episodic {uuid: $uuid}) SET n += $props",
        {"uuid": uuid, "props": props},
    )


def _node_exists(store: Any, label: str, uuid: str) -> bool:
    rows = store.execute(
        f"MATCH (n:{label} {{uuid: $uuid}}) RETURN count(n) AS n", {"uuid": uuid}
    )
    return bool(rows and int(rows[0].get("n", 0) or 0) > 0)


def _remaining_resolved_props(store: Any, uuid: str) -> list[str]:
    """Which of the four twin-link properties the episode still carries."""
    projection = ", ".join(f"n.{prop} AS {prop}" for prop in RESOLVED_PROPS)
    rows = store.execute(
        f"MATCH (n:Episodic {{uuid: $uuid}}) RETURN {projection}", {"uuid": uuid}
    )
    row = rows[0]
    return [prop for prop in RESOLVED_PROPS if row.get(prop) is not None]


def _assert_division_by_zero(error: BaseException) -> None:
    """The injected fault fired: the server divided by zero, it did not reject the syntax."""
    text = str(error).lower()
    assert "division by zero" in text, text
    assert "syntax" not in text, text


def _create_artifact(repo: Any, **overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "artifact_type": ArtifactType.PLAN,
        "title": TITLE,
        "source": ArtifactSourceSpec(
            medium="markdown",
            locator={"repository": "menhir", "path": CODE_REF},
            version="abc123",
        ),
        "code_refs": CODE_REF,
        "document": DOCUMENT,
        "namespace": NAMESPACE,
    }
    arguments.update(overrides)
    return repo.create_artifact(**arguments)


def _register_work_artifact(repo: Any, **overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "artifact_type": ArtifactType.PLAN,
        "title": TITLE,
        "repository": "menhir",
        "path": CODE_REF,
        "medium": "markdown",
        "observation": SourceObservation(
            version="abc123",
            integrity="sha256:abc",
            observed_commit="deadbeef",
        ),
        "namespace": NAMESPACE,
    }
    arguments.update(overrides)
    return repo.register_work_artifact(**arguments)


def test_create_artifact_writes_every_part_and_returns_them(falkor: FalkorLiteRepository) -> None:
    repo = FalkorWorkArtifactRepository(falkor)

    result = _create_artifact(repo)

    assert _census(falkor) == {
        "nodes": {"WorkArtifact": 1, "ArtifactSource": 1, "ArtifactLocation": 1},
        "edges": {"EMBODIED_IN": 1, "HAS_LOCATION": 1},
    }
    assert result["artifact_uuid"]
    assert result["artifact_type"] == "plan"
    assert result["title"] == TITLE
    assert result["status"] == "PROPOSED"
    assert result["namespace"] == NAMESPACE
    assert result["embodiment"]["medium"] == "markdown"
    assert result["embodiment"]["locator_path"] == CODE_REF
    assert [location["path"] for location in result["locations"]] == [CODE_REF]
    assert result["shape"] is not None
    assert result["shape"]["shape_status"] == "nonconforming"


def test_create_artifact_forced_failure_in_its_last_part_leaves_no_trace(
    falkor: FalkorLiteRepository,
) -> None:
    _seed_fault_zero(falkor)
    before = _census(falkor)
    executor = FaultingExecutor(falkor, "shape_checked_at")

    with pytest.raises(Exception) as raised:
        _create_artifact(FalkorWorkArtifactRepository(executor))

    assert executor.injected is True
    _assert_division_by_zero(raised.value)
    assert _census(falkor) == before


def test_register_work_artifact_writes_the_extra_source_props(
    falkor: FalkorLiteRepository,
) -> None:
    repo = FalkorWorkArtifactRepository(falkor)

    result = _register_work_artifact(repo)

    assert result["applied"] is True
    assert isinstance(result["source_uuid"], str)
    assert _census(falkor) == {
        "nodes": {"WorkArtifact": 1, "ArtifactSource": 1},
        "edges": {"EMBODIED_IN": 1},
    }
    [row] = falkor.execute(
        "MATCH (:WorkArtifact {artifact_uuid: $uuid})-[:EMBODIED_IN]->(s:ArtifactSource) "
        "RETURN properties(s) AS props",
        {"uuid": result["artifact_uuid"]},
    )
    props = dict(row["props"])
    assert props["source_uuid"] == result["source_uuid"]
    assert props["observed_commit"] == "deadbeef"
    assert props["current_locator_key"] == f"menhir|markdown|{CODE_REF}"
    assert props["resolution_status"] == "resolved"


def test_register_work_artifact_forced_failure_in_its_final_set_leaves_no_trace(
    falkor: FalkorLiteRepository,
) -> None:
    _seed_fault_zero(falkor)
    before = _census(falkor)
    executor = FaultingExecutor(falkor, "s.locator_path")

    with pytest.raises(Exception) as raised:
        _register_work_artifact(FalkorWorkArtifactRepository(executor))

    assert executor.injected is True
    _assert_division_by_zero(raised.value)
    assert _census(falkor) == before


def test_a_real_uniqueness_violation_rolls_the_whole_command_back(
    falkor: FalkorLiteRepository,
) -> None:
    repo = FalkorWorkArtifactRepository(falkor)
    first = _create_artifact(repo, artifact_uuid=ARTIFACT_UUID)
    before = _census(falkor)

    with pytest.raises(Exception) as raised:
        _create_artifact(
            FalkorWorkArtifactRepository(falkor),
            artifact_uuid=ARTIFACT_UUID,
            title="second artifact with the same uuid",
        )

    assert repo._is_constraint_error(raised.value) is True
    assert _census(falkor) == before
    assert first["artifact_uuid"] == ARTIFACT_UUID
    with pytest.raises(Exception) as single:
        falkor.execute(
            "CREATE (:WorkArtifact {artifact_uuid: $uuid})", {"uuid": ARTIFACT_UUID}
        )
    # The composed command reports exactly what a single statement reports.
    assert type(raised.value) is type(single.value)


def test_a_step_that_matches_nothing_does_not_stop_the_later_steps(
    falkor: FalkorLiteRepository,
) -> None:
    repo = FalkorWorkArtifactRepository(falkor)

    def writes(plan: Any) -> str:
        plan.execute("CREATE (:ProbeMarker {ordinal: 1})", {})
        plan.execute(
            "MATCH (a:WorkArtifact {artifact_uuid: $uuid}) SET a.title = 'nobody'",
            {"uuid": "no-such-artifact"},
        )
        plan.execute(
            "MATCH (p:ProbeMarker {ordinal: 1}) SET p.touched = 'yes'", {}
        )
        return "writes returned"

    assert repo._write_together(falkor, writes) == "writes returned"
    rows = falkor.execute(
        "MATCH (p:ProbeMarker {ordinal: 1}) RETURN p.touched AS touched"
    )
    assert rows and rows[0]["touched"] == "yes"


def _seed_linked_episode(store: Any) -> None:
    """An episode linked to an unprocessed twin, carrying all four resolved_* properties."""
    _seed_episode(
        store,
        EPISODE,
        resolved_episode_uuid=TWIN,
        resolved_extraction_outcome="failed",
        resolved_policy_empty_reason="budget",
        resolved_self_bound=True,
    )
    _seed_episode(store, TWIN)


def test_twin_cleanup_unlinks_and_deletes_an_empty_twin(falkor: FalkorLiteRepository) -> None:
    _seed_linked_episode(falkor)

    assert clear_uncompleted_twin_link_falkor(falkor, EPISODE, TWIN) is True

    assert _remaining_resolved_props(falkor, EPISODE) == []
    assert _node_exists(falkor, "Episodic", TWIN) is False
    assert _node_exists(falkor, "Episodic", EPISODE) is True


@pytest.mark.parametrize("case", ["erasure_marker", "mentions", *LINK_COMPLETION_OUTCOMES])
def test_twin_cleanup_refuses_and_changes_nothing(
    falkor: FalkorLiteRepository, case: str
) -> None:
    if case in LINK_COMPLETION_OUTCOMES:
        _seed_episode(
            falkor,
            EPISODE,
            resolved_episode_uuid=TWIN,
            resolved_extraction_outcome=case,
            resolved_policy_empty_reason=LINK_OUTCOME_POLICY_EMPTY,
            resolved_self_bound=True,
        )
        _seed_episode(falkor, TWIN)
    else:
        _seed_linked_episode(falkor)
    if case == "erasure_marker":
        falkor.execute(
            "CREATE (:ErasureMarker {subject_uuid: $uuid})", {"uuid": EPISODE}
        )
    if case == "mentions":
        falkor.execute("CREATE (:Entity {uuid: 'entity-1'})")
        falkor.execute(
            "MATCH (t:Episodic {uuid: $twin}), (e:Entity {uuid: 'entity-1'}) "
            "CREATE (t)-[:MENTIONS]->(e)",
            {"twin": TWIN},
        )

    before = _census(falkor)
    assert clear_uncompleted_twin_link_falkor(falkor, EPISODE, TWIN) is False

    assert sorted(_remaining_resolved_props(falkor, EPISODE)) == sorted(RESOLVED_PROPS)
    assert _node_exists(falkor, "Episodic", TWIN) is True
    assert _census(falkor) == before


@pytest.mark.parametrize("citation", ["relates_to_episodes", "other_episode_resolved"])
def test_twin_cleanup_unlinks_but_keeps_a_cited_twin(
    falkor: FalkorLiteRepository, citation: str
) -> None:
    _seed_linked_episode(falkor)
    if citation == "relates_to_episodes":
        falkor.execute(
            "CREATE (a:Entity {uuid: 'entity-a'})-[:RELATES_TO {episodes: [$twin]}]->"
            "(b:Entity {uuid: 'entity-b'})",
            {"twin": TWIN},
        )
    else:
        _seed_episode(falkor, "other-episode", resolved_episode_uuid=TWIN)

    assert clear_uncompleted_twin_link_falkor(falkor, EPISODE, TWIN) is True

    assert _remaining_resolved_props(falkor, EPISODE) == []
    assert _node_exists(falkor, "Episodic", TWIN) is True


def test_twin_cleanup_unlinks_when_the_twin_is_already_gone(
    falkor: FalkorLiteRepository,
) -> None:
    _seed_episode(
        falkor,
        EPISODE,
        resolved_episode_uuid=TWIN,
        resolved_extraction_outcome="failed",
        resolved_policy_empty_reason="budget",
        resolved_self_bound=True,
    )

    assert clear_uncompleted_twin_link_falkor(falkor, EPISODE, TWIN) is True

    assert _remaining_resolved_props(falkor, EPISODE) == []
    assert _node_exists(falkor, "Episodic", TWIN) is False


def test_twin_cleanup_forced_failure_in_the_delete_leaves_the_link_and_twin(
    falkor: FalkorLiteRepository,
) -> None:
    _seed_fault_zero(falkor)
    _seed_linked_episode(falkor)
    before = _census(falkor)
    executor = FaultingExecutor(falkor, "DELETE d")

    with pytest.raises(Exception) as raised:
        clear_uncompleted_twin_link_falkor(executor, EPISODE, TWIN)

    assert executor.injected is True
    _assert_division_by_zero(raised.value)
    assert sorted(_remaining_resolved_props(falkor, EPISODE)) == sorted(RESOLVED_PROPS)
    assert _node_exists(falkor, "Episodic", TWIN) is True
    assert _census(falkor) == before


TODO_CONTENT = "one atomic todo write"
DUE_DATE = "2027-02-16"
PROJECT = "menhir"
FILE_PATH = "src/menhir/example.py"
AMBIGUOUS_PATH = "shared.py"
AMBIGUOUS_NESTED_PATH = "nested/shared.py"
MISSING_PATH = "src/menhir/missing.py"
ZERO_CODE_REF = ","
RESOLVED_FILE = "file-resolved"
AMBIGUOUS_FILE_ONE = "file-ambiguous-1"
AMBIGUOUS_FILE_TWO = "file-ambiguous-2"


def _seed_file(
    store: Any,
    uuid: str,
    path: str,
    *,
    project: str,
    namespace: str,
) -> None:
    """One structural file node the todo location clause can resolve."""
    store.execute(
        "CREATE (f:Entity {uuid: $uuid, structure_role: 'file', "
        "structure_path: $path, structure_project: $project, namespace: $namespace})",
        {"uuid": uuid, "path": path, "project": project, "namespace": namespace},
    )


def _create_todo(repo: Any, **overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {"content": TODO_CONTENT, "namespace": NAMESPACE}
    arguments.update(overrides)
    return repo.create_todo(**arguments)


def test_todo_with_nothing_optional_creates_only_the_todo(
    falkor: FalkorLiteRepository,
) -> None:
    result = FalkorTodoRepository(falkor).create_todo(content=TODO_CONTENT)

    assert _census(falkor) == {"nodes": {"Todo": 1}, "edges": {}}
    assert result["uuid"]
    assert result["content"] == TODO_CONTENT
    assert result["code_ref"] is None
    assert result["priority"] == "normal"
    assert result["status"] == "open"
    assert result["source"] == "claude-code"
    assert result["created_at"]
    assert result["closed_at"] is None
    assert result["due_date"] is None
    assert result["namespace"] == DEFAULT_NAMESPACE
    assert result["reminder_uuid"] is None
    assert result["episode_linked"] is False
    assert result["structure_project"] is None
    assert result["linked_file_path"] is None
    assert result["linked_files"] == []
    assert result["locations"] == []
    [row] = falkor.execute(
        "MATCH (t:Todo {uuid: $uuid}) RETURN t.content AS content, t.status AS status, "
        "t.namespace AS namespace, t.priority AS priority",
        {"uuid": result["uuid"]},
    )
    assert row["content"] == TODO_CONTENT
    assert row["status"] == "open"
    assert row["namespace"] == DEFAULT_NAMESPACE
    assert row["priority"] == "normal"


@pytest.mark.parametrize(
    "namespace", [NAMESPACE, DEFAULT_NAMESPACE], ids=["named", "default"]
)
def test_todo_with_all_parts_writes_one_complete_todo(
    falkor: FalkorLiteRepository, namespace: str
) -> None:
    _seed_episode(falkor, EPISODE, namespace=namespace)
    _seed_file(falkor, RESOLVED_FILE, FILE_PATH, project=PROJECT, namespace=namespace)

    result = _create_todo(
        FalkorTodoRepository(falkor),
        namespace=namespace,
        due_date=DUE_DATE,
        episode_uuid=EPISODE,
        code_ref=FILE_PATH,
        structure_project=PROJECT,
    )

    assert _census(falkor) == {
        "nodes": {"Episodic": 1, "Entity": 2, "Todo": 1, "TodoLocation": 1},
        "edges": {
            "HAS_REMINDER": 1,
            "CREATED_FROM": 1,
            "HAS_LOCATION": 1,
            "REFERENCES_FILE": 1,
        },
    }
    assert result["content"] == TODO_CONTENT
    assert result["code_ref"] == FILE_PATH
    assert result["priority"] == "normal"
    assert result["status"] == "open"
    assert result["source"] == "claude-code"
    assert result["created_at"]
    assert result["closed_at"] is None
    assert result["due_date"] == DUE_DATE
    assert result["namespace"] == namespace
    assert result["reminder_uuid"]
    assert result["episode_linked"] is True
    assert result["structure_project"] == PROJECT
    assert result["linked_file_path"] == FILE_PATH
    assert result["linked_files"] == [
        {"ordinal": 0, "path": FILE_PATH, "project": PROJECT}
    ]
    assert len(result["locations"]) == 1
    assert result["locations"][0]["path"] == FILE_PATH
    assert result["locations"][0]["project"] == PROJECT
    assert result["locations"][0]["resolution_status"] == "resolved"
    assert result["locations"][0]["unresolved_reason"] is None
    [row] = falkor.execute(
        "MATCH (t:Todo {uuid: $uuid})-[:HAS_REMINDER]->(r:Entity) "
        "RETURN t.namespace AS namespace, t.due_date AS due_date, r.type AS reminder_type, "
        "r.namespace AS reminder_namespace, r.target_date AS target_date, "
        "r.group_id AS group_id, r.name AS name",
        {"uuid": result["uuid"]},
    )
    assert row["namespace"] == namespace
    assert row["due_date"] == DUE_DATE
    assert row["reminder_type"] == "TEMPORAL"
    assert row["reminder_namespace"] == namespace
    assert row["target_date"] == DUE_DATE
    assert row["group_id"] == namespace_to_group_id(namespace)
    assert row["name"] == TODO_CONTENT[:60]
    [linked] = falkor.execute(
        "MATCH (t:Todo {uuid: $uuid})-[:CREATED_FROM]->(e:Episodic) "
        "RETURN e.uuid AS uuid",
        {"uuid": result["uuid"]},
    )
    assert linked["uuid"] == EPISODE
    [file_row] = falkor.execute(
        "MATCH (t:Todo {uuid: $uuid})-[:REFERENCES_FILE]->(f:Entity) "
        "RETURN f.uuid AS uuid, f.structure_path AS path",
        {"uuid": result["uuid"]},
    )
    assert file_row["uuid"] == RESOLVED_FILE
    assert file_row["path"] == FILE_PATH


def test_todo_with_a_missing_episode_is_saved_without_created_from(
    falkor: FalkorLiteRepository,
) -> None:
    _seed_file(falkor, RESOLVED_FILE, FILE_PATH, project=PROJECT, namespace=NAMESPACE)

    result = _create_todo(
        FalkorTodoRepository(falkor),
        namespace=NAMESPACE,
        due_date=DUE_DATE,
        episode_uuid=EPISODE,
        code_ref=FILE_PATH,
        structure_project=PROJECT,
    )

    assert _census(falkor) == {
        "nodes": {"Entity": 2, "Todo": 1, "TodoLocation": 1},
        "edges": {"HAS_REMINDER": 1, "HAS_LOCATION": 1, "REFERENCES_FILE": 1},
    }
    assert result["episode_linked"] is False
    assert result["reminder_uuid"]
    assert result["due_date"] == DUE_DATE
    assert len(result["locations"]) == 1
    assert result["locations"][0]["resolution_status"] == "resolved"
    assert result["linked_file_path"] == FILE_PATH
    [row] = falkor.execute(
        "MATCH (t:Todo {uuid: $uuid})-[:HAS_REMINDER]->(r:Entity) "
        "RETURN t.due_date AS due_date, r.type AS reminder_type",
        {"uuid": result["uuid"]},
    )
    assert row["due_date"] == DUE_DATE
    assert row["reminder_type"] == "TEMPORAL"


def test_todo_code_ref_writes_resolved_ambiguous_and_unresolved_locations(
    falkor: FalkorLiteRepository,
) -> None:
    _seed_file(falkor, RESOLVED_FILE, FILE_PATH, project=PROJECT, namespace=NAMESPACE)
    _seed_file(falkor, AMBIGUOUS_FILE_ONE, AMBIGUOUS_PATH, project=PROJECT, namespace=NAMESPACE)
    _seed_file(
        falkor,
        AMBIGUOUS_FILE_TWO,
        AMBIGUOUS_NESTED_PATH,
        project=PROJECT,
        namespace=NAMESPACE,
    )

    result = _create_todo(
        FalkorTodoRepository(falkor),
        namespace=NAMESPACE,
        code_ref=f"{FILE_PATH}, {AMBIGUOUS_PATH}, {MISSING_PATH}",
        structure_project=PROJECT,
    )

    assert _census(falkor) == {
        "nodes": {"Entity": 3, "Todo": 1, "TodoLocation": 3},
        "edges": {"HAS_LOCATION": 3, "REFERENCES_FILE": 1},
    }
    assert result["episode_linked"] is False
    assert result["reminder_uuid"] is None
    assert result["linked_file_path"] == FILE_PATH
    assert result["linked_files"] == [{"ordinal": 0, "path": FILE_PATH, "project": PROJECT}]
    assert [
        (
            location["ordinal"],
            location["path"],
            location["resolution_status"],
            location["unresolved_reason"],
        )
        for location in result["locations"]
    ] == [
        (0, FILE_PATH, "resolved", None),
        (1, AMBIGUOUS_PATH, "unresolved", "ambiguous_file"),
        (2, MISSING_PATH, "unresolved", "file_not_found"),
    ]
    rows = falkor.execute(
        "MATCH (t:Todo {uuid: $uuid})-[:HAS_LOCATION]->(l:TodoLocation) "
        "RETURN l.ordinal AS ordinal, l.path AS path, l.project AS project, "
        "l.resolution_status AS status, l.unresolved_reason AS reason ORDER BY ordinal",
        {"uuid": result["uuid"]},
    )
    assert [
        (
            row["ordinal"],
            row["path"],
            row["project"],
            row["status"],
            row.get("reason"),
        )
        for row in rows
    ] == [
        (0, FILE_PATH, PROJECT, "resolved", None),
        (1, AMBIGUOUS_PATH, PROJECT, "unresolved", "ambiguous_file"),
        (2, MISSING_PATH, PROJECT, "unresolved", "file_not_found"),
    ]
    linked = falkor.execute(
        "MATCH (t:Todo {uuid: $uuid})-[:REFERENCES_FILE]->(f:Entity) RETURN f.uuid AS uuid",
        {"uuid": result["uuid"]},
    )
    assert [row["uuid"] for row in linked] == [RESOLVED_FILE]


def test_todo_with_episode_and_a_code_ref_that_parses_to_no_locations(
    falkor: FalkorLiteRepository,
) -> None:
    assert parse_code_ref(ZERO_CODE_REF, structure_project=PROJECT) == []
    _seed_episode(falkor, EPISODE, namespace=NAMESPACE)

    result = _create_todo(
        FalkorTodoRepository(falkor),
        namespace=NAMESPACE,
        code_ref=ZERO_CODE_REF,
        structure_project=PROJECT,
        episode_uuid=EPISODE,
    )

    assert _census(falkor) == {
        "nodes": {"Episodic": 1, "Todo": 1},
        "edges": {"CREATED_FROM": 1},
    }
    assert result["code_ref"] == ZERO_CODE_REF
    assert result["episode_linked"] is True
    assert result["reminder_uuid"] is None
    assert result["locations"] == []
    assert result["linked_files"] == []
    assert result["linked_file_path"] is None
    [row] = falkor.execute(
        "MATCH (t:Todo {uuid: $uuid})-[:CREATED_FROM]->(e:Episodic) "
        "RETURN t.code_ref AS code_ref, e.uuid AS episode_uuid",
        {"uuid": result["uuid"]},
    )
    assert row["code_ref"] == ZERO_CODE_REF
    assert row["episode_uuid"] == EPISODE


def test_todo_forced_failure_in_its_last_part_leaves_no_trace(
    falkor: FalkorLiteRepository,
) -> None:
    """A failure in the location clause rolls back the todo, reminder and episode link.

    On the old multi-statement code the Todo, its reminder and CREATED_FROM were already
    committed, so the census changes.
    """
    _seed_fault_zero(falkor)
    _seed_episode(falkor, EPISODE, namespace=NAMESPACE)
    _seed_file(falkor, RESOLVED_FILE, FILE_PATH, project=PROJECT, namespace=NAMESPACE)
    before = _census(falkor)
    executor = FaultingExecutor(falkor, "[:HAS_LOCATION]->(l:TodoLocation)")

    with pytest.raises(Exception) as raised:
        _create_todo(
            FalkorTodoRepository(executor),
            namespace=NAMESPACE,
            due_date=DUE_DATE,
            episode_uuid=EPISODE,
            code_ref=FILE_PATH,
            structure_project=PROJECT,
        )

    assert executor.injected is True
    _assert_division_by_zero(raised.value)
    assert _census(falkor) == before
    assert falkor.execute("MATCH (t:Todo) RETURN count(t) AS n")[0]["n"] == 0
    assert falkor.execute("MATCH (l:TodoLocation) RETURN count(l) AS n")[0]["n"] == 0
