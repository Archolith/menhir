"""Only nodes in INDEXED_FILE_ROLES count as indexed files.

A directory, symbol, endpoint, project node or retired row is not a file the
structure graph can answer for. Those paths stay in unindexed_paths so every
refusal still fires, and are reported by role in non_file_paths, except `.`
which in affected_tests means the project's own suites.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.domain.structure_paths import normalize_query_path
from menhir.infrastructure.graph_structure_reads import GraphStructureReads
from menhir.infrastructure.structure_queries import StructureGraphWriter

ENTITIES: dict[str, dict[str, Any]] = {
    "src/a.py": {"role": "file", "stack_root": ".", "runner": "pytest"},
    "src/main.py": {"role": "entrypoint", "stack_root": ".", "runner": "pytest"},
    "pyproject.toml": {"role": "config", "stack_root": ".", "runner": "pytest"},
    "tests/test_a.py": {"role": "test", "stack_root": ".", "runner": "pytest"},
    "README.md": {"role": "document", "stack_root": ".", "runner": "pytest"},
    "src/pkg": {"role": "directory", "stack_root": ".", "runner": "pytest"},
    "a.py::Foo": {"role": "symbol", "stack_root": ".", "runner": "pytest"},
    "endpoint:src/main.py:GET /x": {
        "role": "endpoint",
        "stack_root": ".",
        "runner": "pytest",
    },
    ".": {"role": "project", "stack_root": ".", "runner": "pytest"},
    "src/gone.py": {"role": "removed_file", "stack_root": "", "runner": ""},
    "src/ghost.py": {"role": None, "stack_root": "", "runner": ""},
}


class _EntityGraph:
    """Fake store that honours the role filter each structure read sends."""

    def __init__(self, entities: dict[str, dict[str, Any]] | None = None) -> None:
        self.entities = ENTITIES if entities is None else entities

    @staticmethod
    def _role_matches(role: Any, params: dict[str, Any]) -> bool:
        if "roles" in params:
            return role in set(params["roles"] or [])
        return role != "removed_file"

    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        params = dict(params or {})
        q = " ".join(query.split())
        wanted = params.get("paths") or []
        if "UNWIND $paths AS tp" in q and "structure_test_runner AS runner" in q:
            return [
                {
                    "path": path,
                    "stack_root": self.entities[path]["stack_root"],
                    "runner": self.entities[path]["runner"],
                    "role": self.entities[path]["role"],
                }
                for path in sorted(set(wanted))
                if path in self.entities
                and self._role_matches(self.entities[path]["role"], params)
            ]
        if "RETURN DISTINCT n.structure_path AS path, n.structure_role AS role" in q:
            return [
                {"path": path, "role": self.entities[path]["role"]}
                for path in sorted(set(wanted))
                if path in self.entities
                and self.entities[path]["role"] is not None
                and self.entities[path]["role"] != "removed_file"
                and not self._role_matches(self.entities[path]["role"], params)
            ]
        if "RETURN DISTINCT n.structure_path AS path" in q:
            roles = q.partition("structure_role IN [")[2].partition("]")[0]
            return [
                {"path": path}
                for path in sorted(set(wanted))
                if path in self.entities
                and (
                    f"'{self.entities[path]['role']}'" in roles
                    if roles
                    else self.entities[path]["role"] != "removed_file"
                )
            ]
        if "RETURN DISTINCT t.structure_stack_root AS stack_root" in q:
            stamps = {
                (str(e.get("stack_root") or "."), str(e["runner"]))
                for e in self.entities.values()
                if e.get("runner")
            }
            return [
                {"stack_root": root, "runner": runner}
                for root, runner in sorted(stamps)
            ]
        return []


@pytest.mark.parametrize(
    ("path", "role"),
    [
        ("src/pkg", "directory"),
        ("a.py::Foo", "symbol"),
        ("endpoint:src/main.py:GET /x", "endpoint"),
        (".", "project"),
    ],
)
def test_blast_radius_reports_a_non_file_path_as_unindexed(path: str, role: str) -> None:
    result = StructureGraphWriter(neo4j=_EntityGraph()).query_blast_radius("proj", [path])

    assert result["unindexed_paths"] == [path]
    assert result["non_file_paths"] == {path: role}


@pytest.mark.parametrize(
    "path", ["src/gone.py", "src/ghost.py"]
)
def test_blast_radius_keeps_retired_or_unknown_roles_unindexed_without_a_report(
    path: str,
) -> None:
    result = StructureGraphWriter(neo4j=_EntityGraph()).query_blast_radius("proj", [path])

    assert result["unindexed_paths"] == [path]
    assert result["non_file_paths"] == {}


def test_blast_radius_mixed_file_and_directory_reports_only_the_directory() -> None:
    result = StructureGraphWriter(neo4j=_EntityGraph()).query_blast_radius(
        "proj", ["src/a.py", "src/pkg"]
    )

    assert result["unindexed_paths"] == ["src/pkg"]
    assert result["non_file_paths"] == {"src/pkg": "directory"}


@pytest.mark.parametrize(
    ("path", "role"),
    [
        ("src/a.py", "file"),
        ("src/main.py", "entrypoint"),
        ("pyproject.toml", "config"),
        ("tests/test_a.py", "test"),
        ("README.md", "document"),
    ],
)
def test_a_real_file_in_each_indexed_role_is_indexed(path: str, role: str) -> None:
    graph = _EntityGraph()
    result = StructureGraphWriter(neo4j=graph).query_blast_radius("proj", [path])

    assert result["unindexed_paths"] == []
    assert result["non_file_paths"] == {}
    assert ENTITIES[path]["role"] == role


def test_affected_tests_with_dot_returns_project_suites_and_omits_dot() -> None:
    result = StructureGraphWriter(neo4j=_EntityGraph()).query_affected_tests("proj", ["."])

    assert result["test_commands"] == ["pytest"]
    assert result["unindexed_paths"] == []


def test_a_directory_path_adds_no_stack_in_path_stamps() -> None:
    writer = StructureGraphWriter(neo4j=_EntityGraph())

    assert writer._path_stamps("proj", ["src/pkg"]) == {}


_ROOT = "C:\\Repo"


@pytest.mark.parametrize(
    ("given", "root", "prefix", "expected"),
    [
        ("C:\\Repo", _ROOT, False, "."),
        ("c:/repo/", _ROOT, False, "."),
        ("/c/Repo", _ROOT, False, "."),
        ("/mnt/c/Repo/", _ROOT, False, "."),
        ("/srv/repo", "/srv/repo", False, "."),
        ("/srv/repo/", "/srv/repo", False, "."),
        ("./", _ROOT, False, "."),
        (".\\", _ROOT, False, "."),
        (".", _ROOT, False, "."),
        ("", _ROOT, False, ""),
        ("C:\\Repo\\", _ROOT, True, ""),
        ("c:/repo", _ROOT, True, ""),
        ("/c/Repo/", _ROOT, True, ""),
        ("/mnt/c/repo", _ROOT, True, ""),
        ("/srv/repo/", "/srv/repo", True, ""),
        ("./", _ROOT, True, ""),
        (".\\", _ROOT, True, ""),
        (".", _ROOT, True, ""),
        ("", _ROOT, True, ""),
        # Outside the root keeps today's absolute/drive spelling.
        ("C:\\Other", _ROOT, False, "C:/Other"),
        ("C:\\Other\\", _ROOT, True, "C:/Other/"),
    ],
)
def test_normalize_query_path_root_equality(
    given: str, root: str, prefix: bool, expected: str
) -> None:
    assert normalize_query_path(given, root, prefix=prefix) == expected


def _run_tool(answer: object, **kwargs: object) -> str:
    from menhir.mcp.tools.recall.query_structure import QueryStructureTool

    async def fake(project: str, query_type: str, params: dict | None = None):
        if query_type == "projects":
            return [{
                "name": "p1", "stack": "python", "description": "d", "root_path": "",
                "files_eligible": 10, "files_indexed": 10, "partial_index": False,
            }]
        return answer

    backend = MagicMock()
    backend.query_structure = AsyncMock(side_effect=fake)
    tool = QueryStructureTool()
    tool.get_backend = MagicMock(return_value=backend)
    return asyncio.run(tool.endpoint(**kwargs))


def test_files_whole_project_from_dot_slash_has_no_empty_quoted_note() -> None:
    out = _run_tool(
        [{"path": "src/a.py", "role": "file"}],
        query_type="files", project="p1", path="./",
    )

    assert "Note: read './' as the whole project." in out
    assert "''" not in out
    assert "src/a.py" in out


def test_affected_tests_from_dot_slash_has_no_import_link_gap_clause() -> None:
    data = {
        "changed_files": ["."], "affected_source_files": [],
        "test_files": [], "test_command": "pytest", "unindexed_paths": [],
        "coverage": {"known": True, "partial_index": False,
                     "files_eligible": 10, "files_indexed": 10},
    }
    out = _run_tool(data, query_type="affected_tests", project="p1", path="./")

    assert "No specific tests found for the changed files." in out
    assert "import links" not in out


def test_tests_from_dot_slash_lists_the_whole_project() -> None:
    out = _run_tool(
        [{"test": "tests/test_a.py", "source": "src/a.py"}],
        query_type="tests", project="p1", path="./",
    )

    assert "Note: read './' as the whole project." in out
    assert "Test coverage in p1 (1):" in out


@pytest.mark.parametrize("path", ["./", ".", "C:\\Repo"])
def test_query_tests_reads_the_project_root_as_every_mapping(path: str) -> None:
    store = _DocumentStore(root=_DOC_ROOT)

    StructureGraphWriter(neo4j=store).query_tests("proj", path)

    query, params = store.calls[-1]
    assert "[:TESTS]->" in query
    assert params == {"p": "proj"}


# ---------------------------------------------------------------------------
# query_documents: relative and under-root filters are normalized, others kept
# ---------------------------------------------------------------------------

_DOC_ROOT = "C:\\Repo"


class _DocumentStore:
    """Records the document read and answers the project root lookup."""

    def __init__(self, root: str = "") -> None:
        self.root = root
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((" ".join(query.split()), dict(params or {})))
        if "RETURN n.root_path AS root_path" in query:
            return [{"root_path": self.root}] if self.root else []
        return []

    def prefixes(self) -> list[list[str]]:
        return [list(p["prefixes"]) for _q, p in self.calls if "prefixes" in p]

    def document_queries(self) -> list[str]:
        return [q for q, _p in self.calls if "structure_role: 'document'" in q]


@pytest.mark.parametrize(
    ("path_filter", "expected"),
    [
        # A relative filter also reaches documents ingested under the project root.
        ("./.agent", [".agent", "C:\\Repo\\.agent", "C:/Repo/.agent"]),
        ("\\.agent", [".agent", "C:\\Repo\\.agent", "C:/Repo/.agent"]),
        ("docs/", ["docs/", "C:\\Repo\\docs\\", "C:/Repo/docs/"]),
        ("C:\\Repo\\.agent", [".agent", "C:\\Repo\\.agent", "C:/Repo/.agent"]),
        # ingest_document keeps the absolute path it was given, so an absolute filter
        # outside the root must reach the graph exactly as the caller spelled it.
        ("/some/dir", ["/some/dir"]),
        ("D:\\Other\\docs", ["D:\\Other\\docs", "D:/Other/docs"]),
        ("\\\\nas\\share\\docs", ["\\\\nas\\share\\docs", "//nas/share/docs"]),
        # A document written under a `doc:` structure_path filters as it always did.
        ("doc:notes", ["doc:notes"]),
    ],
)
def test_query_documents_normalizes_the_path_filter(
    path_filter: str, expected: list[str]
) -> None:
    store = _DocumentStore(root=_DOC_ROOT)

    StructureGraphWriter(neo4j=store).query_documents("proj", path_filter=path_filter)

    assert store.prefixes() == [expected]
    queries = store.document_queries()
    assert len(queries) == 1
    assert "any(p IN $prefixes WHERE n.structure_path STARTS WITH p)" in queries[0]


@pytest.mark.parametrize(
    ("path_filter", "expected"),
    [
        ("C:\\Repo\\docs", ["docs", "C:\\Repo\\docs", "C:/Repo/docs"]),
        (
            "C:\\Repo\\docs\\guide.md",
            ["docs/guide.md", "C:\\Repo\\docs\\guide.md", "C:/Repo/docs/guide.md"],
        ),
        ("C:/Repo/docs", ["docs", "C:/Repo/docs", "C:\\Repo\\docs"]),
    ],
)
def test_query_documents_absolute_filter_under_root_keeps_both_forms(
    path_filter: str, expected: list[str]
) -> None:
    store = _DocumentStore(root=_DOC_ROOT)

    StructureGraphWriter(neo4j=store).query_documents("proj", path_filter=path_filter)

    assert store.prefixes() == [expected]


@pytest.mark.parametrize(
    ("root", "path_filter", "stored"),
    [
        (_DOC_ROOT, "c:\\repo\\docs", "C:\\Repo\\docs\\guide.md"),
        (_DOC_ROOT, "/c/Repo/docs", "C:\\Repo\\docs\\guide.md"),
        (_DOC_ROOT, "/mnt/c/Repo/docs/", "C:\\Repo\\docs\\guide.md"),
        (_DOC_ROOT, "/c/Repo/docs", "C:/Repo/docs/guide.md"),
        ("\\\\nas\\s\\r", "//nas/s/r/docs", "\\\\nas\\s\\r\\docs\\guide.md"),
    ],
)
def test_query_documents_filter_finds_the_recorded_root_spelling(
    root: str, path_filter: str, stored: str
) -> None:
    store = _DocumentStore(root=root)

    StructureGraphWriter(neo4j=store).query_documents("proj", path_filter=path_filter)

    [prefixes] = store.prefixes()
    assert any(stored.startswith(prefix) for prefix in prefixes)
    assert any("docs/readme.md".startswith(prefix) for prefix in prefixes)
    assert not any("C:\\Repo\\other\\x.md".startswith(prefix) for prefix in prefixes)


@pytest.mark.parametrize(
    ("root", "expected"), [("", ["docs"]), ("/srv/repo", ["docs", "/srv/repo/docs"])]
)
def test_query_documents_relative_filter_joins_only_a_recorded_root(
    root: str, expected: list[str]
) -> None:
    store = _DocumentStore(root=root)

    StructureGraphWriter(neo4j=store).query_documents("proj", path_filter="docs")

    assert store.prefixes() == [expected]


def test_query_documents_posix_absolute_filter_under_root_has_no_backslash_form() -> None:
    store = _DocumentStore(root="/srv/repo")

    StructureGraphWriter(neo4j=store).query_documents(
        "proj", path_filter="/srv/repo/docs"
    )

    assert store.prefixes() == [["docs", "/srv/repo/docs"]]


@pytest.mark.parametrize(
    "path_filter",
    [
        "C:\\Repo",
        "C:\\Repo\\",
        "C:/Repo",
        "C:/Repo/",
        "c:\\repo",
        ".",
        "./",
    ],
)
def test_query_documents_root_filter_adds_no_path_condition(path_filter: str) -> None:
    store = _DocumentStore(root=_DOC_ROOT)

    StructureGraphWriter(neo4j=store).query_documents("proj", path_filter=path_filter)

    assert store.prefixes() == []
    queries = store.document_queries()
    assert len(queries) == 1
    assert "STARTS WITH" not in queries[0]


def test_query_documents_sibling_of_root_is_not_the_root() -> None:
    store = _DocumentStore(root=_DOC_ROOT)

    StructureGraphWriter(neo4j=store).query_documents("proj", path_filter="C:/Repo2")

    assert store.prefixes() == [["C:/Repo2", "C:\\Repo2"]]


# ---------------------------------------------------------------------------
# Structure reads keep both ends of a relationship inside the project
# ---------------------------------------------------------------------------


class _QueryRecordingStore:
    """Records the Cypher of each read; every read comes back empty."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((" ".join(query.split()), dict(params or {})))
        return []


@pytest.mark.parametrize("path_filter", ["", "src/"])
def test_query_files_lists_documents_but_not_document_ingest_rows(path_filter: str) -> None:
    store = _QueryRecordingStore()

    GraphStructureReads(store).query_files("proj", path_filter)

    query = store.calls[-1][0]
    assert "n.structure_role IN ['file', 'entrypoint', 'config', 'test', 'document']" in query
    assert (
        "AND NOT (n.structure_role = 'document' AND coalesce(n.source, '') = 'document-ingest')"
        in query
    )


def test_query_imports_scopes_the_far_end_to_the_project() -> None:
    store = _QueryRecordingStore()

    GraphStructureReads(store).query_imports("proj", "src/a.py")

    outgoing, incoming = store.calls
    assert (
        "MATCH (a:Entity {structure_project: $p, structure_path: $f})"
        "-[:IMPORTS]->(b:Entity {structure_project: $p})"
    ) in outgoing[0]
    assert (
        "MATCH (a:Entity {structure_project: $p})"
        "-[:IMPORTS]->(b:Entity {structure_project: $p, structure_path: $f})"
    ) in incoming[0]
    assert outgoing[1] == {"p": "proj", "f": "src/a.py"}
    assert incoming[1] == {"p": "proj", "f": "src/a.py"}


@pytest.mark.parametrize("file_path", ["", "src/a.py"])
def test_query_tests_scopes_the_test_node_to_the_project(file_path: str) -> None:
    store = _QueryRecordingStore()

    GraphStructureReads(store).query_tests("proj", file_path)

    query = store.calls[-1][0]
    assert "(t:Entity {structure_project: $p})-[:TESTS]->(s:Entity {structure_project: $p" in query


def test_blast_radius_tests_statement_scopes_the_test_node_to_the_project() -> None:
    store = _QueryRecordingStore()

    GraphStructureReads(store).query_blast_radius("proj", ["src/a.py"])

    assert any(
        "(t:Entity {structure_project: $p})-[:TESTS]->"
        "(s:Entity {structure_project: $p, structure_path: src_path})" in query
        for query, _params in store.calls
    )
