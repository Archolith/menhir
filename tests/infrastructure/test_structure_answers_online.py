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
both engines, and every test drops what it created. Run with ``pytest --run-online``.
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
from menhir.infrastructure.project_scanner import ProjectScanner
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
