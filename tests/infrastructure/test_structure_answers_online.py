"""#911 against real Neo4j and FalkorDB: which paths an answer may treat as indexed.

Only a node whose role is an indexed file role counts as a file. A directory, a symbol path,
"." (the project node) and a retired (removed) file are named in ``unindexed_paths``; the first
three also get their role in ``non_file_paths``, and the retired row is omitted. A mixed file
and directory request reports only the directory, while a real Python file counts as indexed.
``affected_tests`` of "." returns the project's suite commands without reporting "." as
unindexed, and ``query_context`` on a directory returns an "error" key.

The project listing reports the bound host, indexed commit and dirty flag: a same-host project,
one bound to another host, one bound to a "remote:<label>" host, and a project node with no
ProjectIdentity ("bound_host" empty). Every scan is published through ``MemoryGraphAdapter`` on
both engines, and every test drops what it created. A hand-written IMPORTS and TESTS edge from
one project into another's file never shows up in the asked project's imports, tests or blast
radius, which still report that project's own rows. Run with ``pytest --run-online``.
"""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
from menhir.infrastructure.project_scanner import FileEntry, ProjectScanner
from menhir.infrastructure.structure_queries import StructureGraphWriter
from menhir.infrastructure.structure_write_fence import IdentityClaim

pytestmark = [pytest.mark.online]


@pytest.fixture(params=["neo4j", "falkor"])
def engine_repo(request, tmp_path):
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "answers.rdb")
    try:
        yield repo
    finally:
        repo.close()


# ---------------------------------------------------------------------------
# Fixture: identities, publication, cleanup
# ---------------------------------------------------------------------------


def _fresh(tag: str) -> tuple[str, str]:
    suffix = uuid.uuid4().hex[:10]
    return f"{tag}-{suffix}", f"{tag}-id-{suffix}"


def _claim_for(project_id: str, root: Path) -> IdentityClaim:
    """The claim a scan of *root* under *project_id* presents when it writes."""
    return IdentityClaim(
        project_id=project_id,
        root_key=root_key_for(str(root)),
        generation=1,
        host=binding_host(),
    )


def _identity(engine: Any, project_id: str, root: Path) -> IdentityClaim:
    """Bind *project_id* at *root* and return the claim a scan of that root presents."""
    engine.execute(
        """CREATE (p:ProjectIdentity {project_id: $id, state: 'bound', bound_host: $host,
        root_key: $root_key, claim_generation: 1, canonical_root_path: $root})""",
        {
            "id": project_id,
            "host": binding_host(),
            "root_key": root_key_for(str(root)),
            "root": str(root),
        },
    )
    return _claim_for(project_id, root)


def _write_file(root: Path, rel: str, content: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    # A distinct mtime, so the writer's incremental diff sees the edit.
    stamp = time.time() + 10
    os.utime(path, (stamp, stamp))


def _publish_scan(engine: Any, scan: Any, claim: IdentityClaim) -> None:
    """Publish *scan* through the adapter with a graph-issued scan generation."""
    adapter = MemoryGraphAdapter(engine)
    scan.scan_generation = adapter.begin_structure_scan(claim)
    adapter.write_project_structure(scan, "s", "u")


def _publish_tree(
    engine: Any,
    root: Path,
    name: str,
    claim: IdentityClaim,
    *,
    commit: str = "",
    dirty: bool = False,
) -> None:
    """Scan the real tree at *root* and publish the scan through the adapter."""
    scan = ProjectScanner().scan(root, name=name)
    scan.project_id = claim.project_id
    scan.identity_generation = claim.generation
    scan.indexed_commit = commit
    scan.indexed_dirty = dirty
    _publish_scan(engine, scan, claim)


def _drop_names(engine: Any, names: list[str], identity_ids: list[str]) -> None:
    for name in names:
        engine.execute("MATCH (n:Entity {structure_project: $p}) DETACH DELETE n", {"p": name})
        engine.execute("MATCH (l:StructureNameLock {name: $p}) DETACH DELETE l", {"p": name})
    for identity_id in identity_ids:
        engine.execute(
            "MATCH (p:ProjectIdentity {project_id: $id}) DETACH DELETE p", {"id": identity_id}
        )


def _drop_uuids(engine: Any, uuids: list[str]) -> None:
    if uuids:
        engine.execute("MATCH (n) WHERE n.uuid IN $uuids DETACH DELETE n", {"uuids": list(uuids)})


def _reader(engine: Any) -> StructureGraphWriter:
    return StructureGraphWriter(engine)


def _role(engine: Any, name: str, path: str) -> str | None:
    rows = engine.execute(
        "MATCH (n:Entity {structure_project: $p, structure_path: $path}) "
        "RETURN n.structure_role AS role",
        {"p": name, "path": path},
    )
    return str(rows[0]["role"]) if rows else None


def _anchor_to_file(engine: Any, name: str, path: str) -> str:
    """A memory anchored to the row at *path*, keeping a retired row from being collected."""
    rows = engine.execute(
        "MATCH (n:Entity {structure_project: $p, structure_path: $path}) RETURN n.uuid AS uuid",
        {"p": name, "path": path},
    )
    assert len(rows) == 1, f"no single row at {path}: {rows}"
    memory = str(uuid.uuid4())
    engine.execute(
        """MATCH (n:Entity {uuid: $row})
        CREATE (m:Entity {uuid: $memory, name: 'remember this file',
            content: 'remember this file', type: 'SEMANTIC', scope: 'PERSISTENT',
            source: 'test', group_id: '', user_flagged: false})
        CREATE (m)-[:ANCHORED_TO]->(n)""",
        {"row": str(rows[0]["uuid"]), "memory": memory},
    )
    return memory


# ---------------------------------------------------------------------------
# Case 1 -- query_blast_radius: non-file, project, retired and mixed paths
# ---------------------------------------------------------------------------


def test_blast_radius_names_non_file_and_retired_paths(engine_repo, tmp_path) -> None:
    name, project_id = _fresh("scope-blast")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "pyproject.toml", "[project]\nname = 'p'\n")
    _write_file(root, "pkg/core.py", "def alpha():\n    return 1\n")
    _write_file(root, "pkg/gone.py", "def omega():\n    return 2\n")
    claim = _identity(engine_repo, project_id, root)
    seeded: list[str] = []
    try:
        _publish_tree(engine_repo, root, name, claim)
        seeded.append(_anchor_to_file(engine_repo, name, "pkg/gone.py"))
        (root / "pkg" / "gone.py").unlink()
        _publish_tree(engine_repo, root, name, claim)
        assert _role(engine_repo, name, "pkg/gone.py") == "removed_file"

        reader = _reader(engine_repo)

        directory = reader.query_blast_radius(name, ["pkg"])
        assert directory["unindexed_paths"] == ["pkg"]
        assert directory["non_file_paths"] == {"pkg": "directory"}

        symbol = reader.query_blast_radius(name, ["pkg/core.py::alpha"])
        assert symbol["unindexed_paths"] == ["pkg/core.py::alpha"]
        assert symbol["non_file_paths"] == {"pkg/core.py::alpha": "symbol"}

        project = reader.query_blast_radius(name, ["."])
        assert project["unindexed_paths"] == ["."]
        assert project["non_file_paths"] == {".": "project"}

        retired = reader.query_blast_radius(name, ["pkg/gone.py"])
        assert retired["unindexed_paths"] == ["pkg/gone.py"]
        assert retired["non_file_paths"] == {}

        mixed = reader.query_blast_radius(name, ["pkg/core.py", "pkg"])
        assert mixed["unindexed_paths"] == ["pkg"]
        assert mixed["non_file_paths"] == {"pkg": "directory"}
        assert reader.which_paths_indexed(name, ["pkg/core.py"]) == {"pkg/core.py"}
    finally:
        _drop_names(engine_repo, [name], [project_id])
        _drop_uuids(engine_repo, seeded)


# ---------------------------------------------------------------------------
# Case 2 -- query_affected_tests: "." stands for the project's own suites
# ---------------------------------------------------------------------------


def test_affected_tests_on_dot_returns_suites_without_reporting_dot(engine_repo, tmp_path) -> None:
    name, project_id = _fresh("scope-dot")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "pyproject.toml", "[project]\nname = 'p'\n")
    _write_file(root, "pkg/core.py", "def alpha():\n    return 1\n")
    claim = _identity(engine_repo, project_id, root)
    try:
        _publish_tree(engine_repo, root, name, claim)
        reader = _reader(engine_repo)
        result = reader.query_affected_tests(name, ["."])
        assert "." not in result["unindexed_paths"]
        assert "." not in result["non_file_paths"]
        assert result["test_commands"] == reader.query_affected_tests(name)["test_commands"]
        assert result["test_commands"] == ["pytest"]
    finally:
        _drop_names(engine_repo, [name], [project_id])


# ---------------------------------------------------------------------------
# Case 3 -- query_files: scanned documents, not ingested ones
# ---------------------------------------------------------------------------


def test_query_files_lists_scanned_documents_not_ingested_ones(engine_repo, tmp_path) -> None:
    name, project_id = _fresh("scope-files")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "pyproject.toml", "[project]\nname = 'p'\n")
    _write_file(root, "pkg/core.py", "def alpha():\n    return 1\n")
    _write_file(root, ".agent/README.md", "# Orientation\n")
    claim = _identity(engine_repo, project_id, root)
    try:
        _publish_tree(engine_repo, root, name, claim)
        MemoryGraphAdapter(engine_repo).write_document(
            str(root / "docs" / "guide.md"),
            "ingested body",
            project=name,
            structure_path="docs/guide.md",
            project_id=claim.project_id,
            identity_generation=claim.generation,
            identity_root=str(root),
            session_id="s",
            user_id="u",
        )
        listed = {row["path"]: row["role"] for row in _reader(engine_repo).query_files(name)}
        assert listed.get(".agent/README.md") == "document"
        assert "docs/guide.md" not in listed
    finally:
        _drop_names(engine_repo, [name], [project_id])


# ---------------------------------------------------------------------------
# Case 3b -- query_documents: absolute filters find scanned and ingested docs
# ---------------------------------------------------------------------------


def test_query_documents_absolute_filter_finds_scanned_and_ingested(
    engine_repo, tmp_path
) -> None:
    name, project_id = _fresh("scope-docs")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "pyproject.toml", "[project]\nname = 'p'\n")
    _write_file(root, "docs/readme.md", "# Docs\n")
    claim = _identity(engine_repo, project_id, root)
    ingested = str((root / "docs" / "guide.md").resolve())
    try:
        scan = ProjectScanner().scan(root, name=name)
        # The scanner's bounded orientation set lives under .agent; this fixture needs a
        # scanned document under docs/ so the same folder holds scanned and ingested rows.
        scan.files.append(FileEntry("docs/readme.md", role="document", description="# Docs"))
        scan.files_discovered = len(scan.files)
        scan.files_eligible = len(scan.files)
        scan.files_indexed = len(scan.files)
        scan.project_id = claim.project_id
        scan.identity_generation = claim.generation
        _publish_scan(engine_repo, scan, claim)
        MemoryGraphAdapter(engine_repo).write_document(
            ingested,
            "ingested body",
            project=name,
            structure_path=ingested,
            project_id=claim.project_id,
            identity_generation=claim.generation,
            identity_root=str(root),
            session_id="s",
            user_id="u",
        )
        reader = _reader(engine_repo)
        folder = reader.query_documents(name, path_filter=str(root / "docs"))
        assert {row["path"] for row in folder} == {"docs/readme.md", ingested}
        for spelling in ("docs", "./docs", "docs/"):
            relative = reader.query_documents(name, path_filter=spelling)
            assert {row["path"] for row in relative} == {"docs/readme.md", ingested}, spelling
        exact = reader.query_documents(name, path_filter=ingested)
        assert [row["path"] for row in exact] == [ingested]
    finally:
        _drop_names(engine_repo, [name], [project_id])


# ---------------------------------------------------------------------------
# Case 4 -- query_context on a directory
# ---------------------------------------------------------------------------


def test_query_context_on_a_directory_reports_an_error(engine_repo, tmp_path) -> None:
    name, project_id = _fresh("scope-context")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "pyproject.toml", "[project]\nname = 'p'\n")
    _write_file(root, "pkg/core.py", "def alpha():\n    return 1\n")
    claim = _identity(engine_repo, project_id, root)
    try:
        _publish_tree(engine_repo, root, name, claim)
        reader = _reader(engine_repo)
        assert "error" in reader.query_context(name, "pkg")
        assert "error" not in reader.query_context(name, "pkg/core.py")
    finally:
        _drop_names(engine_repo, [name], [project_id])


# ---------------------------------------------------------------------------
# Case 5 -- list_structure_projects: bound host, commit and dirty flag
# ---------------------------------------------------------------------------


def test_list_structure_projects_reports_binding_commit_and_dirty(engine_repo, tmp_path) -> None:
    same, same_id = _fresh("scope-same")
    other, other_id = _fresh("scope-other")
    remote, remote_id = _fresh("scope-remote")
    orphan, orphan_id = _fresh("scope-orphan")
    specs = [
        (same, same_id, "same-commit", True),
        (other, other_id, "other-commit", False),
        (remote, remote_id, "remote-commit", True),
        (orphan, orphan_id, "orphan-commit", False),
    ]
    other_host = "other-host.invalid"
    try:
        for index, (name, project_id, commit, dirty) in enumerate(specs):
            root = (tmp_path / f"proj{index}").resolve()
            _write_file(root, "pyproject.toml", "[project]\nname = 'p'\n")
            _write_file(root, "pkg/core.py", "def alpha():\n    return 1\n")
            claim = _identity(engine_repo, project_id, root)
            _publish_tree(engine_repo, root, name, claim, commit=commit, dirty=dirty)

        engine_repo.execute(
            "MATCH (p:ProjectIdentity {project_id: $id}) SET p.bound_host = $host",
            {"id": other_id, "host": other_host},
        )
        engine_repo.execute(
            "MATCH (p:ProjectIdentity {project_id: $id}) SET p.bound_host = $host",
            {"id": remote_id, "host": "remote:laptop"},
        )
        engine_repo.execute(
            "MATCH (p:ProjectIdentity {project_id: $id}) DETACH DELETE p",
            {"id": orphan_id},
        )

        listed = {
            row["name"]: row
            for row in MemoryGraphAdapter(engine_repo).list_structure_projects()
        }
        assert listed[same]["bound_host"] == binding_host()
        assert listed[same]["indexed_commit"] == "same-commit"
        assert listed[same]["indexed_dirty"] is True
        assert listed[other]["bound_host"] == other_host
        assert listed[other]["indexed_commit"] == "other-commit"
        assert listed[other]["indexed_dirty"] is False
        assert listed[remote]["bound_host"] == "remote:laptop"
        assert listed[remote]["indexed_commit"] == "remote-commit"
        assert listed[remote]["indexed_dirty"] is True
        assert listed[orphan]["bound_host"] == ""
        assert listed[orphan]["indexed_commit"] == "orphan-commit"
        assert listed[orphan]["indexed_dirty"] is False
    finally:
        _drop_names(
            engine_repo,
            [same, other, remote, orphan],
            [same_id, other_id, remote_id, orphan_id],
        )


# ---------------------------------------------------------------------------
# Case 6 -- project scoping: another project's edges into a file are not rows
# ---------------------------------------------------------------------------


def _plant_foreign_edge(
    engine: Any,
    rel_type: str,
    source: tuple[str, str],
    target: tuple[str, str],
) -> None:
    """Create one edge from *source* to *target* the way the writer draws it, and assert it landed.

    Both ends are named by (project, path). The writer only ever links two rows of the project
    being published, so an edge from one project's file into another's is exactly the cross
    boundary the readers must not traverse. The CREATE must return a row: an unmatched MATCH
    would otherwise leave the test passing with no edge at all.
    """
    rows = engine.execute(
        f"""
        MATCH (s:Entity {{structure_project: $sp, structure_path: $spath}})
        MATCH (t:Entity {{structure_project: $tp, structure_path: $tpath}})
        CREATE (s)-[r:{rel_type}]->(t)
        RETURN count(r) AS cnt
        """,
        {"sp": source[0], "spath": source[1], "tp": target[0], "tpath": target[1]},
    )
    assert rows and int(rows[0]["cnt"]) == 1, f"{rel_type} edge not created: {rows}"


def test_readers_answer_with_the_asked_project_only(engine_repo, tmp_path) -> None:
    a_name, a_id = _fresh("scope-a")
    b_name, b_id = _fresh("scope-b")
    a_root = (tmp_path / "proj-a").resolve()
    b_root = (tmp_path / "proj-b").resolve()
    # A: an importer and a test of pkg/core.py, both real scanned files.
    _write_file(a_root, "pyproject.toml", "[project]\nname = 'a'\n")
    _write_file(a_root, "pkg/core.py", "def alpha():\n    return 1\n")
    _write_file(
        a_root,
        "pkg/user.py",
        "from pkg.core import alpha\n\n\ndef beta():\n    return alpha()\n",
    )
    _write_file(a_root, "tests/test_core.py", "def test_alpha():\n    assert 1 == 1\n")
    # B: names that cannot collide with A's files.
    _write_file(b_root, "pyproject.toml", "[project]\nname = 'b'\n")
    _write_file(b_root, "otherpkg/foreign.py", "def gamma():\n    return 2\n")
    _write_file(b_root, "tests/test_foreign.py", "def test_gamma():\n    assert 2 == 2\n")
    try:
        _publish_tree(engine_repo, a_root, a_name, _identity(engine_repo, a_id, a_root))
        _publish_tree(engine_repo, b_root, b_name, _identity(engine_repo, b_id, b_root))

        # Same types, direction and endpoints as the writer's own batches: importer -> imported,
        # test -> source. A reader that omitted structure_project would follow these into B.
        _plant_foreign_edge(
            engine_repo, "IMPORTS", (b_name, "otherpkg/foreign.py"), (a_name, "pkg/core.py")
        )
        _plant_foreign_edge(
            engine_repo, "IMPORTS", (a_name, "pkg/core.py"), (b_name, "otherpkg/foreign.py")
        )
        _plant_foreign_edge(
            engine_repo, "TESTS", (b_name, "tests/test_foreign.py"), (a_name, "pkg/core.py")
        )

        reader = _reader(engine_repo)

        imports = reader.query_imports(a_name, "pkg/core.py")
        assert imports["imports"] == []
        assert imports["imported_by"] == ["pkg/user.py"]
        assert "foreign" not in repr(imports)

        tests = reader.query_tests(a_name, "pkg/core.py")
        assert tests == [{"test": "tests/test_core.py", "source": "pkg/core.py"}]
        assert "foreign" not in repr(tests)
        assert reader.query_tests(a_name) == tests

        radius = reader.query_blast_radius(a_name, ["pkg/core.py"])
        assert radius["directly_affected"] == ["pkg/user.py"]
        assert radius["transitively_affected"] == []
        assert radius["affected_tests"] == [
            {"test": "tests/test_core.py", "covers": "pkg/core.py", "via": "name"}
        ]
        assert all(c["caller_file"] == "pkg/user.py" for c in radius["function_callers"])
        assert all(row["file"] == "pkg/core.py" for row in radius["uncertain_callers"] or [])
        assert all(
            row["file_path"] in ("pkg/core.py", "pkg/user.py") for row in radius["open_todos"]
        )
        assert all(row["linked_file"] == "pkg/core.py" for row in radius["related_memories"])
        assert "foreign" not in repr(radius)
    finally:
        _drop_names(engine_repo, [a_name, b_name], [a_id, b_id])
