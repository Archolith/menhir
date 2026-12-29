"""#99 -- what the prune predicate actually deletes, against a REAL Neo4j and FalkorDB.

The offline half asserts that the writer EMITS an identity-keyed predicate. It cannot assert that
the predicate selects the right nodes, because the recorder never executes anything: a mutation
turning `structure_project_id IS NULL AND ...` back into a bare name match passes every offline
test in this repo. The three properties below are the ones that make #99 fixed rather than
described, and each is a counterexample to the old behaviour rather than a restatement of the new
code:

1. a scan must not delete rows belonging to a DIFFERENT identity that shares its display name;
2. a renamed project must still find and prune its own rows;
3. pre-CF-257 rows, which carry no identity stamp at all, must still be reachable.

Run with ``pytest --run-online``; conftest forces the test instance (:7688) and refuses to run if
that resolves to production.
"""

from __future__ import annotations

import os
import uuid

import pytest

from menhir.infrastructure.structure_queries import StructureGraphWriter

pytestmark = [pytest.mark.online]


class _Repo:
    """Minimal `execute` over a driver session, matching Neo4jRepository's surface."""

    def __init__(self, driver):
        self._driver = driver

    def execute(self, query, params=None, **_kw):
        with self._driver.session() as session:
            return [dict(r) for r in session.run(query, params or {})]


@pytest.fixture(params=["neo4j", "falkor"])
def repo(request, tmp_path):
    if request.param == "falkor":
        pytest.importorskip("redislite.falkordb_client")
        from menhir.infrastructure.falkor import FalkorLiteRepository

        falkor = FalkorLiteRepository(tmp_path / "cf99.rdb")
        try:
            # A real install looks files up through this index.
            falkor.execute("CREATE INDEX FOR (n:Entity) ON (n.structure_path)")
            yield falkor
        finally:
            falkor.close()
        return
    from neo4j import GraphDatabase

    uri = os.getenv("MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688")
    user = os.getenv("MENHIR_TEST_NEO4J_USER", "neo4j")
    password = os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword")
    driver = GraphDatabase.driver(uri, auth=(user, password))
    r = _Repo(driver)
    yield r
    driver.close()


@pytest.fixture
def tag():
    """Every node this module writes carries one tag, so cleanup can never touch anything else."""
    return f"cf99-{uuid.uuid4().hex[:10]}"


@pytest.fixture(autouse=True)
def _cleanup(repo, tag):
    yield
    repo.execute("MATCH (n:Entity) WHERE n.cf99_tag = $tag DETACH DELETE n", {"tag": tag})


def _seed(repo, tag, *, name, project_id, paths, role="endpoint"):
    """Write structure rows directly, so the test states the starting graph rather than deriving it."""
    repo.execute(
        """
        UNWIND $paths AS path
        CREATE (n:Entity {
            uuid: randomUUID(),
            cf99_tag: $tag,
            structure_project: $name,
            structure_project_id: $pid,
            structure_path: path,
            structure_role: $role,
            file_mtime: 100.0
        })
        """,
        {"tag": tag, "name": name, "pid": project_id, "paths": paths, "role": role},
    )


def _surviving(repo, tag, project_id):
    rows = repo.execute(
        """
        MATCH (n:Entity) WHERE n.cf99_tag = $tag
          AND coalesce(n.structure_project_id, '<null>') = $pid
        RETURN n.structure_path AS path ORDER BY path
        """,
        {"tag": tag, "pid": project_id if project_id is not None else "<null>"},
    )
    return [r["path"] for r in rows]


def test_a_prune_never_deletes_another_identitys_rows_under_the_same_name(repo, tag):
    """The property #99 exists for. Two identities, one display name -- the collision the old
    name-keyed predicate could not see, and the one a rename or a fork actually produces."""
    mine = str(uuid.uuid4())
    theirs = str(uuid.uuid4())
    _seed(repo, tag, name="shared-name", project_id=mine, paths=["endpoint:gone"])
    _seed(repo, tag, name="shared-name", project_id=theirs, paths=["endpoint:gone"])

    writer = StructureGraphWriter(neo4j=repo)
    deleted = writer._delete_stale_role_entities("shared-name", "endpoint", [], mine)

    assert deleted == 1
    assert _surviving(repo, tag, mine) == []
    assert _surviving(repo, tag, theirs) == ["endpoint:gone"], (
        "the other project's row was deleted by a scan that never named it"
    )


def test_a_renamed_project_still_prunes_its_own_rows(repo, tag):
    """Consequence 2 in the issue: post-rename the name-keyed prune matched nothing, so stale
    rows survived forever while the writer treated the project as never scanned."""
    pid = str(uuid.uuid4())
    _seed(repo, tag, name="old-name", project_id=pid, paths=["endpoint:stale", "endpoint:kept"])

    writer = StructureGraphWriter(neo4j=repo)
    deleted = writer._delete_stale_role_entities("new-name", "endpoint", ["endpoint:kept"], pid)

    assert deleted == 1
    assert _surviving(repo, tag, pid) == ["endpoint:kept"]


def test_legacy_route_only_endpoint_key_is_pruned_by_a_complete_scan(repo, tag):
    """Endpoints are keyed `endpoint:{file}:{route}`; the old `endpoint:{route}` node is outside
    the new keep list, so the complete-scan endpoint prune removes it."""
    pid = str(uuid.uuid4())
    _seed(repo, tag, name="proj", project_id=pid,
          paths=["endpoint:GET /", "endpoint:src/app.py:GET /"])

    writer = StructureGraphWriter(neo4j=repo)
    deleted = writer._delete_stale_role_entities(
        "proj", "endpoint", ["endpoint:src/app.py:GET /"], pid
    )

    assert deleted == 1
    assert _surviving(repo, tag, pid) == ["endpoint:src/app.py:GET /"]


def test_a_renamed_project_reads_back_its_own_mtimes(repo, tag):
    """The same rename, one step earlier: `get_file_mtimes` returning {} is what sent the writer
    down the first-scan branch and orphaned every entity under the old name."""
    pid = str(uuid.uuid4())
    _seed(repo, tag, name="old-name", project_id=pid, paths=["src/main.py"], role="file")

    writer = StructureGraphWriter(neo4j=repo)

    assert writer.get_file_mtimes("new-name", pid) == {"src/main.py": 100.0}
    assert writer.get_file_mtimes("new-name", None) == {}, (
        "without an identity there is nothing to resolve the rename with; this is the "
        "documented residual, asserted so it cannot change silently"
    )


def test_legacy_rows_without_an_identity_stamp_are_still_reachable(repo, tag):
    """Rows written before CF-257 carry no `structure_project_id`. They are the reason the second
    arm exists: keyed on the id alone they would be unreachable and accumulate forever."""
    pid = str(uuid.uuid4())
    _seed(repo, tag, name="proj", project_id=None, paths=["endpoint:legacy"])
    _seed(repo, tag, name="proj", project_id=pid, paths=["endpoint:current"])

    writer = StructureGraphWriter(neo4j=repo)
    deleted = writer._delete_stale_role_entities("proj", "endpoint", [], pid)

    assert deleted == 2
    assert _surviving(repo, tag, None) == []
    assert _surviving(repo, tag, pid) == []


def test_legacy_arm_is_still_bounded_by_the_display_name(repo, tag):
    """The second arm must not become 'delete every unstamped row in the graph'."""
    pid = str(uuid.uuid4())
    _seed(repo, tag, name="proj", project_id=None, paths=["endpoint:mine"])
    _seed(repo, tag, name="somebody-else", project_id=None, paths=["endpoint:theirs"])

    writer = StructureGraphWriter(neo4j=repo)
    deleted = writer._delete_stale_role_entities("proj", "endpoint", [], pid)

    assert deleted == 1
    rows = repo.execute(
        "MATCH (n:Entity) WHERE n.cf99_tag = $tag RETURN n.structure_path AS path",
        {"tag": tag},
    )
    assert [r["path"] for r in rows] == ["endpoint:theirs"]


def test_symbol_full_replace_is_identity_scoped(repo, tag):
    """The instance the issue missed: a full symbol replace carries no path filter at all, so
    keyed on the name alone it emptied every same-named project's symbols on any forced scan."""
    mine = str(uuid.uuid4())
    theirs = str(uuid.uuid4())
    _seed(repo, tag, name="shared-name", project_id=mine, paths=["a.py::f"], role="symbol")
    _seed(repo, tag, name="shared-name", project_id=theirs, paths=["a.py::f"], role="symbol")

    writer = StructureGraphWriter(neo4j=repo)
    writer._write_symbols(
        [], [], "shared-name",
        project_id=mine, session_id="s1", user_id="u1", now="2026-09-16T00:00:00Z",
        changed_paths=None,
    )

    assert _surviving(repo, tag, mine) == []
    assert _surviving(repo, tag, theirs) == ["a.py::f"]


@pytest.mark.parametrize("operation", ["retire", "incremental", "folder"])
@pytest.mark.parametrize("legacy_file", [False, True])
def test_foreign_defines_edges_never_authorize_symbol_pruning(
    repo: _Repo, tag: str, operation: str, legacy_file: bool
) -> None:
    mine, theirs = str(uuid.uuid4()), str(uuid.uuid4())
    _seed(repo, tag, name=tag, project_id=None if legacy_file else mine, paths=["a.py"], role="file")
    for name, pid, symbol in (
        (tag + "-old", mine, "owned"),
        (tag, None, "legacy"),
        (tag, theirs, "foreign"),
        (tag + "-other", None, "unrelated"),
    ):
        _seed(repo, tag, name=name, project_id=pid, paths=[f"a.py::{symbol}"], role="symbol")
    repo.execute(
        """
        MATCH (f:Entity {cf99_tag: $tag, structure_role: 'file'}),
              (s:Entity {cf99_tag: $tag, structure_role: 'symbol'})
        CREATE (f)-[:DEFINES]->(s)
        """,
        {"tag": tag},
    )
    _seed(repo, tag, name=tag, project_id=theirs, paths=["a.py"], role="file")
    repo.execute(
        """
        MATCH (f:Entity {cf99_tag: $tag, structure_role: 'file', structure_project_id: $theirs}),
              (s:Entity {cf99_tag: $tag, structure_path: 'a.py::foreign'})
        CREATE (f)-[:DEFINES]->(s)
        """,
        {"tag": tag, "theirs": theirs},
    )
    writer = StructureGraphWriter(neo4j=repo)
    assert writer.stored_symbol_paths(tag, mine, ["a.py"]) == {"a.py::owned", "a.py::legacy"}
    assert writer.stored_symbol_counts(tag, mine, ["a.py"]) == {"a.py": 2}
    if operation == "retire":
        writer._retire_rows(tag, mine, "n.structure_role = 'file'", {})
    elif operation == "incremental":
        writer._write_symbols(
            [], [], tag, project_id=mine, session_id="s", user_id="u",
            now="2026-09-16T00:00:00Z", changed_paths={"a.py"},
        )
    else:
        writer.delete_symbols_not_in(tag, mine, {"a.py": ["a.py::owned"]})
    rows = repo.execute(
        "MATCH (s:Entity {cf99_tag: $tag, structure_role: 'symbol'}) RETURN s.structure_path AS path",
        {"tag": tag},
    )
    expected = {"a.py::foreign", "a.py::unrelated"}
    if operation == "folder":
        expected.add("a.py::owned")
    assert {row["path"] for row in rows} == expected
    if operation != "retire":
        links = repo.execute(
            """
            MATCH (f:Entity {cf99_tag: $tag})-[:DEFINES]->(s:Entity)
            RETURN f.structure_project_id AS pid, s.structure_path AS path
            """,
            {"tag": tag},
        )
        expected_links = {(theirs, "a.py::foreign")}
        if operation == "folder":
            expected_links.add((None if legacy_file else mine, "a.py::owned"))
        assert {(row["pid"], row["path"]) for row in links} == expected_links


def test_a_foreign_function_cannot_hide_a_truncated_file(repo: _Repo, tag: str) -> None:
    mine, theirs = str(uuid.uuid4()), str(uuid.uuid4())
    _seed(repo, tag, name=tag, project_id=mine, paths=["a.py"], role="file")
    _seed(repo, tag, name=tag, project_id=theirs, paths=["a.py::other"], role="symbol")
    writer = StructureGraphWriter(neo4j=repo)
    for pid in (theirs, mine):
        if pid == mine:
            _seed(repo, tag, name=tag + "-old", project_id=mine, paths=["a.py::own"], role="symbol")
        repo.execute(
            """
            MATCH (f:Entity {cf99_tag: $tag, structure_role: 'file'}),
                  (s:Entity {cf99_tag: $tag, structure_role: 'symbol', structure_project_id: $pid})
            SET f.symbols_truncated = true
            CREATE (f)-[:DEFINES]->(s)
            """,
            {"tag": tag, "pid": pid},
        )
        assert writer.files_with_functions_left_out(tag, ["a.py"]) == (["a.py"] if pid == theirs else [])
