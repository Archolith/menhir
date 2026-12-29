"""#910 against real Neo4j and FalkorDB: a removed file keeps a row while something points at it.

A complete scan that no longer sees a file turns its row into role ``removed_file`` -- symbols
deleted, ``structure_dirty`` set, ``file_mtime`` cleared -- while the inbound ``ANCHORED_TO``
(memory) and ``REFERENCES_FILE`` (todo) links survive. When the file returns, the same row gets
its role and symbols back. A retired row nothing points at is collected by the same complete
scan; a capped (``partial_index``) scan retires and collects nothing. Readers leave the retired
row out, and the stale-anchor read accepts it.

Every scan is published through ``MemoryGraphAdapter`` -- FalkorDB refuses a raw writer publish --
on both engines, and every test drops what it created. Run with ``pytest --run-online``.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure import structure_publication
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jRepository, Neo4jTransaction
from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
from menhir.infrastructure.project_scanner import (
    ProjectScanResult,
    DirEntry,
    FileEntry,
    ProjectScanner,
)
from menhir.infrastructure.structure_queries import StructureGraphWriter
from menhir.infrastructure.structure_queries_folders import FolderSaveMixin
from menhir.infrastructure.structure_write_fence import IdentityClaim

pytestmark = [pytest.mark.online]

#: Earlier than any run of this suite, so a retired row's dirty_at is provably later.
EARLIER = datetime(2026, 3, 1, 12, 0, 0, 123456, tzinfo=UTC)

#: The write that locks a retired row, as the collector's first statement issues it. The retire
#: statement also sets structure_role to removed_file, and is told apart by clearing file_mtime.
_COLLECT_LOCK = "SET n:Entity, n.structure_role = 'removed_file'"


@pytest.fixture(params=["whole", "by folder"], autouse=True)
def way_of_saving(request, monkeypatch):
    """Every rule here holds for a small project saved in one transaction and a large one saved in steps."""
    if request.param == "by folder":
        monkeypatch.setattr(structure_publication, "STEP_COST_KB", 90)
        monkeypatch.setattr(FolderSaveMixin, "saved_by_folder", lambda *_: True)
    return request.param


@pytest.fixture(params=["neo4j", "falkor"])
def engine_repo(request, tmp_path):
    if request.param == "neo4j":
        repo = request.getfixturevalue("test_neo4j_repo")
        # A real install has this index, and a delete can fail only when it is there (#1852).
        repo.execute("CREATE INDEX entity_structure_role_idx IF NOT EXISTS FOR (n:Entity) ON (n.structure_role)")
        repo.execute("CALL db.awaitIndexes(60)")
        yield repo
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "removed.rdb")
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


def _supersede(engine: Any, project_id: str) -> None:
    """Retire *project_id* as a transfer does: superseded, with its root key nulled."""
    engine.execute(
        "MATCH (p:ProjectIdentity {project_id: $id}) "
        "SET p.state = 'superseded', p.root_key = null",
        {"id": project_id},
    )


def _write_file(root: Path, rel: str, content: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    # A distinct mtime, so the writer's incremental diff sees the edit.
    stamp = time.time() + 10
    os.utime(path, (stamp, stamp))


def _publish_scan(engine: Any, scan: ProjectScanResult, claim: IdentityClaim) -> None:
    """Publish *scan* through the adapter with a graph-issued scan generation."""
    adapter = MemoryGraphAdapter(engine)
    scan.scan_generation = adapter.begin_structure_scan(claim)
    adapter.write_project_structure(scan, "s", "u")


def _publish_tree(engine: Any, root: Path, name: str, claim: IdentityClaim) -> None:
    """Scan the real tree at *root* and publish the scan through the adapter."""
    scan = ProjectScanner().scan(root, name=name)
    scan.project_id = claim.project_id
    scan.identity_generation = claim.generation
    _publish_scan(engine, scan, claim)


def _publish_capped(
    engine: Any, root: Path, name: str, claim: IdentityClaim, *, dropped: str
) -> None:
    """Publish a capped scan: *dropped* is an eligible file the cap left out.

    ``ProjectScanResult.partial_index`` is derived from the coverage counts, so truncation is
    marked the way the scanner marks it: the file leaves ``files`` while the eligible count stays
    above the indexed one.
    """
    scan = ProjectScanner().scan(root, name=name)
    scan.project_id = claim.project_id
    scan.identity_generation = claim.generation
    remaining = [entry for entry in scan.files if entry.rel_path != dropped]
    assert len(remaining) < len(scan.files), f"{dropped} was not a scanned file"
    scan.files = remaining
    scan.capped_files = [dropped]
    scan.files_indexed = len(scan.files)
    scan.files_eligible = max(scan.files_eligible, scan.files_indexed + 1)
    assert scan.partial_index, "a capped scan must report the truncation writers gate on"
    _publish_scan(engine, scan, claim)


def _hand_scan(
    claim: IdentityClaim, name: str, root: Path, files: list[FileEntry]
) -> ProjectScanResult:
    """A scan result carrying *files* (and their directories), shaped as the scanner writes it."""
    directories = sorted({f.rel_path.rsplit("/", 1)[0] for f in files if "/" in f.rel_path})
    return ProjectScanResult(
        name=name,
        root_path=str(root),
        stack="python",
        description="hand-built scan",
        directories=[DirEntry(rel_path=rel) for rel in directories],
        files=files,
        files_discovered=len(files),
        files_eligible=len(files),
        files_indexed=len(files),
        scan_fingerprint=f"hand-{len(files)}-{'-'.join(f.role for f in files)}",
        project_id=claim.project_id,
        identity_generation=claim.generation,
    )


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
        engine.execute(
            "MATCH (n) WHERE n.uuid IN $uuids DETACH DELETE n", {"uuids": list(uuids)}
        )


# ---------------------------------------------------------------------------
# Graph reads used as assertions
# ---------------------------------------------------------------------------


def _rows_at(engine: Any, name: str, path: str) -> list[dict[str, object]]:
    """Every structure row at *path* under *name*: role, uuid, stored mtime and dirty state."""
    return engine.execute(
        """MATCH (n:Entity {structure_project: $p, structure_path: $path})
        RETURN n.structure_role AS role, n.uuid AS uuid, n.file_mtime AS mtime,
               n.structure_dirty AS dirty, n.dirty_at AS dirty_at,
               n.structure_project_id AS project_id""",
        {"p": name, "path": path},
    )


def _one_row(engine: Any, name: str, path: str) -> dict[str, object]:
    rows = _rows_at(engine, name, path)
    assert len(rows) == 1, rows
    return rows[0]


def _symbols(engine: Any, row_uuid: str) -> list[str]:
    """The symbol paths the row at *row_uuid* DEFINES."""
    rows = engine.execute(
        """MATCH (f:Entity {uuid: $uuid})-[:DEFINES]->(s:Entity {structure_role: 'symbol'})
        RETURN s.structure_path AS path ORDER BY path""",
        {"uuid": row_uuid},
    )
    return [str(r["path"]) for r in rows]


def _seed_memory(engine: Any, label: str) -> str:
    """A semantic memory row as an episode leaves it: unstamped, unflagged, never retired."""
    memory_uuid = str(uuid.uuid4())
    engine.execute(
        """CREATE (:Entity {uuid: $uuid, name: $name, content: $name, type: 'SEMANTIC',
        scope: 'PERSISTENT', source: 'test', group_id: '', user_flagged: false})""",
        {"uuid": memory_uuid, "name": label},
    )
    return memory_uuid


def _anchor(engine: Any, memory_uuid: str, row_uuid: str, *, weight: float = 0.5) -> int:
    """Anchor the memory to the row through the product's own anchor-edge writer."""
    return build_graph_backend(engine).create_anchor_edges(
        memory_uuid, [row_uuid], confidence=weight, source="narrative_path"
    )


def _set_anchor_created_at(engine: Any, memory_uuid: str, when: datetime) -> None:
    """Pin the anchor's created_at to *when*, in the stored instant type the engine writes."""
    stored = dialect_for(engine).instant_parameter("created_at")
    engine.execute(
        f"MATCH (m:Entity {{uuid: $memory}})-[a:ANCHORED_TO]->() SET a.created_at = {stored}",
        {"memory": memory_uuid, "created_at": when.isoformat()},
    )


def _anchor_edges(engine: Any, memory_uuid: str) -> list[dict[str, object]]:
    """The memory's ANCHORED_TO edges with the properties the anchor writer sets."""
    return engine.execute(
        """MATCH (m:Entity {uuid: $memory})-[a:ANCHORED_TO]->(f:Entity)
        RETURN a.uuid AS uuid, a.source AS source, a.anchor_source AS anchor_source,
               a.weight AS weight, a.fact AS fact, a.created_at AS created_at,
               f.structure_path AS path""",
        {"memory": memory_uuid},
    )


def _seed_todo(engine: Any, row_uuid: str, *, content: str, code_ref: str) -> str:
    """A Todo and its REFERENCES_FILE link, shaped as ``create_todo`` writes them.

    ``create_todo`` links an unambiguous file with ``MERGE (t)-[:REFERENCES_FILE]->(chosen)``,
    which carries no properties, so this is the same edge.
    """
    todo_uuid = str(uuid.uuid4())
    engine.execute(
        """MATCH (f:Entity {uuid: $row})
        CREATE (t:Todo {uuid: $uuid, content: $content, code_ref: $code_ref, priority: 'normal',
            status: 'open', source: 'claude-code', namespace: 'default', created_at: $now})
        CREATE (t)-[:REFERENCES_FILE]->(f)""",
        {
            "row": row_uuid,
            "uuid": todo_uuid,
            "content": content,
            "code_ref": code_ref,
            "now": datetime.now(timezone.utc).isoformat(),
        },
    )
    return todo_uuid


def _todo_links(engine: Any, todo_uuid: str) -> list[str]:
    rows = engine.execute(
        """MATCH (t:Todo {uuid: $uuid})-[:REFERENCES_FILE]->(f:Entity)
        RETURN f.structure_path AS path ORDER BY path""",
        {"uuid": todo_uuid},
    )
    return [str(r["path"]) for r in rows]


def _todo_linked_file(engine: Any, todo_uuid: str) -> object:
    """The linked file the todo reader reports, through the engine's own todo repository."""
    todo = build_graph_backend(engine).todos().get_todo(todo_uuid)
    assert todo is not None, f"todo {todo_uuid} is not readable"
    return todo["linked_file_path"]


def _stale_memories(engine: Any, name: str) -> list[dict[str, Any]]:
    """The adapter's stale-anchor read for *name*, unscoped by namespace."""
    return MemoryGraphAdapter(engine).stale_anchored_memories(project=name)


def _reader(engine: Any) -> StructureGraphWriter:
    return StructureGraphWriter(engine)


# ---------------------------------------------------------------------------
# Case 1 -- the file returns: same uuid, both links, symbols and role back
# ---------------------------------------------------------------------------


def test_a_returning_file_keeps_its_row_links_and_symbols(engine_repo, tmp_path) -> None:
    name, project_id = _fresh("c1-return")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "pyproject.toml", "[project]\nname='p'\n")
    _write_file(root, "pkg/core.py", "def alpha():\n    return 1\n")
    _write_file(root, "pkg/other.py", "def omega():\n    return 2\n")
    claim = _identity(engine_repo, project_id, root)
    seeded: list[str] = []
    try:
        _publish_tree(engine_repo, root, name, claim)
        row = _one_row(engine_repo, name, "pkg/core.py")
        assert row["role"] == "file"
        row_uuid = str(row["uuid"])
        assert _symbols(engine_repo, row_uuid) == ["pkg/core.py::alpha"]

        memory = _seed_memory(engine_repo, "core.py must not be edited")
        seeded.append(memory)
        assert _anchor(engine_repo, memory, row_uuid, weight=0.5) == 1
        todo = _seed_todo(engine_repo, row_uuid, content="Harden core", code_ref="pkg/core.py")
        seeded.append(todo)
        assert [e["path"] for e in _anchor_edges(engine_repo, memory)] == ["pkg/core.py"]
        assert _todo_links(engine_repo, todo) == ["pkg/core.py"]

        (root / "pkg" / "core.py").unlink()
        _publish_tree(engine_repo, root, name, claim)

        retired = _one_row(engine_repo, name, "pkg/core.py")
        assert retired["role"] == "removed_file"
        assert retired["uuid"] == row_uuid, "the retiring scan must keep the same row"
        assert retired["mtime"] is None, "a retired row carries no stored time"
        assert retired["dirty"] is True, "the change mark is what makes an older memory stale"
        assert _symbols(engine_repo, row_uuid) == []
        assert [e["path"] for e in _anchor_edges(engine_repo, memory)] == ["pkg/core.py"]
        assert _todo_links(engine_repo, todo) == ["pkg/core.py"]

        _write_file(root, "pkg/core.py", "def alpha():\n    return 1\n")
        _publish_tree(engine_repo, root, name, claim)

        back = _one_row(engine_repo, name, "pkg/core.py")
        assert back["role"] == "file"
        assert back["uuid"] == row_uuid, "the returning file must reuse the retired row"
        assert back["mtime"] is not None
        assert _symbols(engine_repo, row_uuid) == ["pkg/core.py::alpha"]
        [edge] = _anchor_edges(engine_repo, memory)
        assert edge["path"] == "pkg/core.py"
        assert float(edge["weight"]) == 0.5
        assert edge["anchor_source"] == "narrative_path"
        assert edge["source"] == "structural-anchor"
        assert edge["fact"] == "Memory linked to code file: pkg/core.py"
        assert edge["uuid"], edge
        assert edge["created_at"] is not None, edge
        assert _todo_links(engine_repo, todo) == ["pkg/core.py"]
        assert _todo_linked_file(engine_repo, todo) == "pkg/core.py"
    finally:
        _drop_names(engine_repo, [name], [project_id])
        _drop_uuids(engine_repo, seeded)


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        ("pyproject.toml", "[project]\nname = 'p'\n"),
        ("tests/test_alpha.py", "def test_alpha():\n    assert True\n"),
        ("main.py", "def main():\n    return 0\n"),
    ],
    ids=["config", "test", "entrypoint"],
)
def test_a_returning_config_test_or_entrypoint_file_keeps_its_role_and_stays_stale(
    engine_repo, tmp_path, rel_path: str, content: str
) -> None:
    """A returning config, test or entrypoint file gets its role back and stays reported stale."""
    name, project_id = _fresh("c1-role")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "pkg/other.py", "def omega():\n    return 2\n")  # the tree is never empty
    _write_file(root, rel_path, content)
    claim = _identity(engine_repo, project_id, root)
    seeded: list[str] = []
    try:
        _publish_tree(engine_repo, root, name, claim)
        row = _one_row(engine_repo, name, rel_path)
        role = str(row["role"])
        assert role in ("config", "test", "entrypoint"), role
        row_uuid = str(row["uuid"])
        memory = _seed_memory(engine_repo, f"{rel_path} must not change")
        seeded.append(memory)
        assert _anchor(engine_repo, memory, row_uuid) == 1
        _set_anchor_created_at(engine_repo, memory, EARLIER)
        assert _stale_memories(engine_repo, name) == [], "a fresh anchor is not stale yet"

        (root / rel_path).unlink()
        _publish_tree(engine_repo, root, name, claim)
        assert _one_row(engine_repo, name, rel_path)["role"] == "removed_file"

        _write_file(root, rel_path, content)
        _publish_tree(engine_repo, root, name, claim)
        back = _one_row(engine_repo, name, rel_path)
        assert back["role"] == role
        assert back["uuid"] == row_uuid
        stale = _stale_memories(engine_repo, name)
        assert [(str(r["memory_uuid"]), str(r["path"])) for r in stale] == [
            (memory, rel_path)
        ]
    finally:
        _drop_names(engine_repo, [name], [project_id])
        _drop_uuids(engine_repo, seeded)


@pytest.mark.parametrize("known_before", [True, False], ids=["returned", "new"])
def test_a_file_that_could_not_be_read_gets_its_symbols_from_the_next_scan(
    engine_repo, tmp_path, known_before: bool
) -> None:
    """Its time is unchanged by then, so only the outdated mark makes the next scan write them."""
    name, project_id = _fresh("c1-unread")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "pkg/other.py", "def omega():\n    return 2\n")
    core = root / "pkg" / "core.py"
    claim = _identity(engine_repo, project_id, root)
    seeded: list[str] = []
    try:
        if known_before:
            _write_file(root, "pkg/core.py", "def alpha():\n    return 1\n")
        _publish_tree(engine_repo, root, name, claim)
        if known_before:
            memory = _seed_memory(engine_repo, "core.py must not be edited")
            seeded.append(memory)
            row_uuid = str(_one_row(engine_repo, name, "pkg/core.py")["uuid"])
            assert _anchor(engine_repo, memory, row_uuid) == 1
            core.unlink()
            _publish_tree(engine_repo, root, name, claim)
            assert _one_row(engine_repo, name, "pkg/core.py")["role"] == "removed_file"

        _write_file(root, "pkg/core.py", "def alpha():\n    return 1\n")
        scan = ProjectScanner().scan(root, name=name)
        scan.project_id = claim.project_id
        scan.identity_generation = claim.generation
        scan.symbols = [s for s in scan.symbols if s.file_path != "pkg/core.py"]
        scan.import_sources_unread = ["pkg/core.py"]
        _publish_scan(engine_repo, scan, claim)
        unread = _one_row(engine_repo, name, "pkg/core.py")
        assert unread["role"] == "file"
        assert _symbols(engine_repo, str(unread["uuid"])) == []

        _publish_tree(engine_repo, root, name, claim)

        assert _symbols(engine_repo, str(unread["uuid"])) == ["pkg/core.py::alpha"]
    finally:
        _drop_names(engine_repo, [name], [project_id])
        _drop_uuids(engine_repo, seeded)


# ---------------------------------------------------------------------------
# Case 2 -- the file returns with other content: the older memory is stale
# ---------------------------------------------------------------------------


def test_a_returning_file_with_other_content_leaves_the_older_memory_stale(
    engine_repo, tmp_path
) -> None:
    name, project_id = _fresh("c2-other")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "pkg/core.py", "def alpha():\n    return 1\n")
    _write_file(root, "pkg/other.py", "def omega():\n    return 2\n")
    claim = _identity(engine_repo, project_id, root)
    seeded: list[str] = []
    try:
        _publish_tree(engine_repo, root, name, claim)
        row = _one_row(engine_repo, name, "pkg/core.py")
        row_uuid = str(row["uuid"])
        assert _symbols(engine_repo, row_uuid) == ["pkg/core.py::alpha"]

        memory = _seed_memory(engine_repo, "alpha is the only entry point")
        seeded.append(memory)
        assert _anchor(engine_repo, memory, row_uuid) == 1
        _set_anchor_created_at(engine_repo, memory, EARLIER)
        assert _stale_memories(engine_repo, name) == [], "a fresh anchor is not stale yet"

        (root / "pkg" / "core.py").unlink()
        _publish_tree(engine_repo, root, name, claim)
        assert _one_row(engine_repo, name, "pkg/core.py")["role"] == "removed_file"

        _write_file(root, "pkg/core.py", "def beta():\n    return 2\n")
        _publish_tree(engine_repo, root, name, claim)

        back = _one_row(engine_repo, name, "pkg/core.py")
        assert back["role"] == "file"
        assert back["uuid"] == row_uuid
        assert _symbols(engine_repo, row_uuid) == ["pkg/core.py::beta"]
        stale = _stale_memories(engine_repo, name)
        assert [(str(r["memory_uuid"]), str(r["path"])) for r in stale] == [
            (memory, "pkg/core.py")
        ]
    finally:
        _drop_names(engine_repo, [name], [project_id])
        _drop_uuids(engine_repo, seeded)


# ---------------------------------------------------------------------------
# Case 3 -- the file never returns: every reader leaves the retired row out
# ---------------------------------------------------------------------------


def test_a_file_that_never_returns_stays_out_of_every_reader(engine_repo, tmp_path) -> None:
    name, project_id = _fresh("c3-gone")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "pkg/core.py", "def alpha():\n    return 1\n")
    _write_file(root, "pkg/other.py", "def omega():\n    return 2\n")
    claim = _identity(engine_repo, project_id, root)
    seeded: list[str] = []
    try:
        _publish_tree(engine_repo, root, name, claim)
        row = _one_row(engine_repo, name, "pkg/core.py")
        row_uuid = str(row["uuid"])
        memory = _seed_memory(engine_repo, "core.py owns the lock")
        seeded.append(memory)
        assert _anchor(engine_repo, memory, row_uuid) == 1
        _set_anchor_created_at(engine_repo, memory, EARLIER)
        todo = _seed_todo(engine_repo, row_uuid, content="Harden core", code_ref="pkg/core.py")
        seeded.append(todo)
        assert _todo_linked_file(engine_repo, todo) == "pkg/core.py"
        assert _reader(engine_repo).which_paths_indexed(name, ["pkg/core.py"]) == {"pkg/core.py"}

        (root / "pkg" / "core.py").unlink()
        _publish_tree(engine_repo, root, name, claim)
        assert _one_row(engine_repo, name, "pkg/core.py")["role"] == "removed_file"

        reader = _reader(engine_repo)
        listed = {f["path"] for f in reader.query_evidence_files(project_id)}
        assert "pkg/core.py" not in listed and "pkg/other.py" in listed, listed
        overview = reader.query_overview(name)["entities"]
        assert "removed_file" not in overview, overview
        assert overview.get("file") == 1, overview
        evidence = reader.query_evidence_overview(project_id)["entities"]
        assert "removed_file" not in evidence, evidence
        assert evidence.get("file") == 1, evidence
        assert reader.which_paths_indexed(name, ["pkg/core.py", "pkg/other.py"]) == {
            "pkg/other.py"
        }
        assert "error" in reader.query_context(name, "pkg/core.py")
        assert "error" not in reader.query_context(name, "pkg/other.py")
        candidates = [
            entry
            for entry in build_graph_backend(engine_repo).list_project_identity_candidates()
            if entry["id"] == project_id
        ]
        assert len(candidates) == 1, candidates
        counted = engine_repo.execute(
            """MATCH (n:Entity {structure_project_id: $id})
            WHERE coalesce(n.structure_role, '') <> 'removed_file'
            RETURN count(n) AS entities""",
            {"id": project_id},
        )[0]["entities"]
        assert int(candidates[0]["entities"]) == int(counted), candidates

        assert [e["path"] for e in _anchor_edges(engine_repo, memory)] == ["pkg/core.py"]
        stale = _stale_memories(engine_repo, name)
        assert [(str(r["memory_uuid"]), str(r["path"])) for r in stale] == [
            (memory, "pkg/core.py")
        ]
        assert _todo_links(engine_repo, todo) == ["pkg/core.py"]
        assert _todo_linked_file(engine_repo, todo) == "pkg/core.py"
    finally:
        _drop_names(engine_repo, [name], [project_id])
        _drop_uuids(engine_repo, seeded)


# ---------------------------------------------------------------------------
# Case 4 -- nothing points at a retired row, so the same scan collects it
# ---------------------------------------------------------------------------


def test_an_unlinked_removed_file_and_its_symbols_are_collected(engine_repo, tmp_path) -> None:
    name, project_id = _fresh("c4-orphan")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "orphan.py", "def ghost():\n    return 1\n")
    _write_file(root, "pkg/other.py", "def omega():\n    return 2\n")
    claim = _identity(engine_repo, project_id, root)
    try:
        _publish_tree(engine_repo, root, name, claim)
        row = _one_row(engine_repo, name, "orphan.py")
        row_uuid = str(row["uuid"])
        assert _symbols(engine_repo, row_uuid) == ["orphan.py::ghost"]

        (root / "orphan.py").unlink()
        _publish_tree(engine_repo, root, name, claim)

        assert _rows_at(engine_repo, name, "orphan.py") == [], "nothing pointed at the row"
        assert _symbols(engine_repo, row_uuid) == [], "its symbols went with it"
        other_uuid = str(_one_row(engine_repo, name, "pkg/other.py")["uuid"])
        assert _symbols(engine_repo, other_uuid) == ["pkg/other.py::omega"]
    finally:
        _drop_names(engine_repo, [name], [project_id])


def test_a_removed_file_is_collected_when_the_role_index_is_used(engine_repo, tmp_path) -> None:
    """Neo4j's role index still returns a row this transaction retired and then deleted (#1852)."""
    name, project_id = _fresh("c4-index")
    root = (tmp_path / "proj").resolve()
    for rel in ("orphan.py", "pkg/orphan2.py", "pkg/other.py"):
        _write_file(root, rel, "def omega():\n    return 2\n")
    claim = _identity(engine_repo, project_id, root)
    stranger = f"{project_id}-stranger"
    _identity(engine_repo, stranger, (tmp_path / "theirs").resolve())
    try:
        _publish_tree(engine_repo, root, name, claim)
        # Retired rows from before identity stamps, and of another project with the same name.
        for path, owner in (("legacy.py", None), ("theirs.py", stranger)):
            engine_repo.execute(
                """CREATE (n:Entity {uuid: $uuid, structure_project: $p, structure_path: $path,
                structure_role: 'removed_file', name: $path}) SET n.structure_project_id = $owner""",
                {"uuid": str(uuid.uuid4()), "p": name, "path": path, "owner": owner},
            )
        (root / "orphan.py").unlink()
        (root / "pkg/orphan2.py").unlink()

        _publish_tree(engine_repo, root, name, claim)

        for gone in ("orphan.py", "pkg/orphan2.py", "legacy.py"):
            assert _rows_at(engine_repo, name, gone) == [], gone
        assert len(_rows_at(engine_repo, name, "pkg/other.py")) == 1
        assert len(_rows_at(engine_repo, name, "theirs.py")) == 1, "another project's row is not ours"
    finally:
        _drop_names(engine_repo, [name], [project_id, stranger])


def test_a_removed_file_row_is_collected_once_its_memory_is_gone(engine_repo, tmp_path) -> None:
    name, project_id = _fresh("c4-orphaned")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "kept.py", "def alpha():\n    return 1\n")
    _write_file(root, "pkg/other.py", "def omega():\n    return 2\n")
    claim = _identity(engine_repo, project_id, root)
    seeded: list[str] = []
    try:
        _publish_tree(engine_repo, root, name, claim)
        row_uuid = str(_one_row(engine_repo, name, "kept.py")["uuid"])
        memory = _seed_memory(engine_repo, "kept.py is the entry")
        seeded.append(memory)
        assert _anchor(engine_repo, memory, row_uuid) == 1

        (root / "kept.py").unlink()
        _publish_tree(engine_repo, root, name, claim)
        assert _one_row(engine_repo, name, "kept.py")["role"] == "removed_file"

        _drop_uuids(engine_repo, [memory])
        assert _anchor_edges(engine_repo, memory) == []
        _publish_tree(engine_repo, root, name, claim)

        assert _rows_at(engine_repo, name, "kept.py") == [], "the link was the only thing keeping it"
    finally:
        _drop_names(engine_repo, [name], [project_id])
        _drop_uuids(engine_repo, seeded)


# ---------------------------------------------------------------------------
# Case 5 -- a removal seen through a stored mtime and through none, and a capped scan
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stored_time", ["mtime", "absent", "zero"])
def test_a_removal_is_seen_with_a_stored_mtime_and_without_one(
    engine_repo, tmp_path, stored_time: str
) -> None:
    """The mtime diff only sees rows it can read; the role prune sees the rest (#910)."""
    name, project_id = _fresh(f"c5-{stored_time}")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "legacy.py", "def alpha():\n    return 1\n")
    _write_file(root, "pkg/other.py", "def omega():\n    return 2\n")
    claim = _identity(engine_repo, project_id, root)
    seeded: list[str] = []
    try:
        _publish_tree(engine_repo, root, name, claim)
        row_uuid = str(_one_row(engine_repo, name, "legacy.py")["uuid"])
        if stored_time == "absent":
            engine_repo.execute(
                "MATCH (n:Entity {structure_project: $p, structure_path: 'legacy.py'}) "
                "REMOVE n.file_mtime",
                {"p": name},
            )
        elif stored_time == "zero":
            engine_repo.execute(
                "MATCH (n:Entity {structure_project: $p, structure_path: 'legacy.py'}) "
                "SET n.file_mtime = 0.0",
                {"p": name},
            )
        memory = _seed_memory(engine_repo, "legacy.py is legacy")
        seeded.append(memory)
        assert _anchor(engine_repo, memory, row_uuid) == 1

        (root / "legacy.py").unlink()
        _publish_tree(engine_repo, root, name, claim)

        retired = _one_row(engine_repo, name, "legacy.py")
        assert retired["role"] == "removed_file"
        assert retired["uuid"] == row_uuid
        assert _symbols(engine_repo, row_uuid) == []
        assert [e["path"] for e in _anchor_edges(engine_repo, memory)] == ["legacy.py"]
        assert _one_row(engine_repo, name, "pkg/other.py")["role"] == "file"
    finally:
        _drop_names(engine_repo, [name], [project_id])
        _drop_uuids(engine_repo, seeded)


def test_a_capped_scan_retires_and_collects_nothing(engine_repo, tmp_path) -> None:
    name, project_id = _fresh("c5-capped")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "kept.py", "def alpha():\n    return 1\n")
    _write_file(root, "pkg/ghost.py", "def ghost():\n    return 2\n")
    claim = _identity(engine_repo, project_id, root)
    seeded: list[str] = []
    try:
        _publish_tree(engine_repo, root, name, claim)
        row_uuid = str(_one_row(engine_repo, name, "pkg/ghost.py")["uuid"])
        memory = _seed_memory(engine_repo, "ghost.py owns the cache")
        seeded.append(memory)
        assert _anchor(engine_repo, memory, row_uuid) == 1
        # A retired row nothing points at must survive the capped scan too.
        engine_repo.execute(
            """CREATE (:Entity {uuid: $uuid, structure_project: $p, structure_project_id: $id,
            structure_path: 'prior.py', structure_role: 'removed_file', name: 'prior.py'})""",
            {"uuid": str(uuid.uuid4()), "p": name, "id": project_id},
        )

        _publish_capped(engine_repo, root, name, claim, dropped="pkg/ghost.py")

        capped = _one_row(engine_repo, name, "pkg/ghost.py")
        assert capped["role"] == "file", "a capped scan is not evidence the file is gone"
        assert capped["uuid"] == row_uuid
        assert _symbols(engine_repo, row_uuid) == ["pkg/ghost.py::ghost"]
        assert [e["path"] for e in _anchor_edges(engine_repo, memory)] == ["pkg/ghost.py"]
        assert len(_rows_at(engine_repo, name, "prior.py")) == 1, "a capped scan collects nothing"
    finally:
        _drop_names(engine_repo, [name], [project_id])
        _drop_uuids(engine_repo, seeded)


# ---------------------------------------------------------------------------
# Case 6 -- a directory takes the linked file's path and gives it back
# ---------------------------------------------------------------------------


def test_a_directory_standing_in_for_a_linked_file_keeps_the_row_and_link(
    engine_repo, tmp_path
) -> None:
    name, project_id = _fresh("c6-swap")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "foo", "value = 1\n")
    _write_file(root, "pkg/other.py", "def omega():\n    return 2\n")
    claim = _identity(engine_repo, project_id, root)
    seeded: list[str] = []
    try:
        _publish_tree(engine_repo, root, name, claim)
        row = _one_row(engine_repo, name, "foo")
        assert row["role"] == "file"
        row_uuid = str(row["uuid"])
        memory = _seed_memory(engine_repo, "foo holds the flag")
        seeded.append(memory)
        assert _anchor(engine_repo, memory, row_uuid) == 1
        _set_anchor_created_at(engine_repo, memory, EARLIER)

        (root / "foo").unlink()
        _write_file(root, "foo/inner.py", "def inner():\n    return 3\n")
        _publish_tree(engine_repo, root, name, claim)
        as_dir = _one_row(engine_repo, name, "foo")
        assert as_dir["role"] == "directory"
        assert as_dir["uuid"] == row_uuid, "the directory row must be the retired file row"
        assert [e["path"] for e in _anchor_edges(engine_repo, memory)] == ["foo"]
        assert [(str(r["memory_uuid"]), str(r["path"])) for r in _stale_memories(engine_repo, name)] == [
            (memory, "foo")
        ], "the file the memory describes is gone"

        (root / "foo" / "inner.py").unlink()
        (root / "foo").rmdir()
        _publish_tree(engine_repo, root, name, claim)
        retired = _one_row(engine_repo, name, "foo")
        assert retired["uuid"] == row_uuid
        assert retired["role"] == "removed_file", "a linked directory is retired, not deleted"
        assert [e["path"] for e in _anchor_edges(engine_repo, memory)] == ["foo"]

        _write_file(root, "foo", "value = 2\n")
        _publish_tree(engine_repo, root, name, claim)
        back = _one_row(engine_repo, name, "foo")
        assert back["role"] == "file"
        assert back["uuid"] == row_uuid
        assert [e["path"] for e in _anchor_edges(engine_repo, memory)] == ["foo"]
        assert _symbols(engine_repo, row_uuid) == []
    finally:
        _drop_names(engine_repo, [name], [project_id])
        _drop_uuids(engine_repo, seeded)


# ---------------------------------------------------------------------------
# Case 7 -- the row changes role between document and file, never retired
# ---------------------------------------------------------------------------


def test_a_file_that_becomes_a_document_and_comes_back_is_never_retired(
    engine_repo, tmp_path
) -> None:
    """A scanner document is pruned by a role prune of its own, which must not touch this row."""
    name, project_id = _fresh("c7-document")
    root = (tmp_path / "proj").resolve()
    claim = _identity(engine_repo, project_id, root)
    path = ".agent/README.md"
    seeded: list[str] = []
    try:
        _publish_scan(
            engine_repo,
            _hand_scan(claim, name, root, [FileEntry(path, role="file", file_mtime=1.0)]),
            claim,
        )
        row = _one_row(engine_repo, name, path)
        assert row["role"] == "file"
        row_uuid = str(row["uuid"])
        memory = _seed_memory(engine_repo, "the orientation doc says what matters")
        seeded.append(memory)
        assert _anchor(engine_repo, memory, row_uuid) == 1

        _publish_scan(
            engine_repo,
            _hand_scan(claim, name, root, [FileEntry(path, role="document", file_mtime=1.0)]),
            claim,
        )
        as_doc = _one_row(engine_repo, name, path)
        assert as_doc["role"] == "document"
        assert as_doc["uuid"] == row_uuid
        assert [e["path"] for e in _anchor_edges(engine_repo, memory)] == [path]

        _publish_scan(
            engine_repo,
            _hand_scan(claim, name, root, [FileEntry(path, role="file", file_mtime=1.0)]),
            claim,
        )
        back = _one_row(engine_repo, name, path)
        assert back["role"] == "file"
        assert back["uuid"] == row_uuid
        assert [e["path"] for e in _anchor_edges(engine_repo, memory)] == [path]
    finally:
        _drop_names(engine_repo, [name], [project_id])
        _drop_uuids(engine_repo, seeded)


# ---------------------------------------------------------------------------
# Case 8 -- a superseding identity publishes the name without the linked file
# ---------------------------------------------------------------------------


def test_a_new_identity_retires_the_old_identitys_file_and_keeps_the_link(
    engine_repo, tmp_path
) -> None:
    name, a_id = _fresh("c8-old")
    b_id = f"c8-new-{uuid.uuid4().hex[:10]}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, "core.py", "def alpha():\n    return 1\n")
    _write_file(root, "pkg/other.py", "def omega():\n    return 2\n")
    a_claim = _identity(engine_repo, a_id, root)
    seeded: list[str] = []
    try:
        _publish_tree(engine_repo, root, name, a_claim)
        row = _one_row(engine_repo, name, "core.py")
        row_uuid = str(row["uuid"])
        assert row["project_id"] == a_id
        memory = _seed_memory(engine_repo, "core.py is the entry")
        seeded.append(memory)
        assert _anchor(engine_repo, memory, row_uuid) == 1

        _supersede(engine_repo, a_id)
        engine_repo.execute(
            """CREATE (p:ProjectIdentity {project_id: $id, state: 'bound', bound_host: $host,
            root_key: $root_key, claim_generation: 1, canonical_root_path: $root})""",
            {
                "id": b_id,
                "host": binding_host(),
                "root_key": root_key_for(str(root)),
                "root": str(root),
            },
        )
        (root / "core.py").unlink()
        _publish_tree(engine_repo, root, name, _claim_for(b_id, root))

        retired = _one_row(engine_repo, name, "core.py")
        assert retired["role"] == "removed_file"
        assert retired["uuid"] == row_uuid
        assert retired["project_id"] == b_id, "the row belongs to the identity that retired it"
        assert retired["dirty"] is True
        assert [e["path"] for e in _anchor_edges(engine_repo, memory)] == ["core.py"]
        assert _reader(engine_repo).which_paths_indexed(name, ["core.py"]) == set()
    finally:
        _drop_names(engine_repo, [name], [a_id, b_id])
        _drop_uuids(engine_repo, seeded)


# ---------------------------------------------------------------------------
# Case 9 -- Neo4j only: two real transactions around the collect
# ---------------------------------------------------------------------------


class _Call:
    """One callable on its own thread, joined only with a deadline."""

    def __init__(self, what: str, run: Any) -> None:
        self.what = what
        self._run = run
        self.result: Any = None
        self.error: Exception | None = None
        self.thread = threading.Thread(target=self._body, daemon=True)

    def _body(self) -> None:
        try:
            self.result = self._run()
        except Exception as error:  # reported to the caller instead of vanishing in the thread
            self.error = error

    def start(self) -> None:
        self.thread.start()

    def join(self, timeout: float = 30.0) -> None:
        self.thread.join(timeout)
        assert not self.thread.is_alive(), f"timed out waiting for {self.what}"


@pytest.fixture
def neo4j_only(test_neo4j_repo):
    """The Neo4j repository: the two-transaction interleaving is a Neo4j lock property."""
    yield test_neo4j_repo


def _seed_unlinked_file_row(engine: Any, name: str, project_id: str, path: str) -> str:
    """A file row with no stored mtime, so only the role prune can retire it."""
    row_uuid = str(uuid.uuid4())
    engine.execute(
        """CREATE (:Entity {uuid: $uuid, structure_project: $p, structure_project_id: $id,
        structure_path: $path, structure_role: 'file', name: $name, source: 'project-scan'})""",
        {"uuid": row_uuid, "p": name, "id": project_id, "path": path, "name": path},
    )
    return row_uuid


def test_a_link_committed_before_the_collect_delete_saves_the_row(
    neo4j_only, tmp_path, monkeypatch
) -> None:
    """The collect's two statements are separate transactions here, so a link can land between.

    The publish still goes through the adapter (admission, guard, completion marker); only the
    single-transaction wrapper is replaced, because inside one transaction no link could commit
    between the two statements this test is about.
    """
    engine = neo4j_only
    name, project_id = _fresh("c9a-link")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "pkg/other.py", "def omega():\n    return 2\n")
    claim = _identity(engine, project_id, root)
    seeded: list[str] = []
    lock_taken, link_committed = threading.Event(), threading.Event()
    original_execute = engine.execute

    def unwrapped(self, work, *, timeout_s=None):
        return work(self)

    class _PausingRepo:
        """The repository itself, pausing after the collect's locking statement commits."""

        def __init__(self) -> None:
            self.pauses = 0

        def execute(self, query, params=None, **kwargs):
            rows = original_execute(query, params, **kwargs)
            if _COLLECT_LOCK in query and "file_mtime" not in query:
                self.pauses += 1
                lock_taken.set()
                assert link_committed.wait(20), "the link transaction did not commit"
            return rows

    try:
        _seed_unlinked_file_row(engine, name, project_id, "ghost.py")
        _seed_unlinked_file_row(engine, name, project_id, "ghost2.py")
        monkeypatch.setattr(Neo4jRepository, "execute_write", unwrapped)
        pausing = _PausingRepo()
        monkeypatch.setattr(engine, "execute", pausing.execute)

        publish = _Call(
            "the publish", lambda: _publish_tree(engine, root, name, claim)
        )
        publish.start()
        assert lock_taken.wait(20), "the collect never took its lock"
        assert _one_row(engine, name, "ghost.py")["role"] == "removed_file"

        memory = str(uuid.uuid4())
        seeded.append(memory)
        link = _Call(
            "the link transaction",
            lambda: engine.execute(
                """MATCH (n:Entity {structure_project: $p, structure_path: 'ghost.py'})
                CREATE (m:Entity {uuid: $m})-[:ANCHORED_TO {weight: 0.5}]->(n)
                RETURN count(*) AS linked""",
                {"p": name, "m": memory},
            ),
        )
        link.start()
        try:
            link.join(20)
        finally:
            link_committed.set()
        publish.join(30)

        assert publish.error is None, publish.error
        assert link.error is None, link.error
        assert pausing.pauses >= 1
        survivor = _one_row(engine, name, "ghost.py")
        assert survivor["role"] == "removed_file", "the committed link keeps the retired row"
        assert [e["path"] for e in _anchor_edges(engine, memory)] == ["ghost.py"]
        assert _rows_at(engine, name, "ghost2.py") == [], "the same collect deleted the unlinked one"
    finally:
        monkeypatch.undo()
        _drop_names(engine, [name], [project_id])
        _drop_uuids(engine, seeded)


def test_a_link_attempted_while_collect_holds_the_lock_links_nothing(
    neo4j_only, tmp_path, monkeypatch
) -> None:
    """A publish locks the retired rows until it commits; a rival link waits and then finds none."""
    engine = neo4j_only
    name, project_id = _fresh("c9b-lock")
    root = (tmp_path / "proj").resolve()
    _write_file(root, "pkg/other.py", "def omega():\n    return 2\n")
    claim = _identity(engine, project_id, root)
    seeded: list[str] = []
    locked, release = threading.Event(), threading.Event()
    original_execute_write = Neo4jRepository.execute_write
    original_tx_execute = Neo4jTransaction.execute

    def bounded(self, work, *, timeout_s=None):
        return original_execute_write(self, work, timeout_s=timeout_s or 20.0)

    def spy(self, query, params=None, *, timeout_s=None):
        rows = original_tx_execute(self, query, params, timeout_s=timeout_s)
        if _COLLECT_LOCK in query and "file_mtime" not in query:
            locked.set()
            assert release.wait(20), "the test never released the publish"
        return rows

    try:
        _seed_unlinked_file_row(engine, name, project_id, "ghost.py")
        monkeypatch.setattr(Neo4jRepository, "execute_write", bounded)
        monkeypatch.setattr(Neo4jTransaction, "execute", spy)

        publish = _Call(
            "the publish", lambda: _publish_tree(engine, root, name, claim)
        )
        publish.start()
        assert locked.wait(20), "the collect never locked the retired row"

        memory = str(uuid.uuid4())
        seeded.append(memory)

        def link_it():
            def work(tx):
                rows = tx.execute(
                    """MATCH (n:Entity {structure_project: $p, structure_path: 'ghost.py'})
                    CREATE (m:Entity {uuid: $m})-[:ANCHORED_TO {weight: 0.5}]->(n)
                    RETURN count(*) AS linked""",
                    {"p": name, "m": memory},
                )
                return int(rows[0]["linked"]) if rows else 0

            return engine.execute_write(work, timeout_s=5.0)

        link = _Call("the link transaction", link_it)
        link.start()
        time.sleep(0.5)
        assert link.thread.is_alive(), "the link must be waiting on the collect's lock"
        release.set()
        publish.join(40)
        link.join(40)

        assert publish.error is None, publish.error
        marker = engine.execute(
            """MATCH (p:Entity {structure_project: $p, structure_role: 'project'})
            RETURN p.scan_fingerprint AS fingerprint""",
            {"p": name},
        )
        assert marker and marker[0]["fingerprint"], "the publish must reach its completion marker"
        assert _rows_at(engine, name, "ghost.py") == [], "the collect deleted the unlinked row"
        linked = engine.execute(
            "MATCH (m:Entity {uuid: $m})-[:ANCHORED_TO]->() RETURN count(*) AS c", {"m": memory}
        )[0]["c"]
        assert int(linked) == 0, "the rival link committed against a row that was gone"
    finally:
        release.set()
        monkeypatch.undo()
        _drop_names(engine, [name], [project_id])
        _drop_uuids(engine, seeded)
