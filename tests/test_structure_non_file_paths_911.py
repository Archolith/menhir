"""#911: blast_radius / affected_tests must not report a false all-clear.

(a) a node at the path is not proof of an indexed FILE: directories, `.`, endpoints and symbols
    have nodes at `structure_path` too;
(b) a file whose imports were never read has no IMPORTS edges, so an empty radius proves nothing.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from menhir.domain.structure_paths import STRUCTURE_FILE_ROLES, is_file_role, normalize_query_path
from menhir.infrastructure.project_scanner import FileEntry, ProjectScanner, _classify_file_role
from menhir.infrastructure.structure_queries import StructureGraphWriter
from tests.mcp.error_contract import error_of, text_of
from tests.test_query_structure_tool import _backend, _blast, _make_tool, _projects
from tests.test_structure_query_paths import _RecordingNeo4j

pytestmark = [pytest.mark.unit]


class _StampedNeo4j(_RecordingNeo4j):
    """The recording fake, with a per-path `structure_import_status` stamp."""

    def __init__(self, *, stamps: dict[str, Any] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.stamps = stamps or {}

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        rows = super().execute(query, params)
        if "RETURN DISTINCT n.structure_path AS path" in query:
            return [{**r, "import_status": self.stamps.get(r["path"], "read")} for r in rows]
        return rows


NON_FILES = {
    "src/x": "directory",
    ".": "project",
    "endpoint:x": "endpoint",
    "dep:x": "dependency",
    "a.py::Foo": "symbol",
}


def _writer(**kwargs: Any) -> tuple[StructureGraphWriter, _StampedNeo4j]:
    neo4j = _StampedNeo4j(**kwargs)
    return StructureGraphWriter(neo4j=neo4j), neo4j


# --- the allow-list ---------------------------------------------------------


def test_allow_list_is_what_the_scanner_classifies() -> None:
    produced = {
        _classify_file_role(p)
        for p in ("src/a.py", "main.py", "pyproject.toml", "tests/test_a.py", ".agent/README.md")
    }
    assert produced <= STRUCTURE_FILE_ROLES
    assert STRUCTURE_FILE_ROLES == {"file", "entrypoint", "config", "test", "document"}
    assert not is_file_role(None) and not is_file_role("directory") and not is_file_role("")


# --- reads: classification --------------------------------------------------


@pytest.mark.parametrize(("path", "role"), list(NON_FILES.items()))
def test_non_file_node_is_not_indexed_and_not_unindexed(path: str, role: str) -> None:
    writer, _ = _writer(indexed=frozenset({path}), roles={path: role})
    result = writer.query_blast_radius("proj", [path])
    assert result["non_file_paths"] == [path]
    assert result["non_file_kinds"] == {path: role}
    assert result["unindexed_paths"] == []  # "never scanned" would be false for a directory


def test_trailing_slash_directory_normalizes_to_the_directory_node() -> None:
    assert normalize_query_path("src/x/", "") == "src/x"
    writer, _ = _writer(indexed=frozenset({"src/x"}), roles={"src/x": "directory"})
    assert writer.query_blast_radius("proj", ["src/x/"])["non_file_paths"] == ["src/x"]


def test_null_role_node_is_not_a_file() -> None:
    writer, _ = _writer(roles={"src/a.py": None})
    result = writer.query_blast_radius("proj", ["src/a.py"])
    assert result["non_file_paths"] == ["src/a.py"]
    assert result["unindexed_paths"] == []


def test_ghost_path_stays_unindexed_and_file_stays_clean() -> None:
    writer, _ = _writer()
    result = writer.query_blast_radius("proj", ["src/a.py", "ghost.py"])
    assert result["unindexed_paths"] == ["ghost.py"]
    assert result["non_file_paths"] == []
    assert result["imports_unread_paths"] == []


def test_mixed_request_reports_both_files_and_non_files() -> None:
    writer, _ = _writer(indexed=frozenset({"src/a.py", "src/x"}), roles={"src/x": "directory"})
    result = writer.query_blast_radius("proj", ["src/a.py", "src/x"])
    assert result["non_file_paths"] == ["src/x"]


@pytest.mark.parametrize(
    ("stamp", "listed"),
    [("failed", True), ("partial", True), ("unsupported", True), (None, True), ("read", False)],
)
def test_imports_unread_is_a_diagnostic_of_the_files_own_status(stamp: Any, listed: bool) -> None:
    writer, _ = _writer(stamps={"src/a.py": stamp})
    result = writer.query_blast_radius("proj", ["src/a.py"])
    assert (result["imports_unread_paths"] == ["src/a.py"]) is listed


def test_which_paths_indexed_is_the_file_role_subset() -> None:
    writer, _ = _writer(indexed=frozenset({"src/a.py", "src/x"}), roles={"src/x": "directory"})
    assert writer.which_paths_indexed("proj", ["src/a.py", "src/x", "ghost.py"]) == {"src/a.py"}


# --- affected_tests ---------------------------------------------------------


@pytest.mark.parametrize("path", ["src/x", "a.py::Foo", "."])
def test_affected_tests_with_a_non_file_path_never_reaches_bare_pytest(path: str) -> None:
    role = NON_FILES[path]
    writer, _ = _writer(indexed=frozenset({path}), roles={path: role})
    result = writer.query_affected_tests("proj", [path])
    assert result["non_file_paths"] == [path]
    assert result["test_command"] == "" and result["test_commands"] == []

    from menhir.mcp.tools.recall.query_structure import _format_affected_tests

    with pytest.raises(Exception) as exc:
        _format_affected_tests(result)
    assert "pytest" not in str(exc.value)
    assert "take file paths" in str(exc.value)


# --- MCP formatter ----------------------------------------------------------


def _blast_text(data: dict[str, Any], path: str = "a.py", query_type: str = "blast_radius") -> Any:
    tool = _make_tool(_backend(_projects(), data))
    return asyncio.run(tool.execute(query_type=query_type, project="p1", path=path))


@pytest.mark.parametrize(("path", "kind"), [(p, k) for p, k in NON_FILES.items()])
def test_blast_radius_refuses_a_non_file_path(path: str, kind: str) -> None:
    raw = _blast_text(_blast(non_file_paths=[path], non_file_kinds={path: kind}), path)
    error_of(raw, code="invalid_argument")
    out = text_of(raw)
    assert path in out and kind in out and "take file paths" in out
    assert "Total impact" not in out and "fully indexed" not in out and "pytest" not in out


def test_mixed_file_and_directory_request_is_refused_wholesale() -> None:
    data = _blast(changed=["a.py", "src/x"], non_file_paths=["src/x"], non_file_kinds={"src/x": "directory"})
    raw = _blast_text(data, "a.py,src/x")
    error_of(raw, code="invalid_argument")
    out = text_of(raw)
    assert "src/x" in out and "Total impact" not in out


def test_affected_tests_formatter_refuses_a_non_file_path() -> None:
    data = {
        "changed_files": ["src/x"], "test_files": [], "test_command": "", "test_commands": [],
        "unindexed_paths": [], "non_file_paths": ["src/x"], "non_file_kinds": {"src/x": "directory"},
        "coverage": {"known": True},
    }
    raw = _blast_text(data, "src/x", "affected_tests")
    error_of(raw, code="invalid_argument")
    out = text_of(raw)
    assert "directory" in out and "pytest" not in out and "full test suite" not in out


def test_markdown_document_is_a_qualifier_not_a_refusal() -> None:
    data = _blast(changed=["README.md"], imports_incomplete_paths=["README.md"],
                  imports_incomplete_reasons={"README.md": "document: imports are not extracted for documents"})
    out = text_of(_blast_text(data, "README.md"))
    assert "Blast radius for p1" in out
    assert "README.md: document" in out
    assert "fully indexed" not in out


def test_typescript_file_with_incomplete_group_is_not_fully_indexed() -> None:
    data = _blast(changed=["web/a.ts"], imports_incomplete_paths=["web/a.ts"],
                  imports_incomplete_reasons={"web/a.ts": "js/ts: 4 of 4 files not fully read"})
    out = text_of(_blast_text(data, "web/a.ts"))
    assert "not evidence of absence" in out
    assert "fully indexed" not in out


def test_normal_indexed_python_file_still_asserts_full_index() -> None:
    out = text_of(_blast_text(_blast(imports_incomplete_paths=[], imports_unread_paths=[])))
    assert "(no dependents found within supported static import analysis)" in out


def test_older_server_without_the_new_fields_keeps_old_output() -> None:
    assert "(no dependents found within supported static import analysis)" in text_of(_blast_text(_blast()))


# --- scanner stamp ----------------------------------------------------------


def _scan(root: Any) -> dict[str, FileEntry]:
    return {f.rel_path: f for f in ProjectScanner().scan(root).files}


def test_scanner_stamps_import_status(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("import os\n")
    (tmp_path / "pkg" / "b.ts").write_text("import { x } from './c';\n")
    (tmp_path / "pkg" / "c.ts").write_text("export const x = 1;\n")
    (tmp_path / "pkg" / "q.sql").write_text("select 1;\n")
    (tmp_path / "pkg" / "notes.md").write_text("# notes\n")

    import menhir.infrastructure.polyglot_treesitter as pt

    monkeypatch.setattr(pt, "_TS_AVAILABLE", False)
    files = _scan(tmp_path)
    assert files["pkg/a.py"].import_status == "read"
    assert files["pkg/b.ts"].import_status == "unsupported"  # no tree-sitter: never parsed
    for name in ("pkg/q.sql", "pkg/notes.md"):  # eligible or not, never read when present
        if name in files:
            assert files[name].import_status == "unsupported"

    monkeypatch.setattr(pt, "_TS_AVAILABLE", None)
    if pt.is_treesitter_available():
        files = _scan(tmp_path)
        assert files["pkg/b.ts"].import_status == "read"
