"""Gate B structure publication against a disposable Neo4j instance."""

from __future__ import annotations

import asyncio
import faulthandler
import math
import os
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
from menhir.infrastructure.project_scanner import (
    CallEdge,
    CrossProjectRef,
    FileEntry,
    ImportEdge,
    NameUse,
    ProjectScanResult,
    SymbolEntry,
)
from menhir.infrastructure.project_scanner_core import REMOTE_MAX_KEY_FILES, REMOTE_MAX_SYMBOLS
from menhir.infrastructure.structure_queries import StructureGraphWriter
from menhir.infrastructure.structure_write_fence import IdentityClaim, StaleStructureScan

pytestmark = [pytest.mark.online]


@pytest.fixture
def graph(request, tmp_path):
    uri = os.getenv("MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688")
    # Disposable instances only: loopback locally and on GitHub, the `neo4j` service container on
    # the Forgejo runner (job containers reach services by name, not localhost; one service per
    # xdist worker, so neo4j, neo4j2 and neo4j3).
    assert urlparse(uri).hostname in {"127.0.0.1", "localhost", "neo4j", "neo4j2", "neo4j3"}, uri
    if getattr(request, "param", "neo4j") == "falkor":
        pytest.importorskip("redislite.falkordb_client")
        from menhir.infrastructure.falkor import FalkorLiteRepository

        repo = FalkorLiteRepository(tmp_path / "project.rdb")
    else:
        repo = Neo4jRepository(
            uri=uri, database="neo4j", user="neo4j",
            password=os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword"),
        )
    name = f"gateb-structure-{uuid.uuid4().hex[:12]}"
    project_id = str(uuid.uuid4())
    root = f"C:/disposable/{name}"
    claim = IdentityClaim(
        project_id=project_id, root_key=root_key_for(root), generation=1,
        host=binding_host(),
    )
    repo.execute(
        """
        CREATE (p:ProjectIdentity {
          project_id: $id, state: 'bound', bound_host: $host,
          root_key: $root_key, claim_generation: 1,
          canonical_root_path: $root
        })
        """,
        {"id": project_id, "host": claim.host, "root_key": claim.root_key,
         "root": root},
    )
    adapter = MemoryGraphAdapter(repo)
    try:
        yield repo, adapter, name, root, claim
    finally:
        while repo.execute(  # in pieces: the largest project here does not fit one transaction
            "MATCH (n:Entity {structure_project: $name}) WITH n LIMIT 5000 DETACH DELETE n "
            "RETURN count(*) AS deleted", {"name": name},
        )[0]["deleted"]:
            pass
        repo.execute("MATCH (p:ProjectIdentity {project_id: $id}) DETACH DELETE p",
                     {"id": project_id})
        repo.close()


def _scan(name: str, root: str, claim: IdentityClaim, fingerprint: str,
          path: str, generation: int | None) -> ProjectScanResult:
    return ProjectScanResult(
        name=name, root_path=root, stack="python", description="fixture",
        files=[FileEntry(rel_path=path, file_mtime=1.0)],
        files_discovered=1, files_eligible=1, files_indexed=1,
        scan_fingerprint=fingerprint, project_id=claim.project_id,
        identity_generation=claim.generation, scan_generation=generation,
    )


def _state(repo: Neo4jRepository, name: str) -> list[dict]:
    return repo.execute(
        """
        MATCH (n:Entity {structure_project: $name})
        RETURN n.structure_path AS path, n.scan_fingerprint AS fingerprint
        ORDER BY path
        """, {"name": name},
    )


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_late_scan_and_missing_token_cannot_replace_newer_publication(graph):
    repo, adapter, name, root, claim = graph
    old_token = adapter.begin_structure_scan(claim)
    new_token = adapter.begin_structure_scan(claim)
    assert new_token == old_token + 1

    adapter.write_project_structure(
        _scan(name, root, claim, "new", "src/new.py", new_token), "s", "u",
    )
    before = _state(repo, name)
    assert {row["path"] for row in before} == {".", "src/new.py"}

    with pytest.raises(StaleStructureScan):
        adapter.write_project_structure(
            _scan(name, root, claim, "old", "src/old.py", old_token), "s", "u",
        )
    with pytest.raises(StaleStructureScan):
        adapter.write_project_structure(
            _scan(name, root, claim, "missing", "src/old.py", None), "s", "u",
        )
    assert _state(repo, name) == before


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_mid_publication_exception_rolls_back_entities_and_fingerprint(graph, monkeypatch):
    repo, adapter, name, root, claim = graph
    initial = adapter.begin_structure_scan(claim)
    adapter.write_project_structure(
        _scan(name, root, claim, "initial", "src/original.py", initial), "s", "u",
    )
    before = _state(repo, name)
    later = adapter.begin_structure_scan(claim)

    def fail_after_file_write(*args, **kwargs):
        raise RuntimeError("injected after file mutation")

    monkeypatch.setattr(StructureGraphWriter, "_write_symbols", fail_after_file_write)
    with pytest.raises(RuntimeError, match="injected"):
        adapter.write_project_structure(
            _scan(name, root, claim, "later", "src/changed.py", later), "s", "u",
        )
    assert _state(repo, name) == before


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_unchanged_fingerprint_refresh_rejects_stale_scan(graph):
    repo, adapter, name, root, claim = graph
    initial = adapter.begin_structure_scan(claim)
    adapter.write_project_structure(
        _scan(name, root, claim, "same", "src/a.py", initial), "s", "u",
    )
    old_token = adapter.begin_structure_scan(claim)
    new_token = adapter.begin_structure_scan(claim)
    assert adapter.refresh_indexed_binding(
        name, "same", "new-commit", "origin", False,
        claim=claim, scan_generation=new_token,
    ) is True
    with pytest.raises(StaleStructureScan):
        adapter.refresh_indexed_binding(
            name, "same", "old-commit", "origin", False,
            claim=claim, scan_generation=old_token,
        )
    rows = repo.execute(
        "MATCH (p:Entity {structure_project: $name, structure_role: 'project'}) "
        "RETURN p.indexed_commit AS commit", {"name": name},
    )
    assert rows == [{"commit": "new-commit"}]


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_partial_scan_keeps_unseen_legacy_symbols_without_file_mtimes(graph):
    repo, adapter, name, root, claim = graph
    initial = adapter.begin_structure_scan(claim)
    adapter.write_project_structure(
        _scan(name, root, claim, "initial", "src/old.py", initial), "s", "u",
    )
    repo.execute(
        """MATCH (f:Entity {structure_project: $name, structure_path: 'src/old.py'})
        REMOVE f.file_mtime
        CREATE (sym:Entity {structure_project: $name, structure_project_id: $id,
          structure_role: 'symbol', structure_path: 'src/old.py::old', name: 'old'})
        CREATE (f)-[:DEFINES]->(sym)""",
        {"name": name, "id": claim.project_id},
    )
    token = adapter.begin_structure_scan(claim)
    partial = _scan(name, root, claim, "partial", "src/new.py", token)
    partial.files_discovered = 2
    partial.files_eligible = 2
    partial.files_indexed = 1
    assert partial.partial_index is True
    adapter.write_project_structure(partial, "s", "u")

    rows = repo.execute(
        """MATCH (f:Entity {structure_project: $name, structure_path: 'src/old.py'})
        -[:DEFINES]->(sym:Entity {structure_role: 'symbol'})
        RETURN sym.structure_path AS path""",
        {"name": name},
    )
    assert rows == [{"path": "src/old.py::old"}]


def test_binding_refresh_cannot_update_a_same_name_other_identity(graph):
    repo, adapter, name, root, claim = graph
    repo.execute(
        """CREATE (:Entity {structure_project: $name, structure_role: 'project',
          structure_path: '.', structure_project_id: 'other-id',
          scan_fingerprint: 'same', indexed_commit: 'old-commit'})""",
        {"name": name},
    )
    assert adapter.get_scan_fingerprint(name, project_id=claim.project_id) is None
    token = adapter.begin_structure_scan(claim)
    assert adapter.refresh_indexed_binding(
        name, "same", "wrong-commit", "origin", False,
        claim=claim, scan_generation=token,
    ) is False
    assert repo.execute(
        """MATCH (p:Entity {structure_project: $name, structure_role: 'project'})
        RETURN p.indexed_commit AS commit""", {"name": name},
    ) == [{"commit": "old-commit"}]


def test_traversal_failure_after_prior_index_leaves_graph_unchanged(
    graph, tmp_path: Path, monkeypatch,
):
    from menhir.core import backend_runtime_data_ops as runtime_module
    from menhir.core import backend_runtime_data_ops_ingest as ingest_ops_module
    from menhir.core import backend_runtime_data_ops_structure as structure_ops_module
    from menhir.core import ingest_guard
    from menhir.domain import project_identity as identity_module
    from menhir.infrastructure import project_scanner as scanner_module
    from menhir.infrastructure import repo_topology
    from menhir.services import project_identity_service

    repo, adapter, name, root, claim = graph
    initial = adapter.begin_structure_scan(claim)
    adapter.write_project_structure(
        _scan(name, root, claim, "initial", "src/old.py", initial), "s", "u",
    )
    before_entities = repo.execute(
        """MATCH (n:Entity {structure_project: $name})
        RETURN n.structure_path AS path, properties(n) AS props ORDER BY path""",
        {"name": name},
    )
    before_edges = repo.execute(
        """MATCH (a:Entity {structure_project: $name})-[r]->(b:Entity)
        RETURN a.structure_path AS source, type(r) AS relation,
               b.structure_path AS target ORDER BY source, relation, target""",
        {"name": name},
    )
    source_root = tmp_path / name
    source_root.mkdir()
    (source_root / "src").mkdir()
    (source_root / "src" / "new.py").write_text("pass\n", encoding="utf-8")
    ops = runtime_module.RuntimeProviderDataOpsMixin()
    async def _off_loop(fn, *args, **kwargs):
        return fn(*args, **kwargs)
    ops._off_loop = _off_loop
    ops.built = SimpleNamespace(graph_adapter=adapter)

    def denied_walk(_root, *, onerror):
        onerror(PermissionError("injected unreadable directory"))
        return []

    with monkeypatch.context() as patch:
        patch.setattr(scanner_module.os, "walk", denied_walk)
        patch.setattr(runtime_module, "get_request_tier", lambda: "agent")
        patch.setattr(ingest_ops_module, "get_request_tier", lambda: "agent")
        patch.setattr(structure_ops_module, "get_request_tier", lambda: "agent")
        patch.setattr(ingest_guard, "ensure_ingest_path_allowed", lambda path, **kw: Path(path))
        patch.setattr(repo_topology, "classify_root", lambda path: None)
        patch.setattr(identity_module, "ensure_scan_root_owns_identity", lambda **kw: None)
        patch.setattr(
            project_identity_service, "settle_project_identity",
            lambda *args, **kwargs: (claim, None),
        )
        with pytest.raises(ValueError, match="Project scan refused:.*could not traverse"):
            asyncio.run(ops.scan_and_write_project(
                str(source_root), name=name, force=True, session_id="s", user_id="u",
            ))
    assert repo.execute(
        """MATCH (n:Entity {structure_project: $name})
        RETURN n.structure_path AS path, properties(n) AS props ORDER BY path""",
        {"name": name},
    ) == before_entities
    assert repo.execute(
        """MATCH (a:Entity {structure_project: $name})-[r]->(b:Entity)
        RETURN a.structure_path AS source, type(r) AS relation,
               b.structure_path AS target ORDER BY source, relation, target""",
        {"name": name},
    ) == before_edges


def test_same_project_token_issuance_waits_for_publication_transaction(graph, monkeypatch):
    repo, adapter, name, root, claim = graph
    token = adapter.begin_structure_scan(claim)
    entered = threading.Event()
    release = threading.Event()
    issued = threading.Event()
    errors: list[BaseException] = []
    tokens: list[int] = []
    original = StructureGraphWriter.write_project

    def paused_write(self, scan, session_id, user_id):
        entered.set()
        if not release.wait(10):
            raise TimeoutError("test did not release publication")
        return original(self, scan, session_id, user_id)

    monkeypatch.setattr(StructureGraphWriter, "write_project", paused_write)

    def publish():
        try:
            adapter.write_project_structure(
                _scan(name, root, claim, "first", "src/a.py", token), "s", "u",
            )
        except BaseException as error:
            errors.append(error)

    def begin_next():
        try:
            tokens.append(adapter.begin_structure_scan(claim))
        except BaseException as error:
            errors.append(error)
        finally:
            issued.set()

    writer = threading.Thread(target=publish)
    issuer = threading.Thread(target=begin_next)
    writer.start()
    try:
        assert entered.wait(10)
        issuer.start()
        assert not issued.wait(0.25), "a new token passed a project transaction still writing"
    finally:
        release.set()
        writer.join(15)
        if issuer.ident is not None:
            issuer.join(15)
    assert not writer.is_alive() and not issuer.is_alive()
    assert not errors
    assert tokens == [token + 1]
    assert _state(repo, name)[0]["fingerprint"] == "first"


def test_document_publication_create_update_and_identity_fence(graph):
    from menhir.infrastructure.structure_write_fence import StaleIdentityClaim

    repo, adapter, name, root, claim = graph

    def publish(content, generation=claim.generation):
        adapter.write_document(
            root + "/guide.md",
            content,
            project=name,
            structure_path="docs/guide.md",
            project_id=claim.project_id,
            identity_generation=generation,
            identity_root=root,
            session_id="session",
            user_id="user",
            document_type="reference_article",
        )

    publish("first")
    before = repo.execute(
        "MATCH (n:Entity {structure_project:$name}) RETURN n.uuid AS uuid, n.created_at AS created_at",
        {"name": name},
    )[0]
    publish("updated")
    assert repo.execute(
        "MATCH (n:Entity {structure_project:$name}) RETURN n.uuid AS uuid, n.created_at AS created_at, "
        "n.content AS content, n.document_type AS document_type, n.structure_project_id AS project_id",
        {"name": name},
    ) == [
        {
            **before,
            "content": "updated",
            "document_type": "reference_article",
            "project_id": claim.project_id,
        }
    ]
    with pytest.raises(StaleIdentityClaim):
        publish("unauthorized", generation=claim.generation + 1)
    assert repo.execute(
        "MATCH (n:Entity {structure_project:$name}) RETURN n.content AS content",
        {"name": name},
    ) == [{"content": "updated"}]


@pytest.mark.parametrize("existing", [False, True])
def test_document_publication_exception_rolls_back_merge(graph, monkeypatch, existing):
    repo, adapter, name, root, claim = graph

    def publish(content):
        adapter.write_document(
            root + "/guide.md",
            content,
            project=name,
            structure_path="docs/guide.md",
            project_id=claim.project_id,
            identity_generation=claim.generation,
            identity_root=root,
            session_id="session",
            user_id="user",
        )

    if existing:
        publish("original")
    before = repo.execute(
        "MATCH (n:Entity {structure_project:$name}) RETURN properties(n) AS props",
        {"name": name},
    )
    original = StructureGraphWriter._merge_entity

    def fail_after_merge(self, **kwargs):
        original(self, **kwargs)
        raise RuntimeError("injected after document merge")

    monkeypatch.setattr(StructureGraphWriter, "_merge_entity", fail_after_merge)
    with pytest.raises(RuntimeError, match="injected after document merge"):
        publish("must-rollback")
    assert (
        repo.execute(
            "MATCH (n:Entity {structure_project:$name}) RETURN properties(n) AS props",
            {"name": name},
        )
        == before
    )


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_full_project_publication_and_incremental_pruning(graph):
    from dataclasses import replace

    from menhir.infrastructure.project_scanner import (
        CallEdge,
        CrossProjectRef,
        DirEntry,
        EndpointEntry,
        ImportEdge,
        NestedRepo,
        SymbolEntry,
        TestEdge,
    )
    from menhir.infrastructure.structure_queries import _symbol_path

    repo, adapter, name, root, claim = graph
    alpha = SymbolEntry("src/a.py", "alpha", "function", 1, "alpha()", "alpha", "")
    beta = SymbolEntry("src/b.py", "beta", "function", 1, "beta()", "beta", "")
    external, child = name + "-external", name + "-child"
    scan = ProjectScanResult(
        name=name,
        root_path=root,
        stack="python",
        description="full fixture",
        project_id=claim.project_id,
        identity_generation=claim.generation,
        scan_generation=adapter.begin_structure_scan(claim),
        scan_fingerprint="base",
        directories=[DirEntry("src"), DirEntry("tests")],
        files=[
            FileEntry("src/a.py", file_mtime=1),
            FileEntry("src/b.py", file_mtime=1),
            FileEntry("tests/test_a.py", role="test", file_mtime=1),
            FileEntry("README.md", role="document", file_mtime=1),
            FileEntry("pyproject.toml", role="config", file_mtime=1),
            FileEntry("main.py", role="entrypoint", file_mtime=1),
        ],
        dependencies=["pytest"],
        imports=[ImportEdge("src/a.py", "src/b.py")],
        test_edges=[TestEdge("tests/test_a.py", "src/a.py")],
        endpoints=[EndpointEntry("GET /fixture", "src/a.py", "http")],
        cross_project_refs=[CrossProjectRef(external, "import", "fixture")],
        nested_repos=[NestedRepo("vendor/child", child)],
        symbols=[alpha, beta],
        call_edges=[CallEdge(_symbol_path(alpha), _symbol_path(beta))],
        files_discovered=6,
        files_eligible=6,
        files_indexed=6,
        indexed_commit="base-commit",
        indexed_repository="fixture/repository",
    )
    adapter.write_document(
        root + "/keep.md",
        "retained",
        project=name,
        structure_path="doc:keep",
        project_id=claim.project_id,
        identity_generation=claim.generation,
        identity_root=root,
        session_id="s",
        user_id="u",
    )
    try:
        assert adapter.write_project_structure(scan, "s", "u") == {
            "entities": 13,
            "edges": 17,
        }
        assert repo.execute(
            "MATCH (n:Entity {structure_project:$name, structure_path:'.'}) "
            "RETURN n.indexed_commit AS commit, n.scan_fingerprint AS fingerprint",
            {"name": name},
        ) == [{"commit": "base-commit", "fingerprint": "base"}]
        update = replace(
            scan,
            scan_generation=adapter.begin_structure_scan(claim),
            scan_fingerprint="updated",
            indexed_commit="new-commit",
            indexed_dirty=True,
            directories=[DirEntry("src")],
            files=[FileEntry("src/a.py", file_mtime=2)],
            symbols=[replace(alpha, name="new_alpha")],
            dependencies=[],
            imports=[],
            test_edges=[],
            endpoints=[],
            cross_project_refs=[],
            nested_repos=[],
            call_edges=[],
            files_discovered=1,
            files_eligible=1,
            files_indexed=1,
        )
        assert adapter.write_project_structure(update, "s", "u") == {
            "entities": 4,
            "edges": 3,
        }
        paths = repo.execute(
            "MATCH (n:Entity {structure_project:$name}) RETURN n.structure_path AS path ORDER BY path",
            {"name": name},
        )
        assert {r["path"] for r in paths} == {
            ".",
            "src",
            "src/a.py",
            "src/a.py::new_alpha",
            "doc:keep",
        }
    finally:
        repo.execute(
            "MATCH (n:Entity) WHERE n.structure_project IN $names DETACH DELETE n",
            {"names": [external, child]},
        )


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
@pytest.mark.parametrize(
    "mtime", [1766000000.1234567, 1766000000.123456, 1766000000.0, 315532800.7654321, 1.1, 0.1]
)
def test_rescan_reads_back_the_exact_file_time(graph, mtime):
    """FalkorDB replies with floats cut to 15 digits; a rescan must still see an unchanged file."""
    repo, adapter, name, root, claim = graph

    def publish(fingerprint: str, file_mtime: float) -> int:
        scan = _scan(name, root, claim, fingerprint, "a.py", adapter.begin_structure_scan(claim))
        scan.files[0].file_mtime = file_mtime
        adapter.write_project_structure(scan, "s", "u")
        return repo.execute(
            "MATCH (n:Entity {structure_project: $name, structure_path: 'a.py'}) "
            "RETURN coalesce(n.hot_count, 0) AS heat",
            {"name": name},
        )[0]["heat"]

    first = publish("one", mtime)
    assert publish("two", mtime) == first, "an unchanged file counted as edited"
    assert publish("three", math.nextafter(mtime, math.inf)) == first + 1, "an edit was missed"


@pytest.mark.parametrize("graph", ["falkor"], indirect=True)
@pytest.mark.parametrize("change", ["mtime", "identity"])
def test_native_project_revalidates_planning_inputs(graph, monkeypatch, change):
    from menhir.infrastructure.structure_write_fence import StaleStructureScan

    repo, adapter, name, root, claim = graph
    adapter.write_project_structure(
        _scan(
            name, root, claim, "initial", "a.py", adapter.begin_structure_scan(claim)
        ),
        "s",
        "u",
    )
    token = adapter.begin_structure_scan(claim)
    original = repo.execute

    def changed(query, params=None, **kwargs):
        # The composed publication command: a change now lands after planning, before dispatch.
        if query.startswith("WITH 1 AS mx_seed") and "last_publication_probe" in query:
            if change == "mtime":
                original(
                    "MATCH (n:Entity {structure_project:$name, structure_path:'a.py'}) SET n.file_mtime=99",
                    {"name": name},
                )
            else:
                original(
                    "MATCH (p:ProjectIdentity {project_id:$id}) SET p.claim_generation=2",
                    {"id": claim.project_id},
                )
        return original(query, params, **kwargs)

    monkeypatch.setattr(repo, "execute", changed)
    with pytest.raises(StaleStructureScan):
        adapter.write_project_structure(
            _scan(name, root, claim, "unauthorized", "b.py", token), "s", "u"
        )
    assert {r["path"] for r in _state(repo, name)} == {".", "a.py"}
    assert {r["fingerprint"] for r in _state(repo, name) if r["fingerprint"]} == {
        "initial"
    }


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
@pytest.mark.parametrize("count", [0, 2])
def test_project_completion_cardinality_failure_rolls_back(graph, monkeypatch, count):
    repo, adapter, name, root, claim = graph
    adapter.write_project_structure(
        _scan(
            name, root, claim, "initial", "a.py", adapter.begin_structure_scan(claim)
        ),
        "s",
        "u",
    )
    before = _state(repo, name)
    token = adapter.begin_structure_scan(claim)
    original = StructureGraphWriter._merge_entity

    def wrong_completion(self, **kwargs):
        original(self, **kwargs)
        if kwargs["structure_role"] == "project":
            if count == 0:
                self.neo4j.execute(
                    "MATCH (n:Entity {structure_project:$name, structure_role:'project'}) SET n.structure_project_id='wrong'",
                    {"name": name},
                )
            else:
                self.neo4j.execute(
                    "CREATE (:Entity {structure_project:$name, structure_role:'project', structure_project_id:$id, structure_path:'duplicate'})",
                    {"name": name, "id": claim.project_id},
                )

    monkeypatch.setattr(StructureGraphWriter, "_merge_entity", wrong_completion)
    from menhir.infrastructure.falkor import FalkorLiteRepository

    if isinstance(repo, FalkorLiteRepository):
        from redis.exceptions import ResponseError

        error, message = ResponseError, "(?i)step|increment"
    else:
        error, message = RuntimeError, "exactly one project node"
    with pytest.raises(error, match=message):
        adapter.write_project_structure(
            _scan(name, root, claim, "must-rollback", "b.py", token), "s", "u"
        )
    assert _state(repo, name) == before


def _large_project(
    name: str, root: str, claim: IdentityClaim, generation: int, *, files: int, symbols: int
) -> ProjectScanResult:
    """Half source, half tests, with menhir's own 13 symbols and 13 calls in each file that has any."""
    half = files // 2
    sources = [f"src/pkg{i // 50}/m{i}.py" for i in range(half)]
    tests = [f"tests/pkg{i // 50}/test_m{i}.py" for i in range(half)]
    with_symbols = (sources + tests)[:symbols // 13]
    entries = [FileEntry(rel_path=p, file_mtime=1.0) for p in sources]
    entries += [FileEntry(rel_path=p, role="test", file_mtime=1.0) for p in tests]
    return ProjectScanResult(
        name=name, root_path=root, stack="python", description="fixture", files=entries,
        symbols=[
            SymbolEntry(path, f"f{n}", "function", n + 1,
                        f"def f{n}(value: int, flag: bool = False) -> int",
                        "Return the value for the caller.", "")
            for path in with_symbols for n in range(13)
        ],
        imports=[ImportEdge(t, s) for t, s in zip(tests, sources, strict=True)]
        + [ImportEdge(sources[i], sources[(i + k) % half]) for i in range(half) for k in (1, 7, 49)],
        call_edges=[
            CallEdge(f"{path}::f{n}", f"{path}::f{(n + 1) % 13}")
            for path in with_symbols for n in range(13)
        ],
        truncated_symbol_files=(sources + tests)[symbols // 13:],
        files_discovered=files, files_eligible=files, files_indexed=files,
        scan_fingerprint=f"cap-{generation}", project_id=claim.project_id,
        identity_generation=claim.generation, scan_generation=generation,
    )


@pytest.mark.timeout(600)
@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_a_project_at_the_remote_cap_publishes_and_finds_its_tests(graph):
    """Saved in one transaction this needed over 400 MB, more than the CI Neo4j's 384 MB heap."""
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from tests._falkor_indexes import build_installed_indexes

    symbols = REMOTE_MAX_SYMBOLS
    # pytest.ini dumps every stack at 45 s to explain a hang. This test may run longer, and a dump while
    # its main thread is busy can crash the interpreter, so it has its own time limit only.
    faulthandler.cancel_dump_traceback_later()
    repo, adapter, name, root, claim = graph
    if isinstance(repo, FalkorLiteRepository):
        build_installed_indexes(repo)
    else:
        adapter.bootstrap_phase_one()
    for schema in (None, 15):  # a first publish, then the rewrite an upgraded server does
        if schema is not None:
            repo.execute(
                "MATCH (p:Entity {structure_project: $n, structure_role: 'project'}) "
                "SET p.scanner_schema = $s", {"n": name, "s": schema},
            )
        token = adapter.begin_structure_scan(claim)
        adapter.write_project_structure(
            _large_project(name, root, claim, token, files=REMOTE_MAX_KEY_FILES, symbols=symbols), "s", "u"
        )
    counts = repo.execute(
        "MATCH (n:Entity {structure_project: $n}) RETURN n.structure_role AS role, count(n) AS c",
        {"n": name},
    )
    found = StructureGraphWriter(repo).query_affected_tests(name, ["src/pkg0/m3.py"])

    by_role = {row["role"]: row["c"] for row in counts}
    assert by_role["file"] == by_role["test"] == REMOTE_MAX_KEY_FILES // 2
    assert by_role["symbol"] == symbols // 13 * 13
    assert found["test_files"] == ["tests/pkg0/test_m3.py"]
    assert found["coverage"]["partial_index"] is False
    assert found["coverage"]["files_symbols_truncated"] == REMOTE_MAX_KEY_FILES - symbols // 13


@pytest.mark.parametrize("rel_type", ["IMPORTS", "TESTS"])
def test_the_stale_edge_prune_starts_from_the_source_files(graph, rel_type):
    """Started from the targets, it visits every scanned file once per source: minutes at the cap."""
    repo, adapter, name, _root, claim = graph
    adapter.bootstrap_phase_one()
    repo.execute("CALL db.awaitIndexes()")
    sent: list[tuple[str, dict]] = []

    class Recorder:
        def execute(self, query, params=None, **_options):
            sent.append((query, params))
            return []

    writer = StructureGraphWriter(repo)
    writer.neo4j = Recorder()
    paths = [f"src/m{n}.py" for n in range(200)]
    writer._delete_stale_derived_edges(name, rel_type, paths, [], claim.project_id)

    def operators(plan: dict) -> list[str]:
        own = f"{plan['operatorType']} {plan.get('args', {}).get('Details', '')}"
        return [own] + [line for child in plan.get("children", []) for line in operators(child)]

    assert len(sent) == 2
    for query, params in sent:
        with repo._get_driver().session(database="neo4j") as session:
            plan = operators(session.run("EXPLAIN " + query, **params).consume().plan)
        reads = [line for line in plan if "Seek" in line or "Scan" in line]
        assert reads and all("IndexSeek" in line and " a:Entity(" in line for line in reads), plan


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_the_symbol_cap_moves_with_edits_elsewhere(graph):
    """#1487: an unchanged file gains or loses its symbols when the project-wide cap shifts."""
    repo, adapter, name, root, claim = graph

    def publish(with_symbols: list[str]) -> tuple[set[str], set[str], int]:
        paths = ["src/a.py", "tests/test_a.py"]
        token = adapter.begin_structure_scan(claim)
        adapter.write_project_structure(ProjectScanResult(
            name=name, root_path=root, stack="python", description="fixture",
            files=[FileEntry(rel_path=paths[0], file_mtime=1.0),
                   FileEntry(rel_path=paths[1], role="test", file_mtime=1.0)],
            symbols=[SymbolEntry(p, "f", "function", 1, "def f()", "", "") for p in with_symbols],
            truncated_symbol_files=[p for p in paths if p not in with_symbols],
            files_discovered=2, files_eligible=2, files_indexed=2,
            scan_fingerprint=f"shift-{token}", project_id=claim.project_id,
            identity_generation=claim.generation, scan_generation=token,
        ), "s", "u")
        stored = repo.execute(
            "MATCH (n:Entity {structure_project: $n}) "
            "RETURN n.structure_path AS path, n.structure_role AS role, n.symbols_truncated AS cut",
            {"n": name},
        )
        coverage = StructureGraphWriter(repo).query_blast_radius(name, [paths[0]])["coverage"]
        return (
            {r["path"] for r in stored if r["role"] == "symbol"},
            {r["path"] for r in stored if r["cut"]},
            coverage["files_symbols_truncated"],
        )

    only_source = ({"src/a.py::f"}, {"tests/test_a.py"}, 1)
    assert publish(["src/a.py"]) == only_source
    assert publish(["src/a.py", "tests/test_a.py"]) == ({"src/a.py::f", "tests/test_a.py::f"}, set(), 0)
    assert publish(["src/a.py"]) == only_source


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_the_count_of_unfollowed_imports_is_stored_and_replaced(graph):
    """#1487: impact answers read it from the coverage, and the tool from the project list."""
    repo, adapter, name, root, claim = graph
    for count in (3, 0):
        token = adapter.begin_structure_scan(claim)
        adapter.write_project_structure(ProjectScanResult(
            name=name, root_path=root, stack="node", description="fixture",
            files=[FileEntry(rel_path="src/a.ts", file_mtime=1.0)], files_unfollowed_imports=count,
            files_discovered=1, files_eligible=1, files_indexed=1, scan_fingerprint=f"unfollowed-{token}",
            project_id=claim.project_id, identity_generation=claim.generation, scan_generation=token,
        ), "s", "u")
        writer = StructureGraphWriter(repo)
        assert writer.query_blast_radius(name, ["src/a.ts"])["coverage"]["files_unfollowed_imports"] == count
        assert [p["files_unfollowed_imports"] for p in adapter.list_structure_projects() if p["name"] == name] == [count]


def _publish_calls(graph, files: dict[str, list[str]], calls: list[tuple[str, str]], **overrides) -> None:
    """Publish *files* (path -> function names) with *calls* between `path::name` symbols."""
    _repo, adapter, name, root, claim = graph
    token = adapter.begin_structure_scan(claim)
    scan = ProjectScanResult(
        name=name, root_path=root, stack="python", description="fixture",
        files=[FileEntry(rel_path=path, file_mtime=1.0) for path in files],
        symbols=[
            SymbolEntry(path, function, "function", 1, overrides.get("signature", f"def {function}()"), "", "")
            for path, functions in files.items() for function in functions
        ],
        call_edges=[CallEdge(caller, callee) for caller, callee in calls],
        cross_project_refs=overrides.get("refs", []),
        import_sources_unread=overrides.get("unread", []),
        name_uses=overrides.get("names"),
        files_discovered=overrides.get("eligible", len(files)),
        files_eligible=overrides.get("eligible", len(files)), files_indexed=len(files),
        scan_fingerprint=f"calls-{token}", project_id=claim.project_id,
        identity_generation=claim.generation, scan_generation=token,
    )
    adapter.write_project_structure(scan, "s", "u")


def _stored_calls(graph) -> set[tuple[str, str]]:
    repo, _adapter, name, _root, _claim = graph
    rows = repo.execute(
        "MATCH (a:Entity {structure_project: $n, structure_role: 'symbol'})-[:CALLS]->(b:Entity) "
        "RETURN a.structure_path AS a, b.structure_path AS b", {"n": name},
    )
    return {(row["a"], row["b"]) for row in rows}


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_a_call_the_scan_no_longer_finds_is_removed_from_an_unchanged_file(graph):
    """#908: `f` calls through a re-export, so its target moves without an edit to its own file."""
    files = {"a.py": ["f", "e"], "b.py": ["g", "h"]}
    f, e, g, h = "a.py::f", "a.py::e", "b.py::g", "b.py::h"
    _publish_calls(graph, files, [(f, g), (e, g)])
    _publish_calls(graph, files, [(f, h), (e, g)])
    assert _stored_calls(graph) == {(f, h), (e, g)}

    # A call can be found through any file, so a scan that did not read them all removes nothing.
    _publish_calls(graph, files, [], unread=["b.py"])
    _publish_calls(graph, {"a.py": ["f", "e"]}, [], eligible=2)
    assert _stored_calls(graph) == {(f, h), (e, g)}
    # Nor does it rewrite the functions of a file it could not read, even after a rules change.
    repo, _adapter, name, _root, _claim = graph
    repo.execute(
        "MATCH (p:Entity {structure_project: $n, structure_role: 'project'}) SET p.scanner_schema = 15",
        {"n": name},
    )
    _publish_calls(graph, files, [], unread=["a.py", "b.py"])
    assert _stored_calls(graph) == {(f, h), (e, g)}
    _publish_calls(graph, files, [(f, h), (e, g)])
    heat = repo.execute(
        "MATCH (n:Entity {structure_project: $n, structure_role: 'file'}) "
        "RETURN max(coalesce(n.hot_count, 0)) AS heat", {"n": name},
    )
    assert heat == [{"heat": 0}], "nobody edited a file"

    _publish_calls(graph, files, [])
    assert _stored_calls(graph) == set()


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_a_project_reference_is_kept_per_mechanism_and_removed_when_gone(graph):
    """#908: two mechanisms to one project shared an edge, and no edge was ever removed."""
    repo, _adapter, name, _root, _claim = graph
    other = f"{name}-other"
    by_port = CrossProjectRef(other, "http", "port 8000 in .env")
    by_import = CrossProjectRef(other, "import", "import other in a.py")

    def stored() -> set[tuple[str, str]]:
        return {(r["target"], r["mechanism"]) for r in StructureGraphWriter(repo).query_cross_refs(name)}

    try:
        _publish_calls(graph, {"a.py": ["f"]}, [], refs=[by_port, by_import])
        assert stored() == {(other, "http"), (other, "import")}
        _publish_calls(graph, {"a.py": ["f"]}, [], refs=[by_import], eligible=2)
        _publish_calls(graph, {"a.py": ["f"]}, [], refs=[by_import], unread=["a.py"])
        assert stored() == {(other, "http"), (other, "import")}, "neither scan read every file"
        _publish_calls(graph, {"a.py": ["f"]}, [], refs=[by_import])
        assert stored() == {(other, "import")}
        _publish_calls(graph, {"a.py": ["f"]}, [])
        assert stored() == set()
        assert repo.execute("MATCH (n:Entity {structure_project: $n}) RETURN count(n) AS c", {"n": other}) == [{"c": 1}]
    finally:
        repo.execute("MATCH (n:Entity {structure_project: $n}) DETACH DELETE n", {"n": other})


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_a_file_outside_a_capped_scan_is_rewritten_when_it_returns_after_a_rules_change(graph):
    """#908: the capped scan records the new rules although `b.py` still has symbols from the old."""
    repo, _adapter, name, _root, _claim = graph
    files = {"a.py": ["f"], "b.py": ["g"]}
    _publish_calls(graph, files, [], signature="old")
    repo.execute(
        "MATCH (p:Entity {structure_project: $n, structure_role: 'project'}) SET p.scanner_schema = 15",
        {"n": name},
    )
    _publish_calls(graph, {"a.py": ["f"]}, [], signature="new", eligible=2)
    _publish_calls(graph, files, [], signature="new")

    rows = repo.execute(
        "MATCH (s:Entity {structure_project: $n, structure_role: 'symbol'}) "
        "RETURN s.structure_path AS path, s.symbol_signature AS signature", {"n": name},
    )
    assert {row["path"]: row["signature"] for row in rows} == {"a.py::f": "new", "b.py::g": "new"}
    heat = repo.execute(
        "MATCH (f:Entity {structure_project: $n, structure_path: 'b.py'}) "
        "RETURN coalesce(f.hot_count, 0) AS heat, f.symbols_truncated AS cut", {"n": name},
    )
    assert heat == [{"heat": 0, "cut": False}], "nobody edited b.py, and it is whole again"


def test_the_stale_call_prune_starts_from_the_callers(graph):
    """Started from the callees, it would visit every function of a file once per caller."""
    repo, adapter, name, _root, claim = graph
    adapter.bootstrap_phase_one()
    repo.execute("CALL db.awaitIndexes()")
    sent: list[tuple[str, dict]] = []

    class Recorder:
        def execute(self, query, params=None, **_options):
            sent.append((query, params))
            return []

    writer = StructureGraphWriter(repo)
    writer.neo4j = Recorder()
    callers = [{"path": f"a.py::f{n}", "keep": ["b.py::g"]} for n in range(200)]
    writer._delete_stale_call_edges(name, callers, claim.project_id)

    def operators(plan: dict) -> list[str]:
        own = f"{plan['operatorType']} {plan.get('args', {}).get('Details', '')}"
        return [own] + [line for child in plan.get("children", []) for line in operators(child)]

    assert len(sent) == 2
    for query, params in sent:
        with repo._get_driver().session(database="neo4j") as session:
            plan = operators(session.run("EXPLAIN " + query, **params).consume().plan)
        reads = [line for line in plan if "Seek" in line or "Scan" in line]
        assert reads and all("IndexSeek" in line and " a:Entity(" in line for line in reads), plan


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_blast_radius_reports_functions_whose_callers_are_not_certain(graph):
    repo, _adapter, name, _root, _claim = graph
    files = {"a.py": ["f", "g", "h", "i"], "b.py": ["user"], "c.ts": ["j"]}
    calls = [("b.py::user", "a.py::g"), ("a.py::g", "a.py::i")]

    def uncertain() -> dict[str, tuple[bool, int]] | None:
        rows = StructureGraphWriter(repo).query_blast_radius(name, ["a.py", "c.ts"])["uncertain_callers"]
        return None if rows is None else {row["function"]: (row["has_caller"], row["uses"]) for row in rows}

    _publish_calls(graph, files, calls)
    assert uncertain() is None, "a scan without the counts"
    names = [NameUse("f", 4, 1), NameUse("g", 5, 2)]
    _publish_calls(graph, files, calls, names=names)
    assert uncertain() == {"f": (False, 4), "g": (True, 2), "h": (False, 0)}
    # A file that was not read, or left out by the cap, may hold the only use of `h`.
    _publish_calls(graph, files, calls, names=names, unread=["b.py"])
    assert uncertain() == {"f": (False, 4), "g": (True, 2)}
    _publish_calls(graph, files, calls, names=names, eligible=4)
    assert uncertain() == {"f": (False, 4), "g": (True, 2)}
    _publish_calls(graph, files, calls, names=[])
    assert uncertain() == {"f": (False, 0), "h": (False, 0)}
