"""Adoption of rows a superseded identity left under a project's name (#915, #907).

Cases 1-3: a new identity publishing the same name takes over the structure rows, edges and
documents the previous identity left behind, without deleting anything a capped scan cannot
prove gone. Run against real Neo4j and FalkorDB with ``pytest --run-online``.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from neo4j.exceptions import TransientError

import menhir.infrastructure.neo4j as neo4j_module
from menhir.infrastructure import structure_publication
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.falkor_instant import decode_instant
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jRepository, Neo4jTransaction
from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
from menhir.infrastructure.project_scanner import (
    SCANNER_SCHEMA_VERSION,
    ProjectScanner,
    ProjectScanResult,
)
from menhir.infrastructure.structure_queries_folders import FolderSaveMixin
from menhir.infrastructure.structure_write_fence import IdentityClaim

pytestmark = [pytest.mark.online]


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

    repo = FalkorLiteRepository(tmp_path / "adopt.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _write_file(root: Path, rel: str, content: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    # A distinct mtime, so a later scan of an untouched file still reads the same stamp.
    stamp = time.time() + 10
    os.utime(path, (stamp, stamp))


# ---------------------------------------------------------------------------
# Identity helpers
# ---------------------------------------------------------------------------


def _bound_identity(engine, project_id: str, root: str) -> None:
    """A bound identity at *root*, shaped as the online publication fixtures create one."""
    engine.execute(
        """CREATE (p:ProjectIdentity {project_id: $id, state: 'bound', bound_host: $host,
        root_key: $root_key, claim_generation: 1, canonical_root_path: $root})""",
        {
            "id": project_id,
            "host": binding_host(),
            "root_key": root_key_for(root),
            "root": root,
        },
    )


def _supersede(engine, project_id: str) -> None:
    """Retire *project_id* as a transfer does: superseded, with its root key nulled.

    The NULL is what vacates the ``(bound_host, root_key)`` uniqueness constraint so the
    incoming identity can be bound at the same root.
    """
    engine.execute(
        "MATCH (p:ProjectIdentity {project_id: $id}) "
        "SET p.state = 'superseded', p.root_key = null",
        {"id": project_id},
    )


def _transfer(engine, *, old: str, new: str, root: Path) -> None:
    """Supersede identity *old* and bind *new* at *root*, as a real transfer leaves them."""
    _supersede(engine, old)
    _bound_identity(engine, new, str(root))


def _claim_for(project_id: str, root: Path) -> IdentityClaim:
    """The claim a scan of *root* under *project_id* presents when it writes."""
    return IdentityClaim(
        project_id=project_id,
        root_key=root_key_for(str(root)),
        generation=1,
        host=binding_host(),
    )


# ---------------------------------------------------------------------------
# Publication helpers
# ---------------------------------------------------------------------------


def _scan_carrying(root: Path, name: str, claim: IdentityClaim) -> ProjectScanResult:
    """A fresh scan carrying the identity fields the adapter's guarded publish reads."""
    scan = ProjectScanner().scan(root, name=name)
    scan.project_id = claim.project_id
    scan.identity_generation = claim.generation
    return scan


def _publish_scan(engine, scan: ProjectScanResult, claim: IdentityClaim) -> None:
    """Publish *scan* through the adapter with a graph-issued scan generation."""
    adapter = MemoryGraphAdapter(engine)
    scan.scan_generation = adapter.begin_structure_scan(claim)
    adapter.write_project_structure(scan, "s", "u")


def _publish_through_adapter(
    engine, root: Path, name: str, claim: IdentityClaim
) -> None:
    """Publish one fresh scan through the guarded adapter command both engines accept."""
    _publish_scan(engine, _scan_carrying(root, name, claim), claim)


def _publish_capped(
    engine, root: Path, name: str, claim: IdentityClaim, *, dropped: str
) -> None:
    """Publish a capped scan: *dropped* is an eligible file the cap left out.

    ``ProjectScanResult.partial_index`` is derived from the coverage counts, so truncation is
    marked the way the scanner marks it: the file leaves ``files`` while the eligible count
    stays above the indexed one.
    """
    scan = _scan_carrying(root, name, claim)
    remaining = [entry for entry in scan.files if entry.rel_path != dropped]
    assert len(remaining) < len(scan.files), f"{dropped} was not a scanned file"
    scan.files = remaining
    scan.capped_files = [dropped]
    scan.files_indexed = len(scan.files)
    scan.files_eligible = max(scan.files_eligible, scan.files_indexed + 1)
    assert scan.partial_index, "a capped scan must report the truncation writers gate on"
    _publish_scan(engine, scan, claim)


def _write_document(engine, *, project: str, project_id: str, root: str) -> None:
    MemoryGraphAdapter(engine).write_document(
        root + "/guide.md",
        "document body",
        project=project,
        structure_path="docs/guide.md",
        project_id=project_id,
        identity_generation=1,
        identity_root=root,
        session_id="session",
        user_id="user",
    )


# ---------------------------------------------------------------------------
# Seeding and assertion helpers
# ---------------------------------------------------------------------------


def _rows(engine, name: str) -> list[dict[str, object]]:
    """Every structure row under *name*: path, role, id and uuid."""
    return engine.execute(
        """MATCH (n:Entity {structure_project: $p})
        RETURN n.structure_path AS path, n.structure_role AS role,
               n.structure_project_id AS id, n.uuid AS uuid""",
        {"p": name},
    )


def _defined_symbols(engine, row_uuid: str) -> list[dict[str, object]]:
    """The symbol rows *row_uuid* DEFINES: uuid, path, name and id."""
    return engine.execute(
        """MATCH (f:Entity {uuid: $uuid})-[:DEFINES]->(s:Entity {structure_role: 'symbol'})
        RETURN s.uuid AS uuid, s.structure_path AS path, s.name AS name,
               s.structure_project_id AS id""",
        {"uuid": row_uuid},
    )


def _seed_row(
    engine,
    name: str,
    path: str,
    *,
    project_id: str | None,
    role: str = "file",
    identity_source: str | None = None,
    source: str | None = None,
    mtime: float | None = None,
) -> str:
    """Plant one structure row as an earlier writer left it; returns the row's uuid.

    A seeded row carries no ``file_mtime`` unless *mtime* is given: ``get_file_mtimes`` reads
    unstamped rows under the name too, so a planted mtime would turn the publisher's first scan
    into an incremental diff.
    """
    row_uuid = str(uuid.uuid4())
    query = (
        "CREATE (n:Entity {uuid: $uuid, structure_project: $project, "
        "structure_path: $path, structure_role: $role, name: $name})"
    )
    params: dict[str, object] = {
        "uuid": row_uuid,
        "project": name,
        "path": path,
        "role": role,
        "name": path.rsplit("::", 1)[-1].rsplit("/", 1)[-1],
    }
    assignments: list[str] = []
    if project_id is not None:
        assignments.append("n.structure_project_id = $id")
        params["id"] = project_id
    if identity_source is not None:
        assignments.append("n.identity_source = $src")
        params["src"] = identity_source
    if source is not None:
        assignments.append("n.source = $source")
        params["source"] = source
    if mtime is not None:
        assignments.append("n.file_mtime = $mtime")
        params["mtime"] = mtime
    if assignments:
        query += " SET " + ", ".join(assignments)
    engine.execute(query, params)
    return row_uuid


def _seed_memory_links(engine, row_uuid: str, *, weight: float) -> tuple[str, str]:
    """A memory ANCHORED_TO the row (carrying *weight*) and a Todo REFERENCES_FILE it.

    Returns the memory and todo uuids so the test can find them again and drop them.
    """
    memory_uuid, todo_uuid = str(uuid.uuid4()), str(uuid.uuid4())
    engine.execute(
        """MATCH (f:Entity {uuid: $row})
        CREATE (m:Entity {uuid: $memory})-[:ANCHORED_TO {weight: $weight}]->(f)""",
        {"row": row_uuid, "memory": memory_uuid, "weight": weight},
    )
    engine.execute(
        """MATCH (f:Entity {uuid: $row})
        CREATE (t:Todo {uuid: $todo})-[:REFERENCES_FILE]->(f)""",
        {"row": row_uuid, "todo": todo_uuid},
    )
    return memory_uuid, todo_uuid


def _drop_seeded(engine, uuids: list[str]) -> None:
    if uuids:
        engine.execute(
            "MATCH (n) WHERE n.uuid IN $uuids DETACH DELETE n", {"uuids": list(uuids)}
        )


def _drop_names(engine, names: list[str], identity_ids: list[str]) -> None:
    for name in names:
        engine.execute("MATCH (n:Entity {structure_project: $p}) DETACH DELETE n", {"p": name})
        engine.execute("MATCH (l:StructureNameLock {name: $p}) DETACH DELETE l", {"p": name})
    for identity_id in identity_ids:
        engine.execute(
            "MATCH (p:ProjectIdentity {project_id: $id}) DETACH DELETE p", {"id": identity_id}
        )


# ---------------------------------------------------------------------------
# Case 1 -- B adopts A's rows; an ingested document is kept and restamped
# ---------------------------------------------------------------------------


def test_b_adopts_a_rows_and_keeps_a_ingested_document(engine_repo, tmp_path) -> None:
    """B's complete publish retires A's stale file and restamps A's document as its own."""
    suffix = uuid.uuid4().hex[:10]
    name = f"c2-adopt-doc-{suffix}"
    a_id, b_id = f"c2-a-{suffix}", f"c2-b-{suffix}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, "alpha.py", "def alpha():\n    pass\n")
    _write_file(root, "beta.py", "def beta():\n    pass\n")
    try:
        _bound_identity(engine_repo, a_id, str(root))
        _publish_through_adapter(engine_repo, root, name, _claim_for(a_id, root))
        _write_document(engine_repo, project=name, project_id=a_id, root=str(root))

        (root / "beta.py").unlink()
        _transfer(engine_repo, old=a_id, new=b_id, root=root)
        _publish_through_adapter(engine_repo, root, name, _claim_for(b_id, root))

        rows = _rows(engine_repo, name)
        assert [r for r in rows if r["id"] == a_id] == []
        assert [(r["path"], r["id"]) for r in rows if r["role"] == "file"] == [
            ("alpha.py", b_id)
        ]
        documents = [r for r in rows if r["path"] == "docs/guide.md"]
        assert [(r["role"], r["id"]) for r in documents] == [("document", b_id)]
    finally:
        _drop_names(engine_repo, [name], [a_id, b_id])


def test_a_partial_scan_adopts_rows_and_deletes_no_file(engine_repo, tmp_path) -> None:
    """A capped scan adopts A's rows; the file the cap dropped keeps its row."""
    suffix = uuid.uuid4().hex[:10]
    name = f"c2-adopt-cap-{suffix}"
    a_id, b_id = f"c2-a-{suffix}", f"c2-b-{suffix}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, "alpha.py", "def alpha():\n    pass\n")
    _write_file(root, "beta.py", "def beta():\n    pass\n")
    try:
        _bound_identity(engine_repo, a_id, str(root))
        _publish_through_adapter(engine_repo, root, name, _claim_for(a_id, root))

        _transfer(engine_repo, old=a_id, new=b_id, root=root)
        _publish_capped(
            engine_repo, root, name, _claim_for(b_id, root), dropped="beta.py"
        )

        rows = _rows(engine_repo, name)
        assert [r for r in rows if r["id"] == a_id] == []
        assert sorted(
            (r["path"], r["id"]) for r in rows if r["role"] == "file"
        ) == [("alpha.py", b_id), ("beta.py", b_id)]
    finally:
        _drop_names(engine_repo, [name], [a_id, b_id])


# ---------------------------------------------------------------------------
# Case 2 -- same path and mtime under both scans, different symbols
# ---------------------------------------------------------------------------


def test_b_replaces_a_symbols_at_an_unchanged_mtime(engine_repo, tmp_path) -> None:
    """B's first scan sees the path and mtime A stored, but B's symbols are the ones kept."""
    suffix = uuid.uuid4().hex[:10]
    name = f"c2-adopt-mtime-{suffix}"
    a_id, b_id = f"c2-a-{suffix}", f"c2-b-{suffix}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, "mod.py", "def alpha():\n    pass\n")
    try:
        _bound_identity(engine_repo, a_id, str(root))
        _publish_through_adapter(engine_repo, root, name, _claim_for(a_id, root))

        path = root / "mod.py"
        before = path.stat()
        path.write_text("def beta():\n    pass\n", encoding="utf-8")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert path.stat().st_mtime_ns == before.st_mtime_ns

        _transfer(engine_repo, old=a_id, new=b_id, root=root)
        _publish_through_adapter(engine_repo, root, name, _claim_for(b_id, root))

        symbols = engine_repo.execute(
            "MATCH (s:Entity {structure_project: $p, structure_role: 'symbol'}) "
            "RETURN s.structure_path AS path, s.name AS name, "
            "s.structure_project_id AS id",
            {"p": name},
        )
        assert {(r["path"], r["name"], r["id"]) for r in symbols} == {
            ("mod.py::beta", "beta", b_id)
        }
    finally:
        _drop_names(engine_repo, [name], [a_id, b_id])


# ---------------------------------------------------------------------------
# Case 3 -- two rows on one path collapse into the surviving B row
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "variant", ["a+b", "a+placeholder", "two-superseded", "unstamped+a"]
)
def test_duplicate_rows_on_one_path_merge_into_b(
    engine_repo, tmp_path, variant: str
) -> None:
    """One row survives a duplicate pair, owning both rows' anchors and file references."""
    suffix = uuid.uuid4().hex[:10]
    name = f"c2-adopt-dup-{suffix}"
    foreign_name = f"c2-foreign-{suffix}"
    a_id, b_id, c_id = (f"c2-{tag}-{suffix}" for tag in ("a", "b", "c"))
    placeholder_id = f"c2-inferred-{suffix}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, "core.py", "def shared():\n    pass\n")
    seeded: list[str] = []

    if variant == "a+b":
        row_ids: list[str | None] = [a_id, b_id]
    elif variant == "a+placeholder":
        row_ids = [a_id, placeholder_id]
    elif variant == "two-superseded":
        row_ids = [a_id, c_id]
    else:
        row_ids = [None, a_id]

    try:
        _bound_identity(engine_repo, a_id, str(root))
        if variant == "two-superseded":
            _transfer(engine_repo, old=a_id, new=c_id, root=root)
            _transfer(engine_repo, old=c_id, new=b_id, root=root)
        else:
            _transfer(engine_repo, old=a_id, new=b_id, root=root)

        expected_anchors: dict[str, float] = {}
        expected_todos: set[str] = set()
        for index, row_id in enumerate(row_ids):
            row_uuid = _seed_row(
                engine_repo,
                name,
                "core.py",
                project_id=row_id,
                identity_source="inferred" if row_id == placeholder_id else None,
            )
            weight = 0.25 * (index + 1)
            memory_uuid, todo_uuid = _seed_memory_links(
                engine_repo, row_uuid, weight=weight
            )
            expected_anchors[memory_uuid] = weight
            expected_todos.add(todo_uuid)
            seeded.extend([memory_uuid, todo_uuid])

        b_claim = _claim_for(b_id, root)
        _publish_through_adapter(engine_repo, root, name, b_claim)

        rows = _rows(engine_repo, name)
        survivors = [r for r in rows if r["path"] == "core.py"]
        assert len(survivors) == 1, survivors
        assert survivors[0]["id"] == b_id
        for old_id in (a_id, c_id, placeholder_id):
            assert [r for r in rows if r["id"] == old_id] == []

        anchored = engine_repo.execute(
            """MATCH (m:Entity)-[r:ANCHORED_TO]->(f:Entity {structure_project: $p,
            structure_path: 'core.py'})
            RETURN m.uuid AS memory, r.weight AS weight""",
            {"p": name},
        )
        assert {(str(r["memory"]), float(r["weight"])) for r in anchored} == set(
            expected_anchors.items()
        )

        referenced = engine_repo.execute(
            """MATCH (t:Todo)-[:REFERENCES_FILE]->(f:Entity {structure_project: $p,
            structure_path: 'core.py'})
            RETURN t.uuid AS todo""",
            {"p": name},
        )
        assert {str(r["todo"]) for r in referenced} == expected_todos

        if variant == "a+b":
            shared = _defined_symbols(engine_repo, str(survivors[0]["uuid"]))
            assert [(s["path"], s["id"]) for s in shared] == [("core.py::shared", b_id)]

            # An A row reappears with an extra symbol and a DEFINES edge to the symbol B's
            # row already defines. B republishes the unchanged file: adoption drops the extra
            # symbol and keeps the shared one.
            a_row = _seed_row(engine_repo, name, "core.py", project_id=a_id)
            extra = _seed_row(
                engine_repo, name, "core.py::extra", project_id=a_id, role="symbol"
            )
            # A stale cross-project edge does not give A ownership of C's symbol.
            _bound_identity(engine_repo, c_id, str(tmp_path / "foreign"))
            foreign_file = _seed_row(engine_repo, foreign_name, "core.py", project_id=c_id)
            foreign_symbol = _seed_row(
                engine_repo, foreign_name, "core.py::extra", project_id=c_id, role="symbol"
            )
            engine_repo.execute(
                "MATCH (f:Entity {uuid: $file}), (s:Entity {uuid: $symbol}) "
                "CREATE (f)-[:DEFINES]->(s)",
                {"file": foreign_file, "symbol": foreign_symbol},
            )
            for target in (extra, str(shared[0]["uuid"]), foreign_symbol):
                engine_repo.execute(
                    "MATCH (old:Entity {uuid: $old}), (sym:Entity {uuid: $sym}) "
                    "CREATE (old)-[:DEFINES]->(sym)",
                    {"old": a_row, "sym": target},
                )

            _publish_through_adapter(engine_repo, root, name, b_claim)

            foreign = _defined_symbols(engine_repo, foreign_file)
            assert [(s["uuid"], s["id"]) for s in foreign] == [(foreign_symbol, c_id)]
            symbols = engine_repo.execute(
                "MATCH (s:Entity {structure_project: $p, structure_role: 'symbol'}) "
                "RETURN s.structure_path AS path, s.structure_project_id AS id",
                {"p": name},
            )
            assert sorted((r["path"], r["id"]) for r in symbols) == [
                ("core.py::shared", b_id)
            ]
            rows = _rows(engine_repo, name)
            assert [r for r in rows if r["id"] == a_id] == []
            survivors = [r for r in rows if r["path"] == "core.py"]
            assert len(survivors) == 1, survivors
            assert survivors[0]["id"] == b_id
    finally:
        _drop_names(engine_repo, [name, foreign_name], [a_id, b_id, c_id, placeholder_id])
        _drop_seeded(engine_repo, seeded)


# ---------------------------------------------------------------------------
# Case 4 -- the losing row was marked changed: the kept row takes the later time
# ---------------------------------------------------------------------------


def _mark_dirty(engine, row_uuid: str, dirty_at: datetime) -> None:
    """Flag one seeded row changed at *dirty_at*, in the engine's stored instant form."""
    stored = dialect_for(engine).instant_parameter("dirty_at")
    engine.execute(
        f"MATCH (n:Entity {{uuid: $uuid}}) "
        f"SET n.structure_dirty = true, n.dirty_at = {stored}",
        {"uuid": row_uuid, "dirty_at": dirty_at.isoformat()},
    )


def _dirty_state(engine, row_uuid: str) -> dict[str, object]:
    """The row's stored dirty flag and dirty_at, whichever engine returned them."""
    rows = engine.execute(
        "MATCH (n:Entity {uuid: $uuid}) "
        "RETURN n.structure_dirty AS dirty, n.dirty_at AS dirty_at",
        {"uuid": row_uuid},
    )
    assert len(rows) == 1, rows
    return rows[0]


def _instant_text(value: object) -> str:
    """A stored dirty_at as canonical UTC ISO text (FalkorDB a string, Neo4j a datetime)."""
    if hasattr(value, "to_native"):
        value = value.to_native()
    if isinstance(value, (datetime, str)):
        return decode_instant(value).isoformat()
    raise AssertionError(f"unexpected stored instant: {value!r}")


@pytest.mark.parametrize("b_dirty", [True, False], ids=["b-was-dirty", "b-never-dirty"])
def test_b_adopting_a_dirty_row_keeps_the_later_dirty_at(
    engine_repo, tmp_path, b_dirty: bool
) -> None:
    """A's losing row was marked changed; B's kept row is dirty with the later of both times."""
    suffix = uuid.uuid4().hex[:10]
    name = f"c4-adopt-dirty-{suffix}"
    a_id, b_id = f"c4-a-{suffix}", f"c4-b-{suffix}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, "mod.py", "def alpha():\n    pass\n")
    earlier = datetime(2026, 3, 1, 12, 0, 0, 123456, tzinfo=UTC)
    later = datetime(2026, 3, 1, 13, 0, 0, 654321, tzinfo=UTC)
    try:
        _bound_identity(engine_repo, a_id, str(root))
        _transfer(engine_repo, old=a_id, new=b_id, root=root)
        b_claim = _claim_for(b_id, root)
        _publish_through_adapter(engine_repo, root, name, b_claim)

        b_rows = [
            r for r in _rows(engine_repo, name) if r["path"] == "mod.py" and r["id"] == b_id
        ]
        assert len(b_rows) == 1, b_rows
        b_uuid = str(b_rows[0]["uuid"])
        if b_dirty:
            _mark_dirty(engine_repo, b_uuid, earlier)
        a_uuid = _seed_row(engine_repo, name, "mod.py", project_id=a_id)
        _mark_dirty(engine_repo, a_uuid, later)

        _publish_through_adapter(engine_repo, root, name, b_claim)

        survivors = [r for r in _rows(engine_repo, name) if r["path"] == "mod.py"]
        assert len(survivors) == 1, survivors
        assert survivors[0]["id"] == b_id
        state = _dirty_state(engine_repo, b_uuid)
        assert bool(state["dirty"]) is True
        assert _instant_text(state["dirty_at"]) == later.isoformat()
    finally:
        _drop_names(engine_repo, [name], [a_id, b_id])


# ---------------------------------------------------------------------------
# Case 5 -- a placeholder project row's edges move to B's real project row
# ---------------------------------------------------------------------------


def _seed_project_row(engine, name: str, project_id: str, *, identity_source: str) -> str:
    """A project row at '.', shaped as the inferred-project writer creates one (no identity)."""
    row_uuid = str(uuid.uuid4())
    engine.execute(
        """CREATE (n:Entity {uuid: $uuid, structure_project: $project,
        structure_project_id: $id, structure_path: '.', structure_role: 'project',
        name: $project, content: $project, type: 'SEMANTIC', scope: 'PERSISTENT',
        source: 'project-scan', user_flagged: false, group_id: '', identity_source: $src,
        session_id: 's', user_id: 'u'})""",
        {"uuid": row_uuid, "project": name, "id": project_id, "src": identity_source},
    )
    return row_uuid


def _seed_calls_edge(
    engine,
    *,
    source_uuid: str,
    target_uuid: str,
    mechanism: str,
    evidence: str,
    created_at: datetime,
) -> None:
    """An inbound CALLS edge keyed by *mechanism*, as a project scan writes one."""
    created = dialect_for(engine).instant_parameter("created_at")
    engine.execute(
        f"""MATCH (s:Entity {{uuid: $src}}), (t:Entity {{uuid: $dst}})
        CREATE (s)-[:CALLS {{mechanism: $mechanism, evidence: $evidence,
        source: 'project-scan', created_at: {created}}}]->(t)""",
        {
            "src": source_uuid,
            "dst": target_uuid,
            "mechanism": mechanism,
            "evidence": evidence,
            "created_at": created_at.isoformat(),
        },
    )


def _seed_contains_repo_edge(
    engine,
    *,
    source_uuid: str,
    target_uuid: str,
    rel_path: str,
    nested_name: str,
    created_at: datetime,
) -> None:
    """An inbound CONTAINS_REPO edge keyed by *rel_path*, as a project scan writes one."""
    created = dialect_for(engine).instant_parameter("created_at")
    engine.execute(
        f"""MATCH (s:Entity {{uuid: $src}}), (t:Entity {{uuid: $dst}})
        CREATE (s)-[:CONTAINS_REPO {{rel_path: $rel_path, nested_name: $nested_name,
        source: 'project-scan', created_at: {created}}}]->(t)""",
        {
            "src": source_uuid,
            "dst": target_uuid,
            "rel_path": rel_path,
            "nested_name": nested_name,
            "created_at": created_at.isoformat(),
        },
    )


def test_b_adopts_a_placeholder_project_row_and_its_inbound_edges(
    engine_repo, tmp_path
) -> None:
    """B's republish drops the inferred placeholder row and moves its inbound edges to B's."""
    suffix = uuid.uuid4().hex[:10]
    name = f"c5-adopt-inferred-{suffix}"
    b_id, placeholder_id = f"c5-b-{suffix}", f"c5-inferred-{suffix}"
    src_a_name, src_b_name = f"c5-src-a-{suffix}", f"c5-src-b-{suffix}"
    src_a_id, src_b_id = f"c5-src-id-a-{suffix}", f"c5-src-id-b-{suffix}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, "main.py", "def main():\n    pass\n")
    created_at = datetime(2026, 3, 2, 9, 30, 0, 123456, tzinfo=UTC)
    try:
        _bound_identity(engine_repo, b_id, str(root))
        b_claim = _claim_for(b_id, root)
        _publish_through_adapter(engine_repo, root, name, b_claim)

        b_projects = [
            r
            for r in _rows(engine_repo, name)
            if r["role"] == "project" and r["path"] == "." and r["id"] == b_id
        ]
        assert len(b_projects) == 1, b_projects
        b_project_uuid = str(b_projects[0]["uuid"])

        placeholder_uuid = _seed_project_row(
            engine_repo, name, placeholder_id, identity_source="inferred"
        )
        src_a_uuid = _seed_project_row(
            engine_repo, src_a_name, src_a_id, identity_source="direct"
        )
        src_b_uuid = _seed_project_row(
            engine_repo, src_b_name, src_b_id, identity_source="direct"
        )
        _seed_calls_edge(
            engine_repo,
            source_uuid=src_a_uuid,
            target_uuid=placeholder_uuid,
            mechanism="import",
            evidence="call-a",
            created_at=created_at,
        )
        _seed_calls_edge(
            engine_repo,
            source_uuid=src_b_uuid,
            target_uuid=placeholder_uuid,
            mechanism="runtime",
            evidence="call-b",
            created_at=created_at,
        )
        _seed_contains_repo_edge(
            engine_repo,
            source_uuid=src_a_uuid,
            target_uuid=placeholder_uuid,
            rel_path="packages/sub",
            nested_name="sub",
            created_at=created_at,
        )

        _publish_through_adapter(engine_repo, root, name, b_claim)

        rows = _rows(engine_repo, name)
        projects = [r for r in rows if r["role"] == "project" and r["path"] == "."]
        assert len(projects) == 1, projects
        assert projects[0]["id"] == b_id
        assert projects[0]["uuid"] == b_project_uuid
        assert placeholder_id not in {r["id"] for r in rows}

        calls = engine_repo.execute(
            """MATCH (s:Entity)-[r:CALLS]->(p:Entity {structure_project: $p,
            structure_path: '.', structure_role: 'project'})
            RETURN s.structure_project AS src, r.mechanism AS mechanism,
                   r.evidence AS evidence, r.source AS source,
                   r.created_at AS created_at""",
            {"p": name},
        )
        assert {
            (
                str(r["src"]),
                str(r["mechanism"]),
                str(r["evidence"]),
                str(r["source"]),
                _instant_text(r["created_at"]),
            )
            for r in calls
        } == {
            (src_a_name, "import", "call-a", "project-scan", created_at.isoformat()),
            (src_b_name, "runtime", "call-b", "project-scan", created_at.isoformat()),
        }
        repos = engine_repo.execute(
            """MATCH (s:Entity)-[r:CONTAINS_REPO]->(p:Entity {structure_project: $p,
            structure_path: '.', structure_role: 'project'})
            RETURN s.structure_project AS src, r.rel_path AS rel_path,
                   r.nested_name AS nested_name, r.source AS source,
                   r.created_at AS created_at""",
            {"p": name},
        )
        assert {
            (
                str(r["src"]),
                str(r["rel_path"]),
                str(r["nested_name"]),
                str(r["source"]),
                _instant_text(r["created_at"]),
            )
            for r in repos
        } == {
            (src_a_name, "packages/sub", "sub", "project-scan", created_at.isoformat())
        }
    finally:
        _drop_names(engine_repo, [name, src_a_name, src_b_name], [b_id])


# ---------------------------------------------------------------------------
# Case 6 -- a bound identity's ingested document is not adopted
# ---------------------------------------------------------------------------


def test_b_keeps_a_bound_identitys_ingested_document(engine_repo, tmp_path) -> None:
    """C is bound at its own root and ingested a document under N; B's publish keeps C's id."""
    suffix = uuid.uuid4().hex[:10]
    name = f"c6-adopt-doc-{suffix}"
    b_id, c_id = f"c6-b-{suffix}", f"c6-c-{suffix}"
    root_b = (tmp_path / "proj-b").resolve()
    root_c = (tmp_path / "proj-c").resolve()
    root_c.mkdir(parents=True, exist_ok=True)
    _write_file(root_b, "main.py", "def main():\n    pass\n")
    try:
        _bound_identity(engine_repo, c_id, str(root_c))
        _write_document(engine_repo, project=name, project_id=c_id, root=str(root_c))

        _bound_identity(engine_repo, b_id, str(root_b))
        _publish_through_adapter(engine_repo, root_b, name, _claim_for(b_id, root_b))

        documents = [r for r in _rows(engine_repo, name) if r["path"] == "docs/guide.md"]
        assert [(r["role"], r["id"]) for r in documents] == [("document", c_id)]
    finally:
        _drop_names(engine_repo, [name], [b_id, c_id])


# ---------------------------------------------------------------------------
# Case 7 -- B already holds the path under another name M and publishes N
# ---------------------------------------------------------------------------


def _seed_extra_symbol(
    engine, name: str, path: str, *, row_uuid: str, project_id: str
) -> None:
    """An extra symbol row under *name* that *row_uuid* DEFINES, as an older writer left it."""
    symbol_uuid = _seed_row(engine, name, path, project_id=project_id, role="symbol")
    engine.execute(
        "MATCH (old:Entity {uuid: $old}), (sym:Entity {uuid: $sym}) "
        "CREATE (old)-[:DEFINES]->(sym)",
        {"old": row_uuid, "sym": symbol_uuid},
    )


def _anchored_to(engine, names: list[str], path: str) -> set[tuple[str, float, object]]:
    """Every ANCHORED_TO onto *path* across *names*: memory uuid, weight and row id."""
    rows = engine.execute(
        """MATCH (m:Entity)-[r:ANCHORED_TO]->(f:Entity {structure_path: $path})
        WHERE f.structure_project IN $names
        RETURN m.uuid AS memory, r.weight AS weight, f.structure_project_id AS id""",
        {"names": names, "path": path},
    )
    return {(str(r["memory"]), float(r["weight"]), r["id"]) for r in rows}


def _references_file(engine, names: list[str], path: str) -> set[tuple[str, object]]:
    """Every REFERENCES_FILE onto *path* across *names*: todo uuid and target row id."""
    rows = engine.execute(
        """MATCH (t:Todo)-[:REFERENCES_FILE]->(f:Entity {structure_path: $path})
        WHERE f.structure_project IN $names
        RETURN t.uuid AS todo, f.structure_project_id AS id""",
        {"names": names, "path": path},
    )
    return {(str(r["todo"]), r["id"]) for r in rows}


def test_b_publishes_n_while_holding_a_document_under_another_name(
    engine_repo, tmp_path
) -> None:
    """A's document under N merges into B's document under M; B's publish of N succeeds."""
    suffix = uuid.uuid4().hex[:10]
    name_m, name_n = f"c7-m-doc-{suffix}", f"c7-n-doc-{suffix}"
    a_id, b_id = f"c7-a-{suffix}", f"c7-b-{suffix}"
    root = (tmp_path / "proj").resolve()
    # The scanned root carries no docs/guide.md: only the ingested document exists on that path.
    _write_file(root, "main.py", "def main():\n    pass\n")
    seeded: list[str] = []
    try:
        _bound_identity(engine_repo, a_id, str(root))
        a_row = _seed_row(
            engine_repo, name_n, "docs/guide.md", project_id=a_id, role="document"
        )
        weight = 0.75
        memory_uuid, todo_uuid = _seed_memory_links(engine_repo, a_row, weight=weight)
        seeded.extend([memory_uuid, todo_uuid])
        _seed_extra_symbol(
            engine_repo, name_n, "docs/guide.md::extra", row_uuid=a_row, project_id=a_id
        )
        _transfer(engine_repo, old=a_id, new=b_id, root=root)
        _write_document(engine_repo, project=name_m, project_id=b_id, root=str(root))

        _publish_through_adapter(engine_repo, root, name_n, _claim_for(b_id, root))

        projects = [r for r in _rows(engine_repo, name_n) if r["role"] == "project"]
        assert projects, "B's publish of N must succeed"
        assert _anchored_to(engine_repo, [name_m, name_n], "docs/guide.md") == {
            (memory_uuid, weight, b_id)
        }
        assert _references_file(engine_repo, [name_m, name_n], "docs/guide.md") == {
            (todo_uuid, b_id)
        }
        assert [r for r in _rows(engine_repo, name_n) if r["id"] == a_id] == []
        extra = [
            r
            for name in (name_m, name_n)
            for r in _rows(engine_repo, name)
            if r["path"] == "docs/guide.md::extra"
        ]
        assert extra == [], extra
        documents = [
            r
            for name in (name_m, name_n)
            for r in _rows(engine_repo, name)
            if r["path"] == "docs/guide.md" and r["id"] == b_id
        ]
        assert len(documents) == 1, documents
    finally:
        _drop_names(engine_repo, [name_m, name_n], [a_id, b_id])
        _drop_seeded(engine_repo, seeded)


def test_b_publishes_n_while_holding_a_file_under_another_name(
    engine_repo, tmp_path
) -> None:
    """A's file under N merges into B's file under M; B's publish of N leaves one B row."""
    suffix = uuid.uuid4().hex[:10]
    name_m, name_n = f"c7-m-file-{suffix}", f"c7-n-file-{suffix}"
    a_id, b_id = f"c7-a-{suffix}", f"c7-b-{suffix}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, "core.py", "def shared():\n    pass\n")
    seeded: list[str] = []
    try:
        _bound_identity(engine_repo, a_id, str(root))
        a_row = _seed_row(engine_repo, name_n, "core.py", project_id=a_id)
        weight = 0.5
        memory_uuid, todo_uuid = _seed_memory_links(engine_repo, a_row, weight=weight)
        seeded.extend([memory_uuid, todo_uuid])
        _seed_extra_symbol(
            engine_repo, name_n, "core.py::extra", row_uuid=a_row, project_id=a_id
        )
        _transfer(engine_repo, old=a_id, new=b_id, root=root)

        # B's row under M as B last wrote it; no project row under M, so the publication
        # guard does not read the name change as a rename.
        b_row = _seed_row(engine_repo, name_m, "core.py", project_id=b_id)
        scanned_mtime = next(
            entry.file_mtime
            for entry in ProjectScanner().scan(root, name=name_n).files
            if entry.rel_path == "core.py"
        )
        engine_repo.execute(
            "MATCH (n:Entity {uuid: $uuid}) SET n.file_mtime = $mtime",
            {"uuid": b_row, "mtime": scanned_mtime},
        )

        _publish_through_adapter(engine_repo, root, name_n, _claim_for(b_id, root))

        projects = [r for r in _rows(engine_repo, name_n) if r["role"] == "project"]
        assert projects, "B's publish of N must succeed"
        assert _anchored_to(engine_repo, [name_m, name_n], "core.py") == {
            (memory_uuid, weight, b_id)
        }
        assert _references_file(engine_repo, [name_m, name_n], "core.py") == {
            (todo_uuid, b_id)
        }
        extra = [
            r
            for name in (name_m, name_n)
            for r in _rows(engine_repo, name)
            if r["path"] == "core.py::extra"
        ]
        assert extra == [], extra
        b_rows = [
            name
            for name in (name_m, name_n)
            for r in _rows(engine_repo, name)
            if r["path"] == "core.py" and r["id"] == b_id
        ]
        assert b_rows == [name_n], b_rows
    finally:
        _drop_names(engine_repo, [name_m, name_n], [a_id, b_id])
        _drop_seeded(engine_repo, seeded)


def test_b_publishes_n_while_its_file_is_only_under_another_name(engine_repo, tmp_path) -> None:
    """No row waits under N: B's file still moves there, and B's document stays under M."""
    suffix = uuid.uuid4().hex[:10]
    name_m, name_n = f"c7-m-only-{suffix}", f"c7-n-only-{suffix}"
    b_id = f"c7-b-{suffix}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, "core.py", "def shared():\n    pass\n")
    seeded: list[str] = []
    try:
        _bound_identity(engine_repo, b_id, str(root))
        b_row = _seed_row(engine_repo, name_m, "core.py", project_id=b_id)
        gone = _seed_row(engine_repo, name_m, "gone.py", project_id=b_id)
        engine_repo.execute(
            "MATCH (n:Entity {uuid: $uuid}) SET n.file_mtime = 1.0", {"uuid": gone}
        )
        document = _seed_row(
            engine_repo, name_m, "docs/guide.md", project_id=b_id, role="document"
        )
        memory_uuid, todo_uuid = _seed_memory_links(engine_repo, b_row, weight=0.5)
        seeded.extend([memory_uuid, todo_uuid])

        _publish_through_adapter(engine_repo, root, name_n, _claim_for(b_id, root))

        assert [r["uuid"] for r in _rows(engine_repo, name_m)] == [document]
        files = [r for r in _rows(engine_repo, name_n) if str(r["path"]).endswith(".py")]
        assert [(r["path"], r["uuid"], r["id"]) for r in files] == [("core.py", b_row, b_id)]
        symbols = _defined_symbols(engine_repo, b_row)
        assert [(s["path"], s["id"]) for s in symbols] == [("core.py::shared", b_id)]
        assert _anchored_to(engine_repo, [name_n], "core.py") == {(memory_uuid, 0.5, b_id)}
        assert _references_file(engine_repo, [name_n], "core.py") == {(todo_uuid, b_id)}
    finally:
        _drop_names(engine_repo, [name_m, name_n], [b_id])
        _drop_seeded(engine_repo, seeded)


def test_an_unstamped_row_with_the_scanned_mtime_wins_over_a_stale_one(
    engine_repo, tmp_path
) -> None:
    """The unstamped row's time matches the scan, so its symbols, not A's, are the current ones."""
    suffix = uuid.uuid4().hex[:10]
    name = f"c3-unstamped-{suffix}"
    a_id, b_id = f"c3-a-{suffix}", f"c3-b-{suffix}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, "core.py", "def shared():\n    pass\n")
    try:
        _bound_identity(engine_repo, b_id, str(root))
        claim = _claim_for(b_id, root)
        _publish_through_adapter(engine_repo, root, name, claim)
        engine_repo.execute(
            """MATCH (n:Entity {structure_project: $p})
            WHERE n.structure_path IN ['core.py', 'core.py::shared']
            SET n.structure_project_id = null""",
            {"p": name},
        )
        a_row = _seed_row(engine_repo, name, "core.py", project_id=a_id)
        _seed_extra_symbol(engine_repo, name, "core.py::extra", row_uuid=a_row, project_id=a_id)

        _publish_through_adapter(engine_repo, root, name, claim)

        files = [r for r in _rows(engine_repo, name) if r["path"] == "core.py"]
        assert [r["id"] for r in files] == [b_id]
        symbols = engine_repo.execute(
            "MATCH (s:Entity {structure_project: $p, structure_role: 'symbol'}) "
            "RETURN s.structure_path AS path",
            {"p": name},
        )
        assert [r["path"] for r in symbols] == ["core.py::shared"]
    finally:
        _drop_names(engine_repo, [name], [a_id, b_id])


# ---------------------------------------------------------------------------
# Case 8 -- the adoption cases again on Neo4j under the unique path constraint
# ---------------------------------------------------------------------------

_STRUCTURE_PATH_CONSTRAINT = "structure_project_path_unique"
# The exact statement schema.py's phase-one bootstrap issues for this constraint.
_STRUCTURE_PATH_CONSTRAINT_DDL = (
    "CREATE CONSTRAINT structure_project_path_unique IF NOT EXISTS "
    "FOR (n:Entity) REQUIRE (n.structure_project_id, n.structure_path) IS UNIQUE"
)


def _has_structure_path_constraint(engine) -> bool:
    """Whether *engine* already carries the unique structure path constraint."""
    rows = engine.execute(
        "SHOW CONSTRAINTS YIELD name "
        "WHERE name = 'structure_project_path_unique' RETURN name"
    )
    return bool(rows)


@pytest.fixture
def neo4j_adopt_repo(test_neo4j_repo):
    """Test Neo4j with ``structure_project_path_unique`` present for the fixture's lifetime.

    Under the constraint a second row on one path is an error instead of a row to merge, so the
    adoption cases run again with it in place. Only a constraint this fixture created is
    dropped afterwards.
    """
    created = not _has_structure_path_constraint(test_neo4j_repo)
    if created:
        test_neo4j_repo.execute(_STRUCTURE_PATH_CONSTRAINT_DDL)
    try:
        yield test_neo4j_repo
    finally:
        if created:
            test_neo4j_repo.execute(f"DROP CONSTRAINT {_STRUCTURE_PATH_CONSTRAINT}")


def test_case8_case1_adopts_a_rows_under_the_structure_path_constraint(
    neo4j_adopt_repo, tmp_path
) -> None:
    """Case 1 as written, run on Neo4j with the unique structure path constraint in place."""
    test_b_adopts_a_rows_and_keeps_a_ingested_document(neo4j_adopt_repo, tmp_path)


@pytest.mark.parametrize(
    "variant", ["a+b", "a+placeholder", "two-superseded", "unstamped+a"]
)
def test_case8_case3_duplicate_rows_merge_under_the_structure_path_constraint(
    neo4j_adopt_repo, tmp_path, variant: str
) -> None:
    """Case 3 as written, run on Neo4j with the unique structure path constraint in place."""
    test_duplicate_rows_on_one_path_merge_into_b(neo4j_adopt_repo, tmp_path, variant)


def test_case8_case7_publishes_n_while_holding_a_file_under_the_constraint(
    neo4j_adopt_repo, tmp_path
) -> None:
    """Case 7's file variant as written, run on Neo4j under the structure path constraint."""
    test_b_publishes_n_while_holding_a_file_under_another_name(neo4j_adopt_repo, tmp_path)


def test_case8_case7_moves_a_file_held_only_under_another_name(neo4j_adopt_repo, tmp_path) -> None:
    """Without the move, the file MERGE on (N, path) breaks the constraint and the publish fails."""
    test_b_publishes_n_while_its_file_is_only_under_another_name(neo4j_adopt_repo, tmp_path)


# ---------------------------------------------------------------------------
# Case 9 -- a second identical publish of N changes no uuid, edge or symbol
# ---------------------------------------------------------------------------


def _row_snapshot(engine, name: str) -> set[tuple[object, object, object, object]]:
    """Every row under *name*, symbol rows included: (uuid, path, role, id)."""
    return {(r["uuid"], r["path"], r["role"], r["id"]) for r in _rows(engine, name)}


def _edge_snapshot(engine, name: str) -> Counter[tuple[object, object, object]]:
    """Every edge touching a row under *name*: (source uuid, type, target uuid).

    One entry per edge, repeats kept, so parallel edges stay distinguishable.
    """
    rows = engine.execute(
        """MATCH (s)-[r]->(t)
        WHERE s.structure_project = $p OR t.structure_project = $p
        RETURN s.uuid AS source, type(r) AS kind, t.uuid AS target""",
        {"p": name},
    )
    return Counter((r["source"], r["kind"], r["target"]) for r in rows)


def test_b_republishing_n_changes_no_uuid_edge_or_symbol(engine_repo, tmp_path) -> None:
    """B's identical second publish leaves every row uuid, edge and symbol under N alone."""
    suffix = uuid.uuid4().hex[:10]
    name = f"c9-republish-{suffix}"
    a_id, b_id = f"c9-a-{suffix}", f"c9-b-{suffix}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, "core.py", "def shared():\n    pass\n")
    _write_file(root, "use.py", "from core import shared\n\n\ndef use():\n    shared()\n")
    try:
        _bound_identity(engine_repo, a_id, str(root))
        _publish_through_adapter(engine_repo, root, name, _claim_for(a_id, root))
        _write_document(engine_repo, project=name, project_id=a_id, root=str(root))

        _transfer(engine_repo, old=a_id, new=b_id, root=root)
        b_claim = _claim_for(b_id, root)
        _publish_through_adapter(engine_repo, root, name, b_claim)

        rows_before = _row_snapshot(engine_repo, name)
        edges_before = _edge_snapshot(engine_repo, name)

        _publish_through_adapter(engine_repo, root, name, b_claim)

        assert _row_snapshot(engine_repo, name) == rows_before
        assert _edge_snapshot(engine_repo, name) == edges_before
        assert rows_before, "the snapshot must see the rows N holds"
        assert edges_before, "the snapshot must see the edges touching those rows"
        assert any(kind == "DEFINES" for _, kind, _ in edges_before), edges_before
    finally:
        _drop_names(engine_repo, [name], [a_id, b_id])


# ---------------------------------------------------------------------------
# Case 10 -- a scanned document moves, an ingested one stays; two stored times count as changed
# ---------------------------------------------------------------------------


def test_b_publishes_n_and_moves_its_scanned_document_past_its_ingested_one(
    engine_repo, tmp_path
) -> None:
    """B's scanned document moves to N with its uuid and links; its ingested document stays."""
    suffix = uuid.uuid4().hex[:10]
    name_m, name_n = f"c9-m-doc-{suffix}", f"c9-n-doc-{suffix}"
    a_id, b_id = f"c9-a-{suffix}", f"c9-b-{suffix}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, ".agent/README.md", "# Orientation\n")
    seeded: list[str] = []
    try:
        _bound_identity(engine_repo, a_id, str(root))
        _transfer(engine_repo, old=a_id, new=b_id, root=root)
        scanned_doc = _seed_row(
            engine_repo,
            name_m,
            ".agent/README.md",
            project_id=b_id,
            role="document",
            source="project-scan",
        )
        weight = 0.5
        memory_uuid, todo_uuid = _seed_memory_links(engine_repo, scanned_doc, weight=weight)
        seeded.extend([memory_uuid, todo_uuid])
        ingested_doc = _seed_row(
            engine_repo,
            name_m,
            "docs/guide.md",
            project_id=b_id,
            role="document",
            source="document-ingest",
        )

        _publish_through_adapter(engine_repo, root, name_n, _claim_for(b_id, root))

        assert [r for r in _rows(engine_repo, name_n) if r["role"] == "project"], (
            "B's publish of N must succeed"
        )
        scanned = [
            r
            for name in (name_m, name_n)
            for r in _rows(engine_repo, name)
            if r["path"] == ".agent/README.md"
        ]
        assert [(r["uuid"], r["id"], r["role"]) for r in scanned] == [
            (scanned_doc, b_id, "document")
        ]
        assert _anchored_to(engine_repo, [name_m, name_n], ".agent/README.md") == {
            (memory_uuid, weight, b_id)
        }
        assert _references_file(engine_repo, [name_m, name_n], ".agent/README.md") == {
            (todo_uuid, b_id)
        }
        assert [(r["path"], r["uuid"], r["id"]) for r in _rows(engine_repo, name_m)] == [
            ("docs/guide.md", ingested_doc, b_id)
        ]
    finally:
        _drop_names(engine_repo, [name_m, name_n], [a_id, b_id])
        _drop_seeded(engine_repo, seeded)


def test_case8_case9_scanned_document_moves_under_the_structure_path_constraint(
    neo4j_adopt_repo, tmp_path
) -> None:
    """The scanned document case, run on Neo4j under the structure path constraint."""
    test_b_publishes_n_and_moves_its_scanned_document_past_its_ingested_one(
        neo4j_adopt_repo, tmp_path
    )


def test_b_replaces_symbols_when_its_own_and_an_unstamped_row_share_a_path(
    engine_repo, tmp_path
) -> None:
    """Two rows stamping one scanned path count as changed, so B's symbols replace the old one."""
    suffix = uuid.uuid4().hex[:10]
    name_m, name_n = f"c9-m-mtime-{suffix}", f"c9-n-mtime-{suffix}"
    b_id = f"c9-b-{suffix}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, "core.py", "def shared():\n    pass\n")
    try:
        _bound_identity(engine_repo, b_id, str(root))
        scanned_mtime = next(
            entry.file_mtime
            for entry in ProjectScanner().scan(root, name=name_n).files
            if entry.rel_path == "core.py"
        )
        b_row = _seed_row(engine_repo, name_m, "core.py", project_id=b_id, mtime=1.0)
        _seed_extra_symbol(
            engine_repo, name_m, "core.py::extra", row_uuid=b_row, project_id=b_id
        )
        _seed_row(engine_repo, name_n, "core.py", project_id=None, mtime=scanned_mtime)
        project_row = _seed_project_row(
            engine_repo, name_n, b_id, identity_source="direct"
        )
        engine_repo.execute(
            "MATCH (n:Entity {uuid: $uuid}) SET n.scanner_schema = $schema",
            {"uuid": project_row, "schema": SCANNER_SCHEMA_VERSION},
        )

        _publish_through_adapter(engine_repo, root, name_n, _claim_for(b_id, root))

        rows = [r for r in _rows(engine_repo, name_n) if r["path"] == "core.py"]
        assert [(r["uuid"], r["id"]) for r in rows] == [(b_row, b_id)]
        symbols = _defined_symbols(engine_repo, b_row)
        assert sorted(s["path"] for s in symbols) == ["core.py::shared"]
    finally:
        _drop_names(engine_repo, [name_m, name_n], [b_id])


# ---------------------------------------------------------------------------
# Case 11 -- a rival link waits on the adoption's lock and never vanishes
# ---------------------------------------------------------------------------


class _Call:
    """One callable on its own thread, joined only with a deadline."""

    def __init__(self, what: str, run: Callable[[], object]) -> None:
        self.what = what
        self._run = run
        self.result: object = None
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


def _anchor_targets(engine, memory: str) -> list[str]:
    rows = engine.execute(
        "MATCH (:Entity {uuid: $m})-[:ANCHORED_TO]->(n) RETURN n.uuid AS uuid", {"m": memory}
    )
    return [str(r["uuid"]) for r in rows]


def test_a_link_attempted_while_adopt_holds_the_lock_never_vanishes(
    test_neo4j_repo, tmp_path, monkeypatch
) -> None:
    """The adoption locks the losing row until commit, so a rival link cannot vanish with it.

    The rival waits and then finds no row, or Neo4j sees the two as a deadlock and may abort
    the publish; the rival then commits first, and the retried publish must move its link.
    """
    engine = test_neo4j_repo
    suffix = uuid.uuid4().hex[:10]
    name = f"c10-lock-{suffix}"
    a_id, b_id = f"c10-a-{suffix}", f"c10-b-{suffix}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, "core.py", "def shared():\n    pass\n")
    seeded: list[str] = []
    locked, release = threading.Event(), threading.Event()
    original_execute_write = Neo4jRepository.execute_write
    original_tx_execute = Neo4jTransaction.execute
    old_row = ""

    def bounded(self, work, *, timeout_s=None):
        return original_execute_write(self, work, timeout_s=timeout_s or 20.0)

    def spy(self, query, params=None, *, timeout_s=None):
        rows = original_tx_execute(self, query, params, timeout_s=timeout_s)
        if "[r:REFERENCES_FILE]->(old)" in query:
            locked.set()
            assert release.wait(20), "the test never released the publish"
        return rows

    try:
        _bound_identity(engine, a_id, str(root))
        _transfer(engine, old=a_id, new=b_id, root=root)
        kept_row = _seed_row(engine, name, "core.py", project_id=b_id)
        old_row = _seed_row(engine, name, "core.py", project_id=a_id)
        monkeypatch.setattr(Neo4jRepository, "execute_write", bounded)
        monkeypatch.setattr(Neo4jTransaction, "execute", spy)

        publish = _Call(
            "the publish",
            lambda: _publish_through_adapter(engine, root, name, _claim_for(b_id, root)),
        )
        publish.start()
        assert locked.wait(20), "the adoption never reached its REFERENCES_FILE move"

        memory = str(uuid.uuid4())
        seeded.append(memory)

        def link_it():
            def work(tx):
                rows = tx.execute(
                    """MATCH (n:Entity {uuid: $old})
                    CREATE (m:Entity {uuid: $m})-[:ANCHORED_TO {weight: 0.5}]->(n)
                    RETURN count(*) AS linked""",
                    {"old": old_row, "m": memory},
                )
                return int(rows[0]["linked"]) if rows else 0

            return engine.execute_write(work, timeout_s=5.0)

        link = _Call("the link transaction", link_it)
        link.start()
        time.sleep(0.5)
        assert link.thread.is_alive(), "the link must be waiting on the adoption's lock"
        release.set()
        publish.join(40)
        link.join(40)

        assert publish.error is None, publish.error
        rows = [r for r in _rows(engine, name) if r["path"] == "core.py"]
        assert [(r["id"], r["uuid"]) for r in rows] == [(b_id, kept_row)], rows
        assert old_row not in {r["uuid"] for r in rows}
        committed = link.error is None and link.result == 1
        assert _anchor_targets(engine, memory) == ([kept_row] if committed else []), (
            "a committed link must end on the kept row"
        )
    finally:
        release.set()
        monkeypatch.undo()
        _drop_names(engine, [name], [a_id, b_id])
        _drop_seeded(engine, seeded)


def test_a_link_committed_before_a_retried_adoption_moves_to_the_kept_row(
    test_neo4j_repo, tmp_path, monkeypatch
) -> None:
    """A publish aborted by a deadlock reads the links again, so one committed meanwhile survives."""
    engine = test_neo4j_repo
    suffix = uuid.uuid4().hex[:10]
    name = f"c10-retry-{suffix}"
    a_id, b_id = f"c10-ra-{suffix}", f"c10-rb-{suffix}"
    root = (tmp_path / "proj").resolve()
    _write_file(root, "core.py", "def shared():\n    pass\n")
    memory = str(uuid.uuid4())
    original_tx_execute = Neo4jTransaction.execute
    aborted: list[str] = []
    linked: list[int] = []
    old_row = ""

    def abort_once(self, query, params=None, *, timeout_s=None):
        rows = original_tx_execute(self, query, params, timeout_s=timeout_s)
        if "DETACH DELETE old" in query and not aborted:
            aborted.append(query)
            raise TransientError("simulated deadlock")
        return rows

    def link_between_attempts(exc, attempt, *, label) -> None:
        rows = engine.execute(
            """MATCH (n:Entity {uuid: $old})
            CREATE (m:Entity {uuid: $m})-[:ANCHORED_TO {weight: 0.5}]->(n)
            RETURN count(*) AS linked""",
            {"old": old_row, "m": memory},
        )
        linked.append(int(rows[0]["linked"]))

    try:
        _bound_identity(engine, a_id, str(root))
        _transfer(engine, old=a_id, new=b_id, root=root)
        kept_row = _seed_row(engine, name, "core.py", project_id=b_id)
        old_row = _seed_row(engine, name, "core.py", project_id=a_id)
        monkeypatch.setattr(Neo4jTransaction, "execute", abort_once)
        monkeypatch.setattr(neo4j_module, "_record_and_backoff", link_between_attempts)

        _publish_through_adapter(engine, root, name, _claim_for(b_id, root))

        assert linked == [1], "the rival link must commit once, between the two attempts"
        rows = [r for r in _rows(engine, name) if r["path"] == "core.py"]
        assert [(r["id"], r["uuid"]) for r in rows] == [(b_id, kept_row)], rows
        assert _anchor_targets(engine, memory) == [kept_row]
    finally:
        monkeypatch.undo()
        _drop_names(engine, [name], [a_id, b_id])
        _drop_seeded(engine, [memory])
