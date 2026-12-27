"""Online Neo4j concurrency tests for structure name locks."""

from __future__ import annotations

import os
import threading
import uuid
from urllib.parse import urlparse

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
from menhir.infrastructure.project_scanner import (
    CrossProjectRef,
    FileEntry,
    ProjectScanResult,
)
from menhir.infrastructure.schema import HOSTED_REPOSITORY_CONSTRAINTS
from menhir.infrastructure.structure_queries import StructureGraphWriter
from menhir.infrastructure.structure_write_fence import IdentityClaim

pytestmark = [pytest.mark.online]


@pytest.fixture
def graph():
    uri = os.getenv("MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688")
    # Disposable instances only: loopback locally and on GitHub, the `neo4j` service container on
    # the Forgejo runner (job containers reach services by name, not localhost; one service per
    # xdist worker, so neo4j, neo4j2 and neo4j3).
    assert urlparse(uri).hostname in {"127.0.0.1", "localhost", "neo4j", "neo4j2", "neo4j3"}, uri
    repo = Neo4jRepository(
        uri=uri, database="neo4j", user="neo4j",
        password=os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword"),
    )
    adapter = MemoryGraphAdapter(repo)
    # A second publisher blocks on an uncommitted name lock only if the name is unique.
    for statement in HOSTED_REPOSITORY_CONSTRAINTS:
        repo.execute(statement, {})
    created: list[tuple[str, str]] = []

    def identity(label: str) -> tuple[str, str, IdentityClaim]:
        name = f"namelock-{label}-{uuid.uuid4().hex[:12]}"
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
        created.append((name, project_id))
        return name, root, claim

    try:
        yield repo, adapter, identity
    finally:
        for name, project_id in created:
            repo.execute("MATCH (n:Entity {structure_project: $name}) DETACH DELETE n",
                         {"name": name})
            repo.execute("MATCH (l:StructureNameLock {name: $name}) DETACH DELETE l",
                         {"name": name})
            repo.execute("MATCH (p:ProjectIdentity {project_id: $id}) DETACH DELETE p",
                         {"id": project_id})
        repo.close()


def _scan(
    name: str, root: str, claim: IdentityClaim, fingerprint: str, generation: int,
    refs: list[CrossProjectRef] | None = None,
) -> ProjectScanResult:
    return ProjectScanResult(
        name=name, root_path=root, stack="python", description="fixture",
        files=[FileEntry(rel_path="src/a.py", file_mtime=1.0)],
        files_discovered=1, files_eligible=1, files_indexed=1,
        scan_fingerprint=fingerprint, project_id=claim.project_id,
        identity_generation=claim.generation, scan_generation=generation,
        cross_project_refs=list(refs or []),
    )


def test_publish_waits_for_a_referred_projects_name_lock(graph, monkeypatch):
    """X cannot publish a reference to Y while Y's first publish holds Y's name lock."""
    repo, adapter, identity = graph
    y_name, y_root, y_claim = identity("y")
    x_name, x_root, x_claim = identity("x")
    original = StructureGraphWriter.write_project
    wrote_y = threading.Event()
    release_y = threading.Event()
    x_finished = threading.Event()
    errors: list[BaseException] = []

    def paused_write(self, scan, session_id, user_id):
        result = original(self, scan, session_id, user_id)
        if scan.name == y_name:
            wrote_y.set()
            if not release_y.wait(10):
                raise TimeoutError("test did not release Y publication")
        return result

    monkeypatch.setattr(StructureGraphWriter, "write_project", paused_write)
    y_token = adapter.begin_structure_scan(y_claim)
    x_token = adapter.begin_structure_scan(x_claim)

    def publish_y():
        try:
            adapter.write_project_structure(
                _scan(y_name, y_root, y_claim, "y-first", y_token), "s", "u",
            )
        except BaseException as error:
            errors.append(error)

    def publish_x():
        try:
            adapter.write_project_structure(
                _scan(
                    x_name, x_root, x_claim, "x-refs-y", x_token,
                    refs=[CrossProjectRef(y_name, "import", "import y in src/a.py")],
                ),
                "s", "u",
            )
        except BaseException as error:
            errors.append(error)
        finally:
            x_finished.set()

    y_thread = threading.Thread(target=publish_y, daemon=True)
    x_thread = threading.Thread(target=publish_x, daemon=True)
    y_thread.start()
    try:
        assert wrote_y.wait(10), "Y never reached its held publication"
        x_thread.start()
        assert not x_finished.wait(2), "X finished while Y held Y's name lock"
    finally:
        release_y.set()
        y_thread.join(15)
        if x_thread.ident is not None:
            x_thread.join(15)
    assert not y_thread.is_alive() and not x_thread.is_alive()
    assert not errors
    assert repo.execute(
        """
        MATCH (p:Entity {structure_project: $name, structure_role: 'project'})
        RETURN p.structure_project_id AS project_id, p.structure_path AS path
        """,
        {"name": y_name},
    ) == [{"project_id": y_claim.project_id, "path": "."}]
    assert repo.execute(
        """
        MATCH (x:Entity {structure_project: $x, structure_role: 'project',
                         structure_path: '.'})
              -[:CALLS]->
              (y:Entity {structure_project: $y, structure_role: 'project',
                         structure_path: '.'})
        RETURN y.structure_project_id AS project_id
        """,
        {"x": x_name, "y": y_name},
    ) == [{"project_id": y_claim.project_id}]


def test_mutual_refs_publishers_both_succeed_under_name_locks(graph, monkeypatch):
    """Mutually referring publishers serialize on the name locks and never deadlock."""
    repo, adapter, identity = graph
    x_name, x_root, x_claim = identity("x")
    y_name, y_root, y_claim = identity("y")

    # Both projects exist first, so without the name locks each transaction really locks the
    # other's project row before writing its CALLS edge.
    adapter.write_project_structure(
        _scan(x_name, x_root, x_claim, "x-initial", adapter.begin_structure_scan(x_claim)),
        "s", "u",
    )
    adapter.write_project_structure(
        _scan(y_name, y_root, y_claim, "y-initial", adapter.begin_structure_scan(y_claim)),
        "s", "u",
    )
    x_token = adapter.begin_structure_scan(x_claim)
    y_token = adapter.begin_structure_scan(y_claim)
    x_ref = CrossProjectRef(y_name, "import", "import y in src/a.py")
    y_ref = CrossProjectRef(x_name, "import", "import x in src/a.py")

    barrier = threading.Barrier(2)
    writes: list[str] = []
    errors: list[BaseException] = []
    original_write_project = StructureGraphWriter.write_project
    original_write_calls_edge = StructureGraphWriter._write_calls_edge

    def counted_write_project(self, scan, session_id, user_id):
        writes.append(scan.name)
        return original_write_project(self, scan, session_id, user_id)

    def barrier_write_calls_edge(self, source_project, ref, session_id, user_id, now):
        try:
            barrier.wait(timeout=1.0)
        except threading.BrokenBarrierError:
            pass
        return original_write_calls_edge(
            self, source_project, ref, session_id, user_id, now,
        )

    monkeypatch.setattr(StructureGraphWriter, "write_project", counted_write_project)
    monkeypatch.setattr(StructureGraphWriter, "_write_calls_edge", barrier_write_calls_edge)

    def publish(scan):
        try:
            adapter.write_project_structure(scan, "s", "u")
        except BaseException as error:
            errors.append(error)

    scans = [
        _scan(x_name, x_root, x_claim, "x-refs-y", x_token, refs=[x_ref]),
        _scan(y_name, y_root, y_claim, "y-refs-x", y_token, refs=[y_ref]),
    ]
    threads = [threading.Thread(target=publish, args=(scan,), daemon=True) for scan in scans]
    for thread in threads:
        thread.start()
    try:
        for thread in threads:
            thread.join(20)
    finally:
        barrier.abort()
        for thread in threads:
            thread.join(15)
    assert not any(thread.is_alive() for thread in threads)
    assert not errors
    assert sorted(writes) == sorted([x_name, y_name])
    edges = repo.execute(
        """
        MATCH (a:Entity {structure_role: 'project', structure_path: '.'})
              -[:CALLS]->
              (b:Entity {structure_role: 'project', structure_path: '.'})
        WHERE a.structure_project IN $names AND b.structure_project IN $names
        RETURN a.structure_project AS source, b.structure_project AS target
        """,
        {"names": [x_name, y_name]},
    )
    assert {(row["source"], row["target"]) for row in edges} == {
        (x_name, y_name),
        (y_name, x_name),
    }
