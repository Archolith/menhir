"""#911 import coverage: an empty blast radius proves nothing unless every file that could IMPORT
the target had its imports read.

The radius walks INCOMING imports, so the target's own import status is not the question; the
project's per-language-group coverage (written at scan time) is. Unknown fails closed.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from menhir.infrastructure.graph_structure_reads import GraphStructureReads
from menhir.infrastructure.polyglot_treesitter import import_group_for_path
from menhir.infrastructure.project_scanner import (
    FileEntry,
    ProjectScanner,
    _python_imports,
    _python_imports_by_line,
    import_coverage,
)
from menhir.infrastructure.structure_queries import StructureGraphWriter
from tests.mcp.error_contract import text_of
from tests.test_query_structure_tool import _backend, _blast, _make_tool, _projects
from tests.test_structure_query_paths import _RecordingNeo4j
from tests.test_structure_queries import RecordingNeo4j, _make_scan

pytestmark = [pytest.mark.unit]

_UNSET = object()
_STATIC_OK = "(no dependents found within supported static import analysis)"


class _CoverageNeo4j(_RecordingNeo4j):
    """Recording fake whose project node carries a stored import-coverage property."""

    def __init__(self, *, import_cov: Any = _UNSET, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.import_cov = import_cov

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if "n.files_indexed    AS indexed" in query:
            self.calls.append((query, dict(params or {})))
            row: dict[str, Any] = {"discovered": 10, "eligible": 10, "indexed": 10, "partial": False}
            if self.import_cov is not _UNSET:
                row["import_coverage"] = (
                    json.dumps(self.import_cov) if isinstance(self.import_cov, dict) else self.import_cov
                )
            return [row]
        return super().execute(query, params)


def _radius(paths: list[str], **kwargs: Any) -> dict[str, Any]:
    neo4j = _CoverageNeo4j(**kwargs)
    return StructureGraphWriter(neo4j=neo4j).query_blast_radius("proj", paths)


def _format(data: dict[str, Any], path: str, query_type: str = "blast_radius") -> str:
    tool = _make_tool(_backend(_projects(), data))
    return text_of(asyncio.run(tool.execute(query_type=query_type, project="p1", path=path)))


# (a) readable target, unreadable importer elsewhere in its group ------------


def test_readable_target_with_an_unreadable_importer_is_caveated() -> None:
    radius = _radius(["src/a.py"], import_cov={"python": {"files": 3, "incomplete": 1}})
    assert radius["imports_unread_paths"] == []  # the target itself was read ...
    assert radius["imports_incomplete_paths"] == ["src/a.py"]  # ... its importers were not
    assert radius["imports_incomplete_reasons"] == {"src/a.py": "python: 1 of 3 files not fully read"}

    out = _format(radius, "src/a.py")
    assert "python: 1 of 3 files not fully read" in out
    assert "fully indexed" not in out
    assert "not evidence of absence" in out


def test_complete_python_group_keeps_the_full_index_claim() -> None:
    radius = _radius(["src/a.py"], import_cov={"python": {"files": 3, "incomplete": 0}})
    assert radius["imports_incomplete_paths"] == []
    assert _STATIC_OK in _format(radius, "src/a.py")


# (b) mixed-language project, only js/ts incomplete --------------------------

_MIXED = {"python": {"files": 5, "incomplete": 0}, "js/ts": {"files": 4, "incomplete": 2}}


def test_python_request_stays_clean_when_only_typescript_is_incomplete() -> None:
    radius = _radius(["src/a.py"], import_cov=_MIXED)
    assert radius["imports_incomplete_paths"] == []
    assert _STATIC_OK in _format(radius, "src/a.py")


def test_typescript_request_is_caveated_when_its_group_is_incomplete() -> None:
    radius = _radius(["web/a.ts"], indexed=frozenset({"web/a.ts"}), import_cov=_MIXED)
    assert radius["imports_incomplete_reasons"] == {"web/a.ts": "js/ts: 2 of 4 files not fully read"}
    out = _format(radius, "web/a.ts")
    assert "web/a.ts: js/ts: 2 of 4" in out and "fully indexed" not in out


def test_group_absent_from_coverage_is_incomplete() -> None:
    radius = _radius(["web/a.ts"], indexed=frozenset({"web/a.ts"}),
                     import_cov={"python": {"files": 1, "incomplete": 0}})
    assert radius["imports_incomplete_paths"] == ["web/a.ts"]


# (c) multi-file request: one has dependents, one is incomplete --------------


def test_found_dependents_do_not_hide_another_files_missing_coverage() -> None:
    data = _blast(
        changed=["a.py", "web/b.ts"], directly_affected=["c.py"],
        imports_incomplete_paths=["web/b.ts"],
        imports_incomplete_reasons={"web/b.ts": "js/ts: 1 of 2 files not fully read"},
    )
    out = _format(data, "a.py,web/b.ts")
    assert "Directly affected (1)" in out and "<- c.py" in out
    assert "? web/b.ts: js/ts: 1 of 2 files not fully read" in out
    assert "? a.py" not in out  # the caveat names only the incomplete path


# (d) affected_tests ---------------------------------------------------------


def test_affected_tests_carries_incomplete_coverage_through() -> None:
    neo4j = _CoverageNeo4j(import_cov={"python": {"files": 3, "incomplete": 1}})
    result = StructureGraphWriter(neo4j=neo4j).query_affected_tests("proj", ["src/a.py"])
    assert result["imports_incomplete_paths"] == ["src/a.py"]
    assert result["imports_incomplete_reasons"]["src/a.py"].startswith("python: 1 of 3")


def _tests_data(test_files: list[str], **extra: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "changed_files": ["a.py"], "affected_source_files": [], "test_files": test_files,
        "test_command": "pytest tests/test_a.py" if test_files else "pytest",
        "test_commands": ["pytest tests/test_a.py"] if test_files else [],
        "unindexed_paths": [], "non_file_paths": [], "coverage": {"known": True},
        "imports_incomplete_paths": ["a.py"],
        "imports_incomplete_reasons": {"a.py": "python: 2 of 9 files not fully read"},
    }
    data.update(extra)
    return data


def test_non_empty_selection_with_incomplete_coverage_warns() -> None:
    out = _format(_tests_data(["tests/test_a.py"]), "a.py", "affected_tests")
    assert "tests/test_a.py" in out
    assert "WARNING: this list may miss tests" in out
    assert "a.py: python: 2 of 9 files not fully read" in out
    assert "full test suite" in out


def test_empty_selection_with_incomplete_coverage_never_says_fully_indexed() -> None:
    out = _format(_tests_data([]), "a.py", "affected_tests")
    assert "fully indexed" not in out
    assert "not evidence of absence" in out


def test_complete_selection_has_no_warning() -> None:
    out = _format(_tests_data(["tests/test_a.py"], imports_incomplete_paths=[]), "a.py", "affected_tests")
    assert "WARNING" not in out


# (e) parse errors are partial, not read -------------------------------------


def test_python_syntax_error_is_partial_and_keeps_its_edges(tmp_path: Any) -> None:
    bad = "import os\nfrom pkg import good\ndef broken(:\n"
    assert _python_imports(bad) == _python_imports_by_line(bad)  # same edges as before

    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "good.py").write_text("X = 1\n")
    (tmp_path / "pkg" / "bad.py").write_text(bad)
    files = ProjectScanner().scan(tmp_path).files
    by_path = {f.rel_path: f for f in files}
    assert by_path["pkg/bad.py"].import_status == "partial"
    assert by_path["pkg/good.py"].import_status == "read"
    assert import_coverage(files)["python"] == {"files": 3, "incomplete": 1}


def test_treesitter_error_tree_is_partial(tmp_path: Any) -> None:
    import menhir.infrastructure.polyglot_treesitter as pt

    if not pt.is_treesitter_available():
        pytest.skip("tree-sitter not installed")
    (tmp_path / "c.ts").write_text("export const x = 1;\n")
    (tmp_path / "b.ts").write_text("import { x } from './c';\nconst = ;;; {{\n")
    states: dict[str, str] = {}
    pt.extract_polyglot_imports(
        tmp_path, [FileEntry("b.ts"), FileEntry("c.ts")], lambda p: p.read_text(), states=states
    )
    assert states == {"b.ts": "partial", "c.ts": "read"}


# (f) legacy project: no coverage property -----------------------------------


@pytest.mark.parametrize("stored", [_UNSET, None, "not json", json.dumps({"python": {"files": 1}})])
def test_unknown_coverage_fails_closed(stored: Any) -> None:
    radius = _radius(["src/a.py"], import_cov=stored)
    assert radius["coverage"]["import_coverage"] is None
    assert radius["imports_incomplete_reasons"] == {
        "src/a.py": "no import coverage recorded (indexed before this was tracked)"
    }
    assert "fully indexed" not in _format(radius, "src/a.py")


def test_get_project_coverage_parses_the_stored_json() -> None:
    cov = GraphStructureReads(_CoverageNeo4j(import_cov=_MIXED)).get_project_coverage("proj")
    assert cov["import_coverage"] == _MIXED


# (g) the scan write records per-group counts --------------------------------


def test_project_completion_write_receives_coverage_json() -> None:
    scan = _make_scan(files=[
        FileEntry(rel_path="src/main.py", role="entrypoint", import_status="read"),
        FileEntry(rel_path="src/service.py", role="file", import_status="partial"),
        FileEntry(rel_path="tests/test_service.py", role="test", import_status="read"),
        FileEntry(rel_path="web/a.ts", role="file", import_status="unsupported"),
        FileEntry(rel_path="App.cs", role="file", import_status="unsupported"),
        FileEntry(rel_path=".agent/README.md", role="document", import_status="unsupported"),
    ])
    neo4j = RecordingNeo4j()
    StructureGraphWriter(neo4j=neo4j).write_project(scan, session_id="s1", user_id="u1")

    completion = [p for q, p in neo4j.calls if "p.structure_import_coverage = $import_coverage" in q]
    assert len(completion) == 1
    assert json.loads(completion[0]["import_coverage"]) == {
        "js/ts": {"files": 1, "incomplete": 1},
        "python": {"files": 3, "incomplete": 1},
        "unsupported:.cs": {"files": 1, "incomplete": 1},
    }
    file_rows = [
        row for q, p in neo4j.calls if "MERGE (n:Entity" in q
        for row in p.get("rows", []) if "structure_import_status" in row
    ]
    assert {r["structure_path"]: r["structure_import_status"] for r in file_rows}["src/service.py"] == "partial"


# (h) unsupported extension ---------------------------------------------------


def test_unsupported_extension_is_its_own_always_incomplete_group() -> None:
    assert import_group_for_path("src/App.cs") == "unsupported:.cs"
    assert import_group_for_path("web/a.tsx") == "js/ts"
    assert import_group_for_path("A.java") == import_group_for_path("B.kt") == "jvm"
    assert import_group_for_path("vendor/x.min.js") == "js/ts"  # minified stays in its group
    assert import_coverage([FileEntry("src/App.cs")]) == {"unsupported:.cs": {"files": 1, "incomplete": 1}}

    radius = _radius(
        ["src/App.cs"], indexed=frozenset({"src/App.cs"}),
        import_cov={"unsupported:.cs": {"files": 1, "incomplete": 0}},  # even if it claimed clean
    )
    assert radius["imports_incomplete_reasons"] == {"src/App.cs": "no import extractor for .cs"}


def test_document_role_target_is_always_incomplete() -> None:
    radius = _radius(["README.md"], indexed=frozenset({"README.md"}), roles={"README.md": "document"},
                     import_cov={"unsupported:.md": {"files": 0, "incomplete": 0}})
    assert radius["imports_incomplete_reasons"]["README.md"].startswith("document")


# cross-group importers whose imports are never extracted ----------------------


def test_vue_components_caveat_a_typescript_target() -> None:
    cov = {"js/ts": {"files": 4, "incomplete": 0}, "unsupported:.vue": {"files": 12, "incomplete": 12}}
    radius = _radius(["web/a.ts"], indexed=frozenset({"web/a.ts"}), import_cov=cov)
    assert radius["imports_incomplete_reasons"] == {
        "web/a.ts": "js/ts: 12 .vue files that may import it are not read"
    }
    out = _format(radius, "web/a.ts")
    assert ".vue files that may import it" in out and "fully indexed" not in out


def test_typescript_target_without_component_files_stays_clean() -> None:
    cov = {"js/ts": {"files": 4, "incomplete": 0}, "python": {"files": 2, "incomplete": 0}}
    radius = _radius(["web/a.ts"], indexed=frozenset({"web/a.ts"}), import_cov=cov)
    assert radius["imports_incomplete_paths"] == []
    assert _STATIC_OK in _format(radius, "web/a.ts")


def test_notebooks_caveat_a_python_target() -> None:
    cov = {"python": {"files": 3, "incomplete": 0}, "unsupported:.ipynb": {"files": 2, "incomplete": 2}}
    radius = _radius(["src/a.py"], import_cov=cov)
    assert radius["imports_incomplete_reasons"] == {
        "src/a.py": "python: 2 .ipynb files that may import it are not read"
    }


def test_own_and_cross_group_reasons_are_joined() -> None:
    cov = {"js/ts": {"files": 4, "incomplete": 1}, "unsupported:.svelte": {"files": 3, "incomplete": 3}}
    radius = _radius(["web/a.ts"], indexed=frozenset({"web/a.ts"}), import_cov=cov)
    assert radius["imports_incomplete_reasons"]["web/a.ts"] == (
        "js/ts: 1 of 4 files not fully read; js/ts: 3 .svelte files that may import it are not read"
    )


def test_go_target_is_unaffected_by_vue_files() -> None:
    cov = {"go": {"files": 5, "incomplete": 0}, "unsupported:.vue": {"files": 12, "incomplete": 12}}
    radius = _radius(["cmd/main.go"], indexed=frozenset({"cmd/main.go"}), import_cov=cov)
    assert radius["imports_incomplete_paths"] == []


# minified bundles stay in their language group (fail closed) ----------------


def test_minified_bundle_counts_as_incomplete_in_its_language_group() -> None:
    files = [
        FileEntry("web/a.js", import_status="read"),
        FileEntry("web/b.ts", import_status="read"),
        FileEntry("vendor/x.min.js"),  # lang_for_path rejects it; status stays unsupported
    ]
    cov = import_coverage(files)
    assert cov == {"js/ts": {"files": 3, "incomplete": 1}}
    assert not any(g.startswith("unsupported:") for g in cov)

    radius = _radius(["web/a.js"], indexed=frozenset({"web/a.js"}), import_cov=cov)
    assert radius["imports_incomplete_reasons"] == {"web/a.js": "js/ts: 1 of 3 files not fully read"}
    out = _format(radius, "web/a.js")
    assert "web/a.js: js/ts: 1 of 3 files not fully read" in out
    assert _STATIC_OK not in out and "fully indexed" not in out


# a non-empty selection from a partial index warns ----------------------------


def test_non_empty_selection_from_partial_index_warns() -> None:
    data = _tests_data(
        ["tests/test_a.py"], imports_incomplete_paths=[], imports_incomplete_reasons={},
        coverage={"known": True, "partial_index": True, "files_indexed": 40, "files_eligible": 100},
    )
    out = _format(data, "a.py", "affected_tests")
    assert "tests/test_a.py" in out
    assert "WARNING: this list may miss tests." in out
    assert "only partially indexed (40/100 files)" in out
    assert "also run the full test suite" in out


def test_partial_index_and_incomplete_imports_share_one_warning() -> None:
    data = _tests_data(
        ["tests/test_a.py"],
        coverage={"known": True, "partial_index": True, "files_indexed": 40, "files_eligible": 100},
    )
    out = _format(data, "a.py", "affected_tests")
    assert out.count("WARNING") == 1
    assert "only partially indexed (40/100 files)" in out
    assert "a.py: python: 2 of 9 files not fully read" in out


def test_full_index_with_complete_imports_has_no_warning() -> None:
    data = _tests_data(
        ["tests/test_a.py"], imports_incomplete_paths=[], imports_incomplete_reasons={},
        coverage={"known": True, "partial_index": False, "files_indexed": 10, "files_eligible": 10},
    )
    out = _format(data, "a.py", "affected_tests")
    assert "WARNING" not in out and "partially indexed" not in out


def test_empty_selection_names_static_analysis_not_full_index() -> None:
    data = _tests_data([], imports_incomplete_paths=[], imports_incomplete_reasons={},
                       coverage={"known": True, "partial_index": False})
    out = _format(data, "a.py", "affected_tests")
    assert _STATIC_OK in out and "fully indexed" not in out
