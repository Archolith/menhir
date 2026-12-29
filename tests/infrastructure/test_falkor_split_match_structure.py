"""E4: the structure split-match fixes (units 1-2) on Neo4j and on FalkorDB.

A one-node MATCH after UNWIND that a second MATCH travels from lost rows on FalkorDB 6. Each
test seeds a project whose two files hold two symbols each and pins the exact rows the fixed
statements return, or that the rows they must delete are really gone.
"""

from __future__ import annotations

import os
import uuid
from urllib.parse import urlparse

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
from menhir.infrastructure.project_scanner import FileEntry, ProjectScanResult, SymbolEntry
from menhir.infrastructure.structure_queries import StructureGraphWriter
from menhir.infrastructure.structure_write_fence import IdentityClaim

pytestmark = [pytest.mark.online]

#: file path -> (symbol name, symbol parent, structure_path)
_SYMBOLS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "a.py": (("f1", "", "a.py::f1"), ("f2", "", "a.py::f2")),
    "b.py": (("g1", "", "b.py::g1"), ("g2", "", "b.py::g2")),
    "c.py": (("h1", "", "c.py::h1"), ("h2", "C", "c.py::C.h2")),
}

_DEFINES: tuple[tuple[str, str], ...] = tuple(
    (file_path, symbol_path)
    for file_path, symbols in _SYMBOLS.items()
    for _name, _parent, symbol_path in symbols
)

#: a.py's and b.py's symbols call each other; c.py calls into both from outside the two files.
_CALLS: tuple[tuple[str, str], ...] = (
    ("a.py::f1", "b.py::g1"),
    ("a.py::f2", "b.py::g2"),
    ("b.py::g1", "a.py::f1"),
    ("b.py::g2", "a.py::f2"),
    ("c.py::h1", "b.py::g1"),
    ("c.py::C.h2", "a.py::f2"),
)

#: the `name uses unmatched` entries the scanner counts for the project row.
_NAME_USES = ("f1 4 1", "f2 3 3", "g1 5 2", "g2 0 0")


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
    name = f"split-match-structure-{uuid.uuid4().hex[:12]}"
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


def _link(repo, name: str, rel_type: str, source: str, target: str) -> None:
    """Write one edge of a compile-time type between two seeded entities."""
    repo.execute(
        f"""
        MATCH (a:Entity {{structure_project: $name, structure_path: $source}}),
              (b:Entity {{structure_project: $name, structure_path: $target}})
        CREATE (a)-[:{rel_type}]->(b)
        """,
        {"name": name, "source": source, "target": target},
    )


def _seed(repo, name: str) -> None:
    """The project row, the files with their symbols, and the calls between the symbols."""
    repo.execute(
        """
        CREATE (p:Entity {
            structure_project: $name, structure_path: '.', structure_role: 'project',
            name: $name, name_uses: $uses, name_uses_partial: false
        })
        """,
        {"name": name, "uses": list(_NAME_USES)},
    )
    for file_path, symbols in _SYMBOLS.items():
        repo.execute(
            """
            CREATE (f:Entity {
                structure_project: $name, structure_path: $path, structure_role: 'file',
                name: $path
            })
            """,
            {"name": name, "path": file_path},
        )
        for symbol_name, parent, symbol_path in symbols:
            repo.execute(
                """
                CREATE (s:Entity {
                    structure_project: $name, structure_path: $symbol,
                    structure_role: 'symbol', name: $symbol_name,
                    symbol_kind: 'function', symbol_parent: $parent
                })
                """,
                {"name": name, "symbol": symbol_path, "symbol_name": symbol_name,
                 "parent": parent},
            )
    for source, target in _DEFINES:
        _link(repo, name, "DEFINES", source, target)
    for source, target in _CALLS:
        _link(repo, name, "CALLS", source, target)


def _symbol_paths(repo, name: str) -> set[str]:
    """Every symbol path stored for the project."""
    rows = repo.execute(
        "MATCH (s:Entity {structure_project: $name, structure_role: 'symbol'}) "
        "RETURN s.structure_path AS path",
        {"name": name},
    )
    return {str(row["path"]) for row in rows}


def _symbol(file_path: str, name: str) -> SymbolEntry:
    return SymbolEntry(
        file_path=file_path, name=name, kind="function", line_no=1,
        signature=f"def {name}()", docstring="", parent="",
    )


def _publish(graph, functions: dict[str, list[str]]) -> None:
    """Publish *functions* (file path -> function names) through the adapter, as a scan does."""
    _repo, adapter, name, root, claim = graph
    token = adapter.begin_structure_scan(claim)
    adapter.write_project_structure(
        ProjectScanResult(
            name=name, root_path=root, stack="python", description="fixture",
            files=[
                FileEntry(rel_path=path, file_mtime=float(token)) for path in functions
            ],
            symbols=[
                _symbol(path, function)
                for path, names in functions.items() for function in names
            ],
            files_discovered=len(functions), files_eligible=len(functions),
            files_indexed=len(functions), scan_fingerprint=f"publish-{token}",
            project_id=claim.project_id, identity_generation=claim.generation,
            scan_generation=token,
        ),
        "s", "u",
    )


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_folder_save_reads_and_stale_symbol_delete_cover_two_files(graph):
    repo, _adapter, name, _root, claim = graph
    _seed(repo, name)
    writer = StructureGraphWriter(repo)
    files = ["a.py", "b.py"]
    # The seeded rows carry no identity stamp, so the name arm of the owner filter owns them.
    project_id = claim.project_id

    assert writer.stored_symbol_paths(name, project_id, files) == {
        "a.py::f1", "a.py::f2", "b.py::g1", "b.py::g2",
    }
    assert writer.stored_symbol_counts(name, project_id, files) == {"a.py": 2, "b.py": 2}

    writer.delete_symbols_not_in(name, project_id, {"a.py": ["a.py::f1"], "b.py": ["b.py::g2"]})

    assert writer.stored_symbol_paths(name, project_id, files) == {"a.py::f1", "b.py::g2"}
    assert writer.stored_symbol_counts(name, project_id, files) == {"a.py": 1, "b.py": 1}
    assert _symbol_paths(repo, name) == {"a.py::f1", "b.py::g2", "c.py::h1", "c.py::C.h2"}


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_incremental_symbol_delete_clears_the_old_symbols_of_both_changed_files(graph):
    repo, _adapter, name, _root, claim = graph
    _seed(repo, name)

    StructureGraphWriter(repo)._write_symbols(
        [_symbol("a.py", "f3"), _symbol("b.py", "g3")],
        [],
        name,
        project_id=claim.project_id,
        session_id="s", user_id="u", now="2026-01-01T00:00:00+00:00",
        changed_paths={"a.py", "b.py"},
    )

    assert _symbol_paths(repo, name) == {"a.py::f3", "b.py::g3", "c.py::h1", "c.py::C.h2"}


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_retiring_by_paths_removes_the_symbols_of_both_files(graph):
    repo, _adapter, name, _root, claim = graph
    _seed(repo, name)
    writer = StructureGraphWriter(repo)

    writer.delete_files(name, ["a.py", "b.py"], claim.project_id)

    assert _symbol_paths(repo, name) == {"c.py::h1", "c.py::C.h2"}
    assert writer.stored_symbol_paths(name, claim.project_id, ["a.py", "b.py"]) == set()
    rows = repo.execute(
        """
        MATCH (n:Entity {structure_project: $name})
        WHERE n.structure_path IN ['a.py', 'b.py']
        RETURN n.structure_path AS path, n.structure_role AS role
        ORDER BY path
        """,
        {"name": name},
    )
    assert rows == [
        {"path": "a.py", "role": "removed_file"},
        {"path": "b.py", "role": "removed_file"},
    ]


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_blast_radius_reports_the_callers_and_uncertain_names_of_two_changed_files(graph):
    repo, _adapter, name, _root, _claim = graph
    _seed(repo, name)

    answer = StructureGraphWriter(repo).query_blast_radius(name, ["a.py", "b.py"])

    assert answer["function_callers"] == [
        {"caller": "h1", "caller_file": "c.py", "callee": "g1"},
        {"caller": "C.h2", "caller_file": "c.py", "callee": "f2"},
    ]
    assert answer["uncertain_callers"] == [
        {"function": "f1", "file": "a.py", "has_caller": True, "uses": 1},
        {"function": "f2", "file": "a.py", "has_caller": True, "uses": 3},
        {"function": "g1", "file": "b.py", "has_caller": True, "uses": 2},
    ]


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_a_second_publish_deletes_the_symbols_it_drops_from_two_files(graph):
    """The incremental delete is composed after the other statements of one publish."""
    repo, _adapter, name, _root, _claim = graph

    _publish(graph, {"a.py": ["f1", "f2"], "b.py": ["g1", "g2"]})
    assert _symbol_paths(repo, name) == {"a.py::f1", "a.py::f2", "b.py::g1", "b.py::g2"}

    _publish(graph, {"a.py": ["f1"], "b.py": ["g1"]})
    assert _symbol_paths(repo, name) == {"a.py::f1", "b.py::g1"}
