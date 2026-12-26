"""A large scan saved folder by folder, on both graph databases.

The rule under test: however a save is cut into steps, stopped or continued, the graph ends up as if
the last scan had been saved in one transaction.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlparse

import pytest

from menhir.infrastructure import structure_publication
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
from menhir.infrastructure.project_scanner import (
    CallEdge,
    CrossProjectRef,
    DirEntry,
    EndpointEntry,
    FileEntry,
    ImportEdge,
    NestedRepo,
    ProjectScanResult,
    SymbolEntry,
    TestEdge as _TestEdge,
)
from menhir.infrastructure.structure_publication import SaveStep
from menhir.infrastructure.structure_queries import StructureGraphWriter
from menhir.infrastructure.structure_write_fence import IdentityClaim, StaleStructureScan

pytestmark = [pytest.mark.online]

#: So small that a folder of the test project needs one or two steps.
_SMALL_STEP_KB = 250

#: Projects the test project points at. Per process, because test workers may share a graph.
_OTHERS = [f"{name}-{os.getpid()}" for name in ("other", "third", "nested")]


@dataclass
class _Project:
    """One indexed checkout in a disposable graph."""

    repo: Any
    adapter: MemoryGraphAdapter
    name: str = field(default_factory=lambda: f"folder-save-{uuid.uuid4().hex[:12]}")

    def __post_init__(self) -> None:
        self.root = f"/disposable/{self.name}"
        self.claim = IdentityClaim(
            project_id=str(uuid.uuid4()), root_key=root_key_for(self.root), generation=1, host=binding_host()
        )
        self.repo.execute(
            "CREATE (:ProjectIdentity {project_id: $id, state: 'bound', bound_host: $host, "
            "root_key: $key, claim_generation: 1, canonical_root_path: $root})",
            {"id": self.claim.project_id, "host": self.claim.host, "key": self.claim.root_key, "root": self.root},
        )

    def save(self, scan: ProjectScanResult, **kwargs: Any) -> dict[str, int]:
        return self.adapter.write_project_structure(self.begin(scan), "s", "u", **kwargs)

    def begin(self, scan: ProjectScanResult) -> ProjectScanResult:
        return replace(
            scan, name=self.name, root_path=self.root, project_id=self.claim.project_id,
            identity_generation=1, scan_generation=self.adapter.begin_structure_scan(self.claim),
        )

    def graph(self) -> list[str]:
        """Everything stored for the project, without ids, clock times and the marks of a save."""
        nodes = self.repo.execute(
            """
            MATCH (n:Entity {structure_project: $name})
            RETURN n.structure_path AS path, n.structure_role AS role, n.name AS name, n.content AS content,
                   n.symbol_signature AS signature, n.symbol_line AS line, n.file_mtime AS mtime,
                   coalesce(n.symbols_truncated, false) AS truncated, coalesce(n.hot_count, 0) AS heat,
                   n.structure_stack_root AS stack_root, n.scan_fingerprint AS fingerprint,
                   n.partial_index AS partial, n.files_indexed AS indexed, n.scanner_schema AS schema
            """,
            {"name": self.name},
        )
        edges = self.repo.execute(
            """
            MATCH (a:Entity {structure_project: $name})-[r]->(b:Entity)
            RETURN a.structure_path AS a, type(r) AS type, b.structure_path AS b, b.structure_project AS project
            """,
            {"name": self.name},
        )
        return sorted(repr(sorted(row.items())).replace(self.name, "<project>") for row in [*nodes, *edges])

    def drop(self) -> None:
        self.repo.execute("MATCH (n:Entity {structure_project: $name}) DETACH DELETE n", {"name": self.name})
        self.repo.execute(
            "MATCH (p:ProjectIdentity {project_id: $id}) DETACH DELETE p", {"id": self.claim.project_id}
        )


@pytest.fixture(params=["neo4j", "falkor"])
def new_project(request, tmp_path) -> Iterator[Callable[[], _Project]]:
    if request.param == "falkor":
        pytest.importorskip("redislite.falkordb_client")
        from menhir.infrastructure.falkor import FalkorLiteRepository

        repo: Any = FalkorLiteRepository(tmp_path / "project.rdb")
    else:
        uri = os.getenv("MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688")
        assert urlparse(uri).hostname in {"127.0.0.1", "localhost", "neo4j", "neo4j2", "neo4j3"}, uri
        repo = Neo4jRepository(
            uri=uri, database="neo4j", user="neo4j",
            password=os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword"),
        )
    adapter = MemoryGraphAdapter(repo)
    made: list[_Project] = []

    def make() -> _Project:
        made.append(_Project(repo, adapter))
        return made[-1]

    try:
        yield make
    finally:
        for project in made:
            project.drop()
        repo.execute("MATCH (n:Entity) WHERE n.structure_project IN $names DETACH DELETE n", {"names": _OTHERS})
        repo.close()


@pytest.fixture
def small_steps(monkeypatch) -> None:
    monkeypatch.setattr(structure_publication, "STEP_COST_KB", _SMALL_STEP_KB)


def _scan(version: int) -> ProjectScanResult:
    """Three versions of a project with calls between all its folders.

    Version 2 moves calls, renames functions, edits, adds and removes files, folders, tests,
    endpoints, dependencies and links to other projects. Version 3 edits one file.
    """
    second = version > 1
    folders = ["pkg/a", "pkg/b", "pkg/c", "pkg/new" if second else "pkg/old"]
    sources = [f"{folder}/m{i}.py" for folder in folders for i in range(4)] + ["main.py"]
    if second:
        sources.remove("pkg/b/m1.py")
    tests = [f"tests/test_m{i}.py" for i in range(3)]
    edited = {*(f"pkg/a/m{i}.py" for i in range(4)), "main.py", *(["pkg/b/m2.py"] if version == 3 else [])}
    names = {path: ["Box", "run", "stop" if second and "/a/" in path else "halt"] for path in sources + tests}
    functions = [f"{path}::{name}" for path in sources for name in names[path] if name != "Box"]
    callers = [f"{path}::{name}" for path in sources + tests for name in names[path] if name != "Box"]
    documents = ["CLAUDE.md"]
    files = [
        FileEntry(
            path, "document" if path in documents else "test" if path in tests else "file",
            f"About {path}" + (f", version {version}" if path in edited else ""),
            file_mtime=float(version if path in edited and second else 1), stack_root=".", test_runner="pytest",
        )
        for path in sources + tests + documents
    ]
    return ProjectScanResult(
        name="", root_path="", stack="python", description=f"Version {version}",
        directories=[DirEntry(p, "") for p in ["pkg", *folders, "tests"]],
        files=files,
        symbols=[
            SymbolEntry(
                path, name, "class" if name == "Box" else "function", line,
                f"def {name}(v={version if path in edited else 1})", f"{name} of {path}", "",
            )
            for path in sources + tests for line, name in enumerate(names[path], 1)
        ],
        call_edges=[
            CallEdge(caller, functions[(i * 7 + k * 5 + 2 * second) % len(functions)])
            for i, caller in enumerate(callers) for k in range(3)
        ],
        imports=[
            ImportEdge(path, sources[(i * 3 + 1 + second) % len(sources)])
            for i, path in enumerate(sources + tests) if path != sources[(i * 3 + 1 + second) % len(sources)]
        ],
        test_edges=[_TestEdge(path, sources[i + second]) for i, path in enumerate(tests)],
        endpoints=[EndpointEntry("add", "main.py", "mcp_tool"), EndpointEntry(f"list{second}", "main.py", "mcp_tool")],
        dependencies=["redis", "httpx" if second else "requests"],
        cross_project_refs=[CrossProjectRef(_OTHERS[0] if second else _OTHERS[1], "http", "main.py")],
        nested_repos=[] if second else [NestedRepo("vendor/nested", _OTHERS[2])],
        truncated_symbol_files=[] if second else ["pkg/c/m3.py"],
        scan_fingerprint=f"version-{version}",
        files_discovered=len(files), files_eligible=len(files), files_indexed=len(files), capped_files=[],
    )


def _stop_after(monkeypatch, steps: int) -> None:
    """Make the next save stop, as a killed server would, once *steps* steps are stored."""
    apply = SaveStep.apply
    left = [steps]

    def failing(self: SaveStep, writer: StructureGraphWriter) -> dict[str, int]:
        saved = apply(self, writer)
        if not left[0]:
            raise ConnectionError("stopped inside a step")
        left[0] -= 1
        return saved

    monkeypatch.setattr(SaveStep, "apply", failing)


def _steps(project: _Project, scan: ProjectScanResult) -> list[SaveStep]:
    return structure_publication.plan_folder_saves(StructureGraphWriter(project.repo), project.begin(scan), "s", "u") or []


def test_both_ways_of_saving_store_the_same_graph(new_project, monkeypatch):
    whole, folders = new_project(), new_project()
    for version in (1, 2, 3, 1):
        whole.save(_scan(version))
        with monkeypatch.context() as patch:
            patch.setattr(structure_publication, "STEP_COST_KB", _SMALL_STEP_KB)
            assert len(_steps(folders, _scan(version))) > (1 if version == 3 else 5)
            folders.save(_scan(version))
        assert folders.graph() == whole.graph(), f"version {version}"


@pytest.mark.timeout(180)
@pytest.mark.parametrize("start", [None, 1])
def test_a_save_stopped_anywhere_is_finished_by_the_next_scan(new_project, small_steps, monkeypatch, start):
    clean = new_project()
    if start:
        clean.save(_scan(start))
    total = len(_steps(clean, _scan(2)))
    clean.save(_scan(2))
    expected = clean.graph()
    assert total > 8
    for stop in range(1, total, 2):
        project = new_project()
        if start:
            project.save(_scan(start))
        with monkeypatch.context() as patch:
            _stop_after(patch, stop)
            with pytest.raises(ConnectionError):
                project.save(_scan(2))
        coverage = StructureGraphWriter(project.repo).get_project_coverage(project.name)
        assert coverage["partial_index"] is True
        assert project.adapter.get_scan_fingerprint(project.name) is None
        assert coverage["first_scan"] is (coverage["folders_pending"] > 0 and start is None)
        project.save(_scan(2))
        assert project.graph() == expected, f"stopped after {stop} of {total} steps"


def test_a_stopped_save_can_be_overtaken_by_other_content(new_project, small_steps, monkeypatch):
    clean, project = new_project(), new_project()
    clean.save(_scan(1))
    project.save(_scan(1))
    for version in (2, 3):
        with monkeypatch.context() as patch:
            _stop_after(patch, 4)
            with pytest.raises(ConnectionError):
                project.save(_scan(version))
    project.save(_scan(1))
    # Only the count of edits differs: this project's files did change on the way.
    project.repo.execute("MATCH (n:Entity {structure_project: $name}) SET n.hot_count = 0", {"name": project.name})
    assert project.graph() == clean.graph()


def test_a_finished_folder_is_not_saved_again(new_project, small_steps, monkeypatch):
    project = new_project()
    with monkeypatch.context() as patch:
        _stop_after(patch, 6)
        with pytest.raises(ConnectionError):
            project.save(_scan(1))
    pending = StructureGraphWriter(project.repo).get_project_coverage(project.name)["folders_pending"]
    assert 0 < pending < 6
    assert sum(op.done for step in _steps(project, _scan(1)) for op in step.ops) == pending
    project.save(_scan(1))
    assert len(_steps(project, _scan(1))) == 1


def _choosing(scan: ProjectScanResult, folders: list[str]) -> ProjectScanResult:
    """*scan* as the scanner makes it when only *folders* keep their functions."""
    kept = {f.rel_path for f in scan.files if not folders or f.rel_path.startswith(tuple(f"{x}/" for x in folders))}
    symbols = [s for s in scan.symbols if s.file_path in kept]
    names = {f"{s.file_path}::{s.name}" for s in symbols}
    return replace(
        scan, symbols=symbols, function_folders=folders, scan_fingerprint=f"{scan.scan_fingerprint} {folders}",
        call_edges=[e for e in scan.call_edges if {e.caller_path, e.callee_path} <= names],
        truncated_symbol_files=sorted({s.file_path for s in scan.symbols} - kept),
    )


@pytest.mark.parametrize("by_folder", [False, True])
def test_a_new_choice_of_function_folders_adds_and_removes_functions(new_project, monkeypatch, by_folder):
    """No file changed, so nothing but the choice says that its functions must be written or go."""
    if by_folder:
        monkeypatch.setattr(structure_publication, "STEP_COST_KB", _SMALL_STEP_KB)
    project = new_project()
    for folders in ([], ["pkg/a"], ["pkg/b", "tests"], ["pkg"], []):
        project.save(_choosing(_scan(2), folders))
        clean = new_project()
        clean.save(_choosing(_scan(2), folders))
        assert project.graph() == clean.graph(), folders
        assert project.adapter.get_scan_folders(project.claim.project_id)["function_folders"] == folders
        coverage = StructureGraphWriter(project.repo).get_project_coverage(project.name)
        assert coverage["function_folders"] == folders and coverage["partial_index"] is False


def test_filling_in_a_folder_does_not_save_its_callers_again(new_project, small_steps):
    """Every folder calls into every other one, so all of them have new calls to store."""
    project = new_project()
    project.save(_choosing(_scan(2), ["pkg/a", "pkg/b", "tests"]))
    saved = project.save(_choosing(_scan(2), ["pkg/a", "pkg/b", "pkg/c", "tests"]))
    files = [f.rel_path for f in _scan(2).files if f.rel_path.startswith("pkg/c/")]
    assert saved["entities"] == 1 + len(files) * (1 + 3)  # the project, and each file with its three functions
    clean = new_project()
    clean.save(_choosing(_scan(2), ["pkg/a", "pkg/b", "pkg/c", "tests"]))
    assert project.graph() == clean.graph()
    assert len(_steps(project, _choosing(_scan(2), ["pkg/a", "pkg/b", "pkg/c", "tests"]))) == 1


@pytest.mark.timeout(180)
def test_filling_in_stopped_anywhere_is_finished_by_the_next_scan(new_project, small_steps, monkeypatch):
    before, after = _choosing(_scan(2), ["pkg/a", "tests"]), _choosing(_scan(2), ["pkg", "tests"])
    clean = new_project()
    clean.save(before)
    total = len(_steps(clean, after))
    clean.save(after)
    assert total > 4
    for stop in range(1, total):
        project = new_project()
        project.save(before)
        with monkeypatch.context() as patch:
            _stop_after(patch, stop)
            with pytest.raises(ConnectionError):
                project.save(after)
        project.save(after)
        assert project.graph() == clean.graph(), f"stopped after {stop} of {total} steps"


def test_a_stopped_save_keeps_the_new_choice(new_project, small_steps, monkeypatch):
    """The scan that continues it may be the watcher's, which only knows the stored choice."""
    project = new_project()
    project.save(_choosing(_scan(1), []))
    with monkeypatch.context() as patch:
        _stop_after(patch, 1)
        with pytest.raises(ConnectionError):
            project.save(_choosing(_scan(1), ["pkg/a"]))
    assert project.adapter.get_scan_folders(project.claim.project_id)["function_folders"] == ["pkg/a"]
    project.save(replace(_choosing(_scan(1), ["pkg/a"]), function_folders=None))  # a scan that does not say
    assert project.adapter.get_scan_folders(project.claim.project_id)["function_folders"] == ["pkg/a"]


def test_a_small_change_to_a_large_project_is_one_transaction(new_project, monkeypatch):
    project = new_project()
    with monkeypatch.context() as patch:
        patch.setattr(structure_publication, "STEP_COST_KB", _SMALL_STEP_KB)
        project.save(_scan(1))
    assert len(_steps(project, _scan(2))) == 1
    project.save(_scan(2))
    whole = new_project()
    whole.save(_scan(1))
    whole.save(_scan(2))
    assert project.graph() == whole.graph()


def test_a_newer_scan_stops_the_older_save_between_steps(new_project, small_steps, monkeypatch):
    project = new_project()
    apply, seen = SaveStep.apply, []

    def overtaken(self: SaveStep, writer: StructureGraphWriter) -> dict[str, int]:
        seen.append(self)
        return apply(self, writer)

    publish_steps = structure_publication.plan_folder_saves

    def plan(*args: Any) -> list[SaveStep] | None:
        steps = publish_steps(*args)
        project.adapter.begin_structure_scan(project.claim)
        return steps

    monkeypatch.setattr(SaveStep, "apply", overtaken)
    with monkeypatch.context() as patch:
        patch.setattr(structure_publication, "plan_folder_saves", plan)
        with pytest.raises(StaleStructureScan):
            project.save(_scan(1))
    assert StructureGraphWriter(project.repo).get_project_coverage(project.name)["known"] is False
    project.save(_scan(1))
    assert project.adapter.get_scan_fingerprint(project.name) == "version-1"


def test_an_observation_cut_short_can_be_sent_again(new_project, small_steps, monkeypatch):
    project = new_project()
    with monkeypatch.context() as patch:
        _stop_after(patch, 3)
        with pytest.raises(ConnectionError):
            project.save(_scan(1), observation_at=100)
    project.save(_scan(1), observation_at=100)
    with pytest.raises(StaleStructureScan):
        project.save(_scan(2), observation_at=100)
    project.save(_scan(2), observation_at=101)


def _without(scan: ProjectScanResult, gone: set[str], **changes: Any) -> ProjectScanResult:
    def kept(path: str) -> bool:
        return path.split("::")[0] not in gone

    return replace(
        scan, files=[f for f in scan.files if kept(f.rel_path)],
        symbols=[s for s in scan.symbols if kept(s.file_path)],
        call_edges=[c for c in scan.call_edges if kept(c.caller_path) and kept(c.callee_path)],
        imports=[i for i in scan.imports if kept(i.source_path) and kept(i.target_path)],
        test_edges=[t for t in scan.test_edges if kept(t.test_path) and kept(t.source_path)],
        files_indexed=sum(kept(f.rel_path) for f in scan.files), scan_fingerprint="changed", **changes,
    )


def test_a_deleted_file_goes_although_the_limit_cut_the_list(new_project, small_steps):
    """The walk sees every file, so only one the limit left out may be missing and still exist."""
    project = new_project()
    project.save(_scan(1))
    project.save(_without(
        _scan(1), {"pkg/a/m1.py", "pkg/c/m2.py"}, capped_files=["pkg/c/m2.py"],
        files_eligible=len(_scan(1).files) - 1,
    ))
    writer = StructureGraphWriter(project.repo)
    assert writer.which_paths_indexed(project.name, ["pkg/a/m1.py", "pkg/c/m2.py"]) == {"pkg/c/m2.py"}
    assert writer.get_project_coverage(project.name)["partial_index"] is True
    # An uploaded scan does not say which files its limit left out: nothing is known to be gone.
    project.save(_without(
        _scan(1), {"pkg/b/m1.py"}, capped_files=None, files_eligible=len(_scan(1).files) + 5,
    ))
    assert writer.which_paths_indexed(project.name, ["pkg/b/m1.py"]) == {"pkg/b/m1.py"}


def test_a_file_that_could_not_be_read_keeps_what_is_stored(new_project, monkeypatch):
    unread = "pkg/b/m2.py"
    whole, folders = new_project(), new_project()
    scan = _scan(1)
    scan = replace(
        scan, symbols=[s for s in scan.symbols if s.file_path != unread],
        call_edges=[c for c in scan.call_edges if unread not in (c.caller_path.split("::")[0], c.callee_path.split("::")[0])],
        imports=[i for i in scan.imports if i.source_path != unread], import_sources_unread=[unread],
        scan_fingerprint="unread",
    )
    for project, budget in ((whole, structure_publication.STEP_COST_KB), (folders, _SMALL_STEP_KB)):
        with monkeypatch.context() as patch:
            patch.setattr(structure_publication, "STEP_COST_KB", budget)
            project.save(_scan(1))
            project.save(scan)
    assert folders.graph() == whole.graph()
    with monkeypatch.context() as patch:
        patch.setattr(structure_publication, "STEP_COST_KB", _SMALL_STEP_KB)
        folders.save(_scan(1))
    whole.save(_scan(1))
    assert folders.graph() == whole.graph()


def test_memories_stay_linked_to_a_file_that_is_saved_again(new_project, small_steps):
    project = new_project()
    project.save(_scan(1))
    project.repo.execute(
        "MATCH (f:Entity {structure_project: $name, structure_path: 'pkg/a/m0.py'}) "
        "CREATE (:Entity {uuid: $uuid, structure_project: $name, name: 'note'})-[:ANCHORED_TO]->(f)",
        {"name": project.name, "uuid": str(uuid.uuid4())},
    )
    project.save(_scan(2))
    linked = StructureGraphWriter(project.repo).query_blast_radius(project.name, ["pkg/a/m0.py"])
    assert [memory["name"] for memory in linked["related_memories"]] == ["note"]


def test_an_answer_is_asked_again_when_a_save_moves_the_graph(new_project, small_steps, monkeypatch):
    from menhir.infrastructure.graph_structure_reads import GraphStructureReads

    project = new_project()
    project.save(_scan(1))
    first_part = GraphStructureReads._blast_radius
    answers: list[dict[str, Any]] = []

    def moved(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        answers.append(first_part(self, *args, **kwargs))
        if len(answers) == 1:
            project.save(_scan(2))
        return answers[-1]

    monkeypatch.setattr(GraphStructureReads, "_blast_radius", moved)
    radius = StructureGraphWriter(project.repo).query_blast_radius(project.name, ["pkg/a/m0.py"])
    assert len(answers) == 2
    assert radius == answers[1] != answers[0]
