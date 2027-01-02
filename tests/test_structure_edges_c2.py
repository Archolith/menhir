"""#681 / #680: import and test linking, stack-matched test commands, stale derived edges.

Each #681 case gets its own on-disk fixture scanned by the production scanner. The #680 prune is
checked here for the statements it emits; `test_structure_edges_c2_online.py` checks what it
deletes against a real Neo4j.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.project_scanner import (
    SCANNER_SCHEMA_VERSION,
    FileEntry,
    ImportEdge,
    ProjectScanner,
    ProjectScanResult,
    SymbolEntry,
    _detect_test_edges,
)
from menhir.infrastructure.structure_queries import (
    StructureGraphWriter,
    _command_for,
    _suite_command,
    _test_selection,
)


def _write(root: Path, rel: str, content: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content), encoding="utf-8")


def _edges(result) -> set[tuple[str, str]]:
    return {(e.source_path, e.target_path) for e in result.imports}


def _tests(result) -> set[tuple[str, str]]:
    return {(e.test_path, e.source_path) for e in result.test_edges}


# --- #681: ast import parsing ---------------------------------------------------------------


def test_relative_imports_resolve_against_the_importing_package(tmp_path: Path) -> None:
    _write(tmp_path, "pyproject.toml", "[project]\nname='p'\n")
    _write(tmp_path, "src/pkg/__init__.py")
    _write(tmp_path, "src/pkg/a.py", "from . import b\nfrom .c import thing\nfrom ..top import x\n")
    _write(tmp_path, "src/pkg/b.py")
    _write(tmp_path, "src/pkg/c.py", "thing = 1\n")
    _write(tmp_path, "src/top.py", "x = 1\n")

    edges = _edges(ProjectScanner().scan(tmp_path))

    assert ("src/pkg/a.py", "src/pkg/b.py") in edges
    assert ("src/pkg/a.py", "src/pkg/c.py") in edges
    assert ("src/pkg/a.py", "src/top.py") in edges


def test_from_package_import_submodule_links_the_submodule(tmp_path: Path) -> None:
    _write(tmp_path, "pyproject.toml", "[project]\nname='p'\n")
    _write(tmp_path, "src/pkg/__init__.py", "VERSION = 1\n")
    _write(tmp_path, "src/pkg/sub.py")
    _write(tmp_path, "src/app.py", "from pkg import sub\n")
    _write(tmp_path, "src/other.py", "from pkg import VERSION\n")

    edges = _edges(ProjectScanner().scan(tmp_path))

    assert ("src/app.py", "src/pkg/sub.py") in edges
    # Importing a submodule runs the package __init__ first, so both are dependencies.
    assert ("src/app.py", "src/pkg/__init__.py") in edges
    # A name that is not a module still links to the package that defines it.
    assert ("src/other.py", "src/pkg/__init__.py") in edges


def test_every_name_in_a_multi_import_is_linked(tmp_path: Path) -> None:
    _write(tmp_path, "pyproject.toml", "[project]\nname='p'\n")
    _write(tmp_path, "a.py")
    _write(tmp_path, "b.py")
    _write(
        tmp_path,
        "main_mod.py",
        "import a, b\n\nfrom a import (\n    x,\n    y,\n)\n",
    )

    edges = _edges(ProjectScanner().scan(tmp_path))

    assert {("main_mod.py", "a.py"), ("main_mod.py", "b.py")} <= edges


def test_a_file_ast_cannot_parse_still_contributes_its_imports(tmp_path: Path) -> None:
    _write(tmp_path, "pyproject.toml", "[project]\nname='p'\n")
    _write(tmp_path, "db.py")
    _write(tmp_path, "broken.py", "from db import connect\nprint 'python 2'\n")

    edges = _edges(ProjectScanner().scan(tmp_path))

    assert ("broken.py", "db.py") in edges


# --- #681: stack per directory --------------------------------------------------------------


def test_a_monorepo_without_a_root_signal_still_links_python(tmp_path: Path) -> None:
    """The old scanner decided the stack once at the root: no root pyproject, no imports."""
    _write(tmp_path, "services/api/pyproject.toml", "[project]\nname='api'\n")
    _write(tmp_path, "services/api/src/api/__init__.py")
    _write(tmp_path, "services/api/src/api/db.py", "def connect():\n    pass\n")
    _write(
        tmp_path,
        "services/api/src/api/handlers.py",
        "from api.db import connect\n\ndef handle():\n    connect()\n",
    )
    _write(tmp_path, "services/api/tests/test_handlers.py", "from api.handlers import handle\n")
    _write(tmp_path, "web/package.json", json.dumps({"devDependencies": {"vitest": "1"}}))
    _write(tmp_path, "web/src/app.test.ts", "")

    result = ProjectScanner().scan(tmp_path)
    by_path = {f.rel_path: f for f in result.files}

    assert result.stack == "unknown"  # the root-level summary keeps its meaning
    assert ("services/api/src/api/handlers.py", "services/api/src/api/db.py") in _edges(result)
    assert (
        "services/api/tests/test_handlers.py",
        "services/api/src/api/handlers.py",
    ) in _edges(result)
    # Call edges no longer need a root-level python signal either.
    assert any("handlers.py" in c.caller_path and "db.py" in c.callee_path for c in result.call_edges)
    assert by_path["services/api/tests/test_handlers.py"].stack_root == "services/api"
    assert by_path["services/api/tests/test_handlers.py"].test_runner == "pytest"
    assert by_path["web/src/app.test.ts"].stack_root == "web"
    assert by_path["web/src/app.test.ts"].test_runner == "npx vitest run"


def test_a_name_defined_in_two_subprojects_resolves_to_the_importers_own(tmp_path: Path) -> None:
    for svc in ("one", "two"):
        _write(tmp_path, f"{svc}/pyproject.toml", "[project]\nname='x'\n")
        _write(tmp_path, f"{svc}/src/common/__init__.py")
        _write(tmp_path, f"{svc}/src/common/util.py")
        _write(tmp_path, f"{svc}/src/app.py", "from common import util\n")

    edges = _edges(ProjectScanner().scan(tmp_path))

    assert ("one/src/app.py", "one/src/common/util.py") in edges
    assert ("two/src/app.py", "two/src/common/util.py") in edges
    assert ("one/src/app.py", "two/src/common/util.py") not in edges


# --- #681: test links ------------------------------------------------------------------------


def test_duplicate_basenames_pick_the_source_the_test_imports() -> None:
    files = [
        FileEntry("a/utils.py"),
        FileEntry("b/utils.py"),
        FileEntry("tests/test_utils.py", role="test"),
    ]
    imports = [ImportEdge("tests/test_utils.py", "b/utils.py")]

    assert {(e.test_path, e.source_path) for e in _detect_test_edges(files, imports)} == {
        ("tests/test_utils.py", "b/utils.py")
    }


def test_duplicate_basenames_pick_the_mirroring_directory() -> None:
    files = [
        FileEntry("src/pkg/api/models.py"),
        FileEntry("src/pkg/db/models.py"),
        FileEntry("tests/db/test_models.py", role="test"),
    ]

    assert {(e.test_path, e.source_path) for e in _detect_test_edges(files)} == {
        ("tests/db/test_models.py", "src/pkg/db/models.py")
    }


# --- #681: query side ------------------------------------------------------------------------


class _ScriptedNeo4j:
    """Returns canned rows by a substring of the query; records every call."""

    def __init__(self, script: list[tuple[str, list[dict[str, Any]]]]) -> None:
        self.script = script
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any):
        self.calls.append((query, params or {}))
        for marker, rows in self.script:
            if marker in query:
                return rows(params or {}) if callable(rows) else rows
        return []


def _import_graph(edges: list[tuple[str, str]], roles: dict[str, str]):
    """Answers the one-hop reverse-import query from (importer, imported) pairs."""

    def hop(params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = []
        for target in params["layer"]:
            importers = [i for i, t in edges if t == target] or [None]
            rows += [
                {
                    "target": target, "target_role": roles.get(target, "file"),
                    "importer_path": i, "importer_role": roles.get(i, "file") if i else None,
                }
                for i in importers
            ]
        return rows

    return hop


def _blast_script(edges, roles, stamped):
    return [
        ("UNWIND $layer", _import_graph(edges, roles)),
        ("structure_test_runner AS runner", stamped),
    ]


def test_grouped_importers_preserve_longer_test_only_walk_and_changed_tests() -> None:
    from menhir.infrastructure.graph_structure_reads import GraphStructureReads

    # The shorter path to test_x runs through production code. Its longer
    # test-only path must survive pruning of the general traversal.
    edges = [(f"helper{i}", "seed") for i in range(64)]
    edges += [(f"other{i}", f"helper{i}") for i in range(64)]
    edges += [("tests/test_x.py", "helper0"), ("tests/test_x.py", "other1"), ("seed", "other2")]
    roles = dict.fromkeys(["helper1", "other1", "tests/test_x.py", "tests/test_y.py"], "test")
    hop = _import_graph(edges, roles)

    def grouped(params):
        groups = {}
        for row in hop(params):
            path = row["importer_path"]
            if path and path not in params["seen"]:
                groups.setdefault((row["target"], row["importer_role"]), []).append(path)
        return [{"target": k, "importer_role": r, "importers": v} for (k, r), v in groups.items()]

    store = _ScriptedNeo4j([("AS importers", grouped), ("UNWIND $layer", hop)])
    args = ("demo", ["seed", "tests/test_y.py"])
    expected = GraphStructureReads(store).query_blast_radius(*args)
    actual = GraphStructureReads(store, group_importers=True).query_blast_radius(*args)
    assert expected == actual
    assert {t["test"] for t in actual["affected_tests"]} == {"tests/test_x.py", "tests/test_y.py"}
    assert sum("AS importers" in q for q, _ in store.calls) == 2


def test_a_test_that_imports_changed_code_is_selected_whatever_its_name() -> None:
    """Live counterexample: tests/test_cli_up.py imports cli/up.py but is not named test_up.py."""
    neo = _ScriptedNeo4j(
        _blast_script(
            [
                ("tests/test_cli_up.py", "src/menhir/cli/up.py"),
                ("tests/helpers.py", "src/menhir/cli/up.py"),
            ],
            {"tests/test_cli_up.py": "test", "tests/helpers.py": "test"},
            [{"path": "tests/test_cli_up.py", "stack_root": ".", "runner": "pytest"}],
        )
    )
    writer = StructureGraphWriter(neo4j=neo)

    radius = writer.query_blast_radius("menhir", ["src/menhir/cli/up.py"])
    result = writer.query_affected_tests("menhir", ["src/menhir/cli/up.py"])

    assert {"test": "tests/test_cli_up.py", "covers": "src/menhir/cli/up.py", "via": "imports"} in (
        radius["affected_tests"]
    )
    # A helper under tests/ is not itself a test to run.
    assert "tests/helpers.py" not in result["test_files"]
    assert result["test_files"] == ["tests/test_cli_up.py"]
    assert result["test_command"] == "pytest tests/test_cli_up.py"


def test_conftest_selects_its_directory() -> None:
    assert _test_selection("tests/conftest.py") == "tests/"
    assert _test_selection("conftest.py") == "./"
    assert _test_selection("tests/unit/test_x.py") == "tests/unit/test_x.py"
    assert _test_selection("tests/fixtures/build.py") is None


def test_commands_match_each_tests_stack_and_run_from_its_root() -> None:
    neo = _ScriptedNeo4j(
        [
            (
                "structure_test_runner AS runner",
                [
                    {"path": "services/api/tests/test_h.py", "stack_root": "services/api", "runner": "pytest"},
                    {"path": "web/src/app.test.ts", "stack_root": "web", "runner": "npx vitest run"},
                ],
            )
        ]
    )
    writer = StructureGraphWriter(neo4j=neo)

    commands = writer._test_commands(
        "mono", ["services/api/tests/test_h.py", "web/src/app.test.ts", "legacy/test_old.py"]
    )

    assert commands == [
        # Unstamped (graph written before v12): falls back by extension, from the repo root.
        "pytest legacy/test_old.py",
        "cd services/api && pytest tests/test_h.py",
        "cd web && npx vitest run src/app.test.ts",
    ]


def test_suite_runners_do_not_take_file_arguments() -> None:
    assert _command_for(".", "cargo test", ["tests/a.rs"]) == "cargo test"
    assert _command_for("svc", "./gradlew test", ["svc/src/test/ATest.java"]) == (
        "cd svc && ./gradlew test"
    )
    assert _command_for(".", "go test", ["pkg/a_test.go", "b_test.go"]) == "go test . ./pkg"


# --- #680: the prune's statements ------------------------------------------------------------


class _Recording:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any):
        self.calls.append((query, params or {}))
        if "count(r)" in query:
            return [{"cnt": 1}]
        if "RETURN count(p) AS updated" in query:
            return [{"updated": 1}]
        return []


def _scan(**overrides: Any) -> ProjectScanResult:
    defaults: dict[str, Any] = {
        "name": "proj",
        "root_path": "/tmp/proj",
        "stack": "python",
        "description": "",
        "files": [
            FileEntry("a.py", file_mtime=1.0),
            FileEntry("b.py", file_mtime=1.0),
            FileEntry("lonely.py", file_mtime=1.0),
            FileEntry("tests/test_a.py", role="test", file_mtime=1.0),
        ],
        "imports": [ImportEdge("a.py", "b.py"), ImportEdge("tests/test_a.py", "a.py")],
        "project_id": "pid-1",
        "files_discovered": 4,
        "files_eligible": 4,
        "files_indexed": 4,
    }
    defaults.update(overrides)
    return ProjectScanResult(**defaults)


def _derived_prunes(neo: _Recording) -> list[tuple[str, dict[str, Any]]]:
    return [(q, p) for q, p in neo.calls if "DELETE r" in q and "$scanned" in q]


def test_every_scanned_file_is_a_prune_source_even_with_no_edges_left() -> None:
    """A file that drops its LAST import has no row in the edge list; it must still be pruned."""
    neo = _Recording()
    StructureGraphWriter(neo4j=neo).write_project(_scan(), "s", "u")

    prunes = _derived_prunes(neo)
    assert prunes
    for _q, params in prunes:
        assert "lonely.py" in params["scanned"]
        assert "edges" not in params


def test_keep_sets_are_per_relationship_type() -> None:
    """tests/test_a.py has a TESTS and an IMPORTS edge to a.py; neither may keep the other alive."""
    neo = _Recording()
    scan = _scan(imports=[ImportEdge("a.py", "b.py")])
    scan.test_edges = []
    from menhir.infrastructure.project_scanner import TestEdge

    scan.test_edges = [TestEdge("tests/test_a.py", "a.py")]
    StructureGraphWriter(neo4j=neo).write_project(scan, "s", "u")

    keeps = {}
    for query, params in _derived_prunes(neo):
        rel = "TESTS" if "[r:TESTS]" in query else "IMPORTS"
        keeps.setdefault(rel, {s["path"]: s["keep"] for s in params["sources"] if s["keep"]})
    assert keeps["TESTS"] == {"tests/test_a.py": ["a.py"]}
    assert keeps["IMPORTS"] == {"a.py": ["b.py"]}


def test_the_prune_is_identity_keyed_and_bounded_to_scanned_targets() -> None:
    neo = _Recording()
    StructureGraphWriter(neo4j=neo).write_project(_scan(), "s", "u")

    prunes = _derived_prunes(neo)
    # Two arms per relationship type, never an OR, never the name alone while an id is known.
    assert len(prunes) == 4
    for query, params in prunes:
        flat = " ".join(query.split())
        assert params["project_id"] == "pid-1"
        assert (
            "a.structure_project_id = $project_id" in flat
            or "a.structure_project_id IS NULL AND a.structure_project = $project" in flat
        )
        # An edge into a file this scan did not see (the cap dropped it) is never a candidate.
        assert "b.structure_path IN $scanned" in flat
        assert "DETACH" not in flat


def test_a_capped_scan_still_prunes_between_scanned_files() -> None:
    neo = _Recording()
    scan = _scan(files_eligible=10)  # partial_index: the cap bound
    assert scan.partial_index
    StructureGraphWriter(neo4j=neo).write_project(scan, "s", "u")

    assert _derived_prunes(neo)


# --- #681: runner follows the file's language, not just the nearest signal ------------------


def test_a_ts_test_under_a_python_root_is_not_a_pytest_file(tmp_path: Path) -> None:
    _write(tmp_path, "pyproject.toml", "[project]\nname='p'\n")
    _write(tmp_path, "tests/test_a.py")
    _write(tmp_path, "ui/widget.test.ts")

    by_path = {f.rel_path: f for f in ProjectScanner().scan(tmp_path).files}

    assert by_path["tests/test_a.py"].test_runner == "pytest"
    # No package.json anywhere: no JS command at all, rather than `npm test` that cannot run.
    assert by_path["ui/widget.test.ts"].test_runner == ""


def test_a_python_test_under_a_js_package_finds_the_python_root(tmp_path: Path) -> None:
    _write(tmp_path, "pyproject.toml", "[project]\nname='p'\n")
    _write(tmp_path, "tools/package.json", json.dumps({"devDependencies": {"jest": "29"}}))
    _write(tmp_path, "tools/test_build.py")
    _write(tmp_path, "tools/build.test.js")

    by_path = {f.rel_path: f for f in ProjectScanner().scan(tmp_path).files}

    assert (by_path["tools/test_build.py"].stack_root, by_path["tools/test_build.py"].test_runner) == (
        ".",
        "pytest",
    )
    assert (by_path["tools/build.test.js"].stack_root, by_path["tools/build.test.js"].test_runner) == (
        "tools",
        "npx jest",
    )


def test_a_package_json_linked_out_of_the_project_is_not_read(tmp_path: Path) -> None:
    import os

    import pytest

    outside = tmp_path / "outside"
    _write(outside, "package.json", json.dumps({"devDependencies": {"vitest": "1"}}))
    project = tmp_path / "proj"
    _write(project, "src/a.test.ts")
    try:
        os.symlink(outside / "package.json", project / "package.json")
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"cannot create symlinks here: {error}")

    by_path = {f.rel_path: f for f in ProjectScanner().scan(project).files}

    assert by_path["src/a.test.ts"].test_runner == "npm test --"


def test_a_sub_project_conftest_runs_from_its_own_root() -> None:
    neo = _ScriptedNeo4j(
        [
            (
                "structure_test_runner AS runner",
                [
                    {"path": "services/api/tests/conftest.py", "stack_root": "services/api", "runner": "pytest"},
                    {"path": "services/api/tests/test_h.py", "stack_root": "services/api", "runner": "pytest"},
                ],
            )
        ]
    )
    commands = StructureGraphWriter(neo4j=neo)._test_commands(
        "mono", ["services/api/tests/", "services/api/tests/test_h.py"]
    )

    assert commands == ["cd services/api && pytest tests/ tests/test_h.py"]


def test_no_selected_tests_suggests_the_changed_files_own_suite() -> None:
    """A TS-only change with no tests: `npx vitest run` from its package, never `pytest`."""
    neo = _ScriptedNeo4j(
        [
            ("UNWIND $layer", _import_graph([], {})),
            (
                "structure_test_runner AS runner",
                [{"path": "web/src/util.ts", "stack_root": "web", "runner": "npx vitest run"}],
            ),
        ]
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests("mono", ["web/src/util.ts"])

    assert result["test_files"] == []
    assert result["test_command"] == (
        "cd web && npx vitest run  # no specific tests found — run full suite"
    )
    assert "pytest" not in result["test_command"]


def test_no_paths_lists_every_stack_roots_suite() -> None:
    neo = _ScriptedNeo4j(
        [
            (
                "RETURN DISTINCT t.structure_stack_root",
                [
                    {"stack_root": ".", "runner": "pytest"},
                    {"stack_root": "web", "runner": "npm test --"},
                    {"stack_root": "svc", "runner": "go test"},
                ],
            )
        ]
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests("mono", [])

    assert result["test_commands"] == ["pytest", "cd svc && go test ./...", "cd web && npm test"]


# --- review findings on PR #695 -------------------------------------------------------------


def test_a_module_named_setup_inside_a_package_is_not_a_project_root(tmp_path: Path) -> None:
    """F1: `src/app/cli/setup.py` is the setup command, not a manifest."""
    _write(tmp_path, "pyproject.toml", "[project]\nname='p'\n")
    _write(tmp_path, "src/app/__init__.py")
    _write(tmp_path, "src/app/cli/__init__.py")
    _write(tmp_path, "src/app/cli/setup.py")
    _write(tmp_path, "src/app/cli/logging.py", "def getLogger():\n    pass\n")
    _write(tmp_path, "src/app/core.py", "import logging\n\ndef f():\n    logging.getLogger()\n")
    _write(
        tmp_path, "src/app/cli/tool.py", "from logging import getLogger\n\ndef g():\n    getLogger()\n"
    )

    result = ProjectScanner().scan(tmp_path)
    by_path = {f.rel_path: f for f in result.files}

    assert by_path["src/app/cli/setup.py"].stack_root == "."
    assert not {e for e in _edges(result) if e[1] == "src/app/cli/logging.py"}
    assert not [c for c in result.call_edges if "cli/logging.py" in c.callee_path]


def test_a_sub_project_name_is_invisible_outside_it(tmp_path: Path) -> None:
    """F1: `services/a/src/logging.py` is `logging` only to importers inside services/a."""
    _write(tmp_path, "services/a/pyproject.toml", "[project]\nname='a'\n")
    _write(tmp_path, "services/a/src/logging.py")
    _write(tmp_path, "services/a/src/app.py", "import logging\n")
    _write(tmp_path, "tools/run.py", "import logging\n")

    edges = _edges(ProjectScanner().scan(tmp_path))

    assert ("services/a/src/app.py", "services/a/src/logging.py") in edges
    assert not {e for e in edges if e[0] == "tools/run.py"}


def test_fallback_reads_a_parenthesised_import_spread_over_lines(tmp_path: Path) -> None:
    """F4: before, only the first physical line was read and a.py / b.py were lost."""
    _write(tmp_path, "pyproject.toml", "[project]\nname='p'\n")
    _write(tmp_path, "pkg/__init__.py")
    _write(tmp_path, "pkg/a.py")
    _write(tmp_path, "pkg/b.py")
    _write(tmp_path, "pkg/main_mod.py", "from . import (\n    a,\n    b,\n)\nprint 'py2'\n")

    edges = _edges(ProjectScanner().scan(tmp_path))

    assert {("pkg/main_mod.py", "pkg/a.py"), ("pkg/main_mod.py", "pkg/b.py")} <= edges


def test_relative_import_past_the_top_level_package_resolves_nothing(tmp_path: Path) -> None:
    """F12: Python refuses `from .. import x` in a top-level package; so does the scanner."""
    _write(tmp_path, "pyproject.toml", "[project]\nname='p'\n")
    _write(tmp_path, "x.py")
    _write(tmp_path, "pkg/__init__.py")
    _write(tmp_path, "pkg/a.py", "from .. import x\n")

    assert not {e for e in _edges(ProjectScanner().scan(tmp_path)) if e[0] == "pkg/a.py"}


def test_conftest_and_go_tests_are_tests_wherever_they_sit(tmp_path: Path) -> None:
    """F11 / F18: a root conftest.py was role `file`, so its `./` selection was unreachable."""
    _write(tmp_path, "pyproject.toml", "[project]\nname='p'\n")
    _write(tmp_path, "conftest.py")
    _write(tmp_path, "svc/go.mod", "module svc\n")
    _write(tmp_path, "svc/pkg/a_test.go")

    by_path = {f.rel_path: f for f in ProjectScanner().scan(tmp_path).files}
    go_test = by_path["svc/pkg/a_test.go"]

    assert by_path["conftest.py"].role == "test"
    assert go_test.role == "test"
    assert (go_test.stack_root, go_test.test_runner) == ("svc", "go test")


def test_a_gradle_sub_project_runs_through_the_root_wrapper(tmp_path: Path) -> None:
    """F8: `gradlew` lives at the build root, so `cd app && ./gradlew test` cannot run."""
    _write(tmp_path, "gradlew", "#!/bin/sh\n")
    _write(tmp_path, "settings.gradle", "include 'app'\n")
    _write(tmp_path, "app/build.gradle")
    _write(tmp_path, "app/src/test/java/ATest.java")

    by_path = {f.rel_path: f for f in ProjectScanner().scan(tmp_path).files}
    test = by_path["app/src/test/java/ATest.java"]

    assert (test.stack_root, test.test_runner) == (".", "./gradlew :app:test")
    assert _command_for(test.stack_root, test.test_runner, [test.rel_path]) == "./gradlew :app:test"


def test_a_gradle_project_without_a_wrapper_uses_plain_gradle(tmp_path: Path) -> None:
    _write(tmp_path, "svc/build.gradle")
    _write(tmp_path, "svc/src/test/java/ATest.java")

    test = {f.rel_path: f for f in ProjectScanner().scan(tmp_path).files}["svc/src/test/java/ATest.java"]

    assert (test.stack_root, test.test_runner) == ("svc", "gradle test")


def test_commands_quote_paths_with_spaces() -> None:
    """F9."""
    assert _command_for("my svc", "pytest", ["my svc/tests/test x.py"]) == (
        "cd 'my svc' && pytest 'tests/test x.py'"
    )


def test_only_direct_or_test_helper_importers_are_selected() -> None:
    """F2: a test reaching the change only through other source files is not selected."""
    neo = _ScriptedNeo4j(
        _blast_script(
            [
                ("tests/test_direct.py", "src/a.py"),  # imports the change directly
                ("tests/helpers.py", "src/a.py"),  # through a test helper only
                ("tests/test_via_helper.py", "tests/helpers.py"),
                # through source files: transitively affected, not selected
                ("src/b.py", "src/a.py"),
                ("src/c.py", "src/b.py"),
                ("src/d.py", "src/c.py"),
                ("tests/conftest.py", "src/d.py"),
                # a cycle back into the change must not loop or re-select
                ("src/a.py", "src/d.py"),
            ],
            {
                "tests/test_direct.py": "test", "tests/helpers.py": "test",
                "tests/test_via_helper.py": "test", "tests/conftest.py": "test",
            },
            [],
        )
    )
    radius = StructureGraphWriter(neo4j=neo).query_blast_radius("p", ["src/a.py"])

    assert sorted(t["test"] for t in radius["affected_tests"]) == [
        "tests/test_direct.py",
        "tests/test_via_helper.py",
    ]
    assert "tests/conftest.py" in radius["transitively_affected"]


def test_a_changed_test_is_reported_as_changed_not_as_importing_itself() -> None:
    """F14."""
    neo = _ScriptedNeo4j(
        _blast_script(
            [],
            {"tests/test_a.py": "test"},
            [],
        )
    )
    radius = StructureGraphWriter(neo4j=neo).query_blast_radius("p", ["tests/test_a.py"])

    assert radius["affected_tests"] == [
        {"test": "tests/test_a.py", "covers": "tests/test_a.py", "via": "changed"}
    ]


def test_every_suite_line_is_shown_when_no_tests_were_selected() -> None:
    """F10: the formatter indented only the first of several suite commands."""
    from menhir.mcp.tools.recall.query_structure import _format_affected_tests

    out = _format_affected_tests(
        {
            "changed_files": ["a.py"],
            "affected_source_files": [],
            "test_files": [],
            "test_command": "pytest  # x\ncd web && npm test  # x",
            "test_commands": [],
            "unindexed_paths": [],
            "coverage": {"known": True},
        }
    )

    assert "\n  pytest  # x" in out
    assert "\n  cd web && npm test  # x" in out


def test_an_unread_file_is_not_a_prune_source() -> None:
    """F13: a .py file that vanished mid-scan keeps its stored edges."""
    neo = _Recording()
    scan = _scan()
    scan.import_sources_unread = ["a.py"]
    StructureGraphWriter(neo4j=neo).write_project(scan, "s", "u")

    prunes = _derived_prunes(neo)
    assert prunes
    for _q, params in prunes:
        assert "a.py" not in params["sources"]
        assert "a.py" in params["scanned"]  # still a valid target


@pytest.mark.parametrize(("unread", "pruned"), [([], True), (["a.py"], False)])
def test_an_unread_file_stops_the_endpoint_prune(unread: list[str], pruned: bool) -> None:
    """A file that could not be read reported no endpoints, which proves nothing about them."""
    neo = _Recording()
    scan = _scan()
    scan.import_sources_unread = unread
    StructureGraphWriter(neo4j=neo).write_project(scan, "s", "u")

    deletes = [
        query
        for query, params in neo.calls
        if "DETACH DELETE n" in query and params.get("role") == "endpoint"
    ]
    assert bool(deletes) is pruned


def test_a_stored_time_of_zero_rewrites_the_file_without_counting_an_edit(monkeypatch) -> None:
    """A path on two rows reads as 0.0: its symbols are rewritten, but nobody edited it."""
    written: list[set[str]] = []
    heated: list[list[str]] = []
    writer = StructureGraphWriter(neo4j=_Recording())
    scan = _scan()
    stored = {f.rel_path: f.file_mtime for f in scan.files} | {"a.py": 0.0, "b.py": 0.5}
    monkeypatch.setattr(writer, "get_file_mtimes", lambda *_a: stored)
    monkeypatch.setattr(writer, "_stored_scanner_schema", lambda *_a: SCANNER_SCHEMA_VERSION)
    monkeypatch.setattr(writer, "stored_truncated_paths", lambda *_a: set())
    monkeypatch.setattr(writer, "_increment_heat", lambda _name, paths: heated.append(paths))
    monkeypatch.setattr(
        writer, "_write_symbols", lambda *_a, changed_paths, **_k: (written.append(changed_paths), (0, 0))[1]
    )
    writer.write_project(scan, "s", "u")
    assert written == [{"a.py", "b.py"}]
    assert heated == [["b.py"]]


def test_a_first_capped_scan_keeps_an_unread_files_symbols() -> None:
    """A capped first scan leaves the unread file's symbols alone and marks it outdated."""
    neo = _Recording()
    scan = _scan(
        files_eligible=10,
        symbols=[
            SymbolEntry("a.py", "kept", "function", 1, "def kept():", "", ""),
            SymbolEntry("b.py", "rewritten", "function", 1, "def rewritten():", "", ""),
        ],
    )
    scan.import_sources_unread = ["a.py"]
    StructureGraphWriter(neo4j=neo).write_project(scan, "s", "u")

    deletes = [
        params for query, params in neo.calls if "DETACH DELETE sym" in query
    ]
    assert deletes
    deleted_paths = {file["path"] for params in deletes for file in params["files"]}
    assert "a.py" not in deleted_paths and "b.py" in deleted_paths
    unlinks = [params["paths"] for query, params in neo.calls if "DELETE link" in query]
    assert unlinks and all(set(paths) == deleted_paths for paths in unlinks)
    marks = [
        params
        for query, params in neo.calls
        if "SET f.file_mtime = 0.0, f.symbols_truncated = true" in query
    ]
    assert any("a.py" in params["paths"] for params in marks)
    # The writer MERGEs only the readable file's symbol row, not the unread file's.
    symbol_rows = [
        row
        for query, params in neo.calls
        if "n.symbol_kind = row.symbol_kind" in query
        for row in params.get("rows", [])
    ]
    assert any(row["structure_path"] == "b.py::rewritten" for row in symbol_rows)
    assert all(row["structure_path"] != "a.py::kept" for row in symbol_rows)


def test_a_file_that_vanishes_during_the_import_pass_is_recorded_unread(tmp_path: Path) -> None:
    from menhir.infrastructure.project_scanner import _analyze_python_imports

    _write(tmp_path, "a.py", "import b\n")
    _write(tmp_path, "b.py")
    files = [FileEntry("a.py"), FileEntry("b.py"), FileEntry("gone.py")]
    unread: list[str] = []

    edges = _analyze_python_imports(tmp_path, files, unread=unread)

    assert unread == ["gone.py"]
    assert ("a.py", "b.py") in {(e.source_path, e.target_path) for e in edges}


def test_the_call_cap_counts_distinct_callees_not_call_sites(tmp_path: Path) -> None:
    """F15: 60 calls to one helper used to exhaust the 50-call budget before `other` was seen."""
    body = "\n".join(["    helper()"] * 60 + ["    other()"])
    _write(tmp_path, "pyproject.toml", "[project]\nname='p'\n")
    _write(
        tmp_path,
        "m.py",
        "def helper():\n    pass\n\ndef other():\n    pass\n\ndef f():\n" + body + "\n",
    )

    calls = {(c.caller_path, c.callee_path) for c in ProjectScanner().scan(tmp_path).call_edges}

    assert ("m.py::f", "m.py::other") in calls


# --- #912: per-stack test fallback -----------------------------------------------------------


class _StackedGraph(_ScriptedNeo4j):
    """`_ScriptedNeo4j` plus a per-path (stack_root, runner, role) table for the stamp reads."""

    def __init__(
        self,
        script: list[tuple[str, list[dict[str, Any]]]],
        files: dict[str, tuple[str, str, str]],
    ) -> None:
        super().__init__(script)
        self.files = files

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any):
        wanted = set((params or {}).get("paths") or [])
        if "UNWIND $paths" in query and "structure_test_runner AS runner" in query:
            self.calls.append((query, params or {}))
            return [
                {"path": path, "stack_root": root, "runner": runner, "role": role}
                for path, (root, runner, role) in sorted(self.files.items())
                if path in wanted
            ]
        return super().execute(query, params, **_kw)


def test_other_changed_stacks_run_their_suite_beside_a_selected_test() -> None:
    """#912: a Python test is selected; the TS and Go stacks have changed files but no test."""
    neo = _StackedGraph(
        _blast_script([("tests/test_app.py", "src/app.py")], {"tests/test_app.py": "test"}, []),
        {
            "src/app.py": (".", "pytest", "file"),
            "tests/test_app.py": (".", "pytest", "test"),
            "web/src/x.ts": ("web", "npx vitest run", "file"),
            "svc/a.go": ("svc", "go test", "file"),
        },
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests(
        "mono", ["src/app.py", "web/src/x.ts", "svc/a.go"]
    )

    assert result["test_files"] == ["tests/test_app.py"]
    assert result["test_commands"] == [
        "pytest tests/test_app.py",
        "cd svc && go test ./...",
        "cd web && npx vitest run",
    ]
    assert result["suite_fallbacks"] == [
        {
            "stack_root": "svc",
            "runner": "go test",
            "command": "cd svc && go test ./...",
            "changed_files": ["svc/a.go"],
            "reason": "no_test_in_stack",
        },
        {
            "stack_root": "web",
            "runner": "npx vitest run",
            "command": "cd web && npx vitest run",
            "changed_files": ["web/src/x.ts"],
            "reason": "no_test_in_stack",
        },
    ]


def test_a_stack_with_a_selected_test_gains_no_suite_fallback() -> None:
    """#912: the changed file's own stack already emitted a command, so it is covered."""
    neo = _StackedGraph(
        _blast_script([("tests/test_app.py", "src/app.py")], {"tests/test_app.py": "test"}, []),
        {
            "src/app.py": (".", "pytest", "file"),
            "tests/test_app.py": (".", "pytest", "test"),
        },
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests("mono", ["src/app.py"])

    assert result["test_commands"] == ["pytest tests/test_app.py"]
    assert result["suite_fallbacks"] == []


def test_a_readme_does_not_pull_in_its_stacks_suite_beside_a_selected_test() -> None:
    """#912: a README is stamped with the nearest stack but is no reason to run its suite."""
    neo = _StackedGraph(
        _blast_script([("tests/test_app.py", "src/app.py")], {"tests/test_app.py": "test"}, []),
        {
            "src/app.py": (".", "pytest", "file"),
            "tests/test_app.py": (".", "pytest", "test"),
            "web/README.md": ("web", "npx vitest run", "document"),
        },
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests(
        "mono", ["src/app.py", "web/README.md"]
    )

    assert result["suite_fallbacks"] == []
    assert result["test_commands"] == ["pytest tests/test_app.py"]


def test_a_changed_file_with_no_known_runner_is_reported_and_never_gets_pytest() -> None:
    """#912: a stray `.ts` has no runner anywhere, so no command is invented for it."""
    neo = _StackedGraph(
        _blast_script([], {}, []),
        {"ui/widget.ts": ("", "", "file")},
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests("mono", ["ui/widget.ts"])

    assert result["no_runner_files"] == ["ui/widget.ts"]
    assert result["suite_fallbacks"] == []
    assert result["test_commands"] == []
    assert result["test_command"] == "# no test runner known for the changed files"


def test_a_no_runner_file_beside_a_selected_test_is_reported_without_a_command() -> None:
    """#912: the indexed-but-runnerless file is named; the selected test still runs."""
    neo = _StackedGraph(
        _blast_script([("tests/test_app.py", "src/app.py")], {"tests/test_app.py": "test"}, []),
        {
            "src/app.py": (".", "pytest", "file"),
            "tests/test_app.py": (".", "pytest", "test"),
            "ui/widget.ts": ("", "", "file"),
        },
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests(
        "mono", ["src/app.py", "ui/widget.ts"]
    )

    assert result["no_runner_files"] == ["ui/widget.ts"]
    assert result["suite_fallbacks"] == []
    assert result["test_commands"] == ["pytest tests/test_app.py"]
    assert result["test_command"] == "pytest tests/test_app.py"


def test_joined_cd_commands_are_parenthesised_per_line() -> None:
    """#912: a bare `cd` line would move the shell for every line after it."""
    neo = _StackedGraph(
        _blast_script(
            [
                ("api/tests/test_a.py", "api/src/a.py"),
                ("web/src/a.test.ts", "web/src/a.ts"),
            ],
            {"api/tests/test_a.py": "test", "web/src/a.test.ts": "test"},
            [],
        ),
        {
            "api/src/a.py": ("api", "pytest", "file"),
            "api/tests/test_a.py": ("api", "pytest", "test"),
            "web/src/a.ts": ("web", "npx vitest run", "file"),
            "web/src/a.test.ts": ("web", "npx vitest run", "test"),
        },
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests(
        "mono", ["api/src/a.py", "web/src/a.ts"]
    )

    assert result["test_commands"] == [
        "cd api && pytest tests/test_a.py",
        "cd web && npx vitest run src/a.test.ts",
    ]
    assert result["test_command"] == (
        "(cd api && pytest tests/test_a.py)\n(cd web && npx vitest run src/a.test.ts)"
    )


def test_a_gradle_task_path_with_a_space_is_quoted() -> None:
    """#912: `:my app:test` is one task argument; an unquoted one splits into two."""
    assert _command_for("svc", "./gradlew :my app:test", []) == (
        "cd svc && ./gradlew ':my app:test'"
    )
    assert _suite_command(".", "./gradlew :my app:test") == "./gradlew ':my app:test'"
    assert _suite_command("svc", "./gradlew :my app:test") == (
        "cd svc && ./gradlew ':my app:test'"
    )
    assert _suite_command(".", "./gradlew :a:b:test") == "./gradlew :a:b:test"
    assert _command_for(".", "./gradlew test", []) == "./gradlew test"
    assert _suite_command(".", "gradle test") == "gradle test"


def _usable_bash() -> str | None:
    """A `bash` that really runs: on Windows `bash` may be a WSL stub with no distro."""
    found = shutil.which("bash")
    if found is None:
        return None
    probe = subprocess.run([found, "-c", "true"], capture_output=True, check=False)
    return found if probe.returncode == 0 else None


def test_a_stack_root_holding_a_note_separator_still_parses_in_bash() -> None:
    """F13: splitting the line on `  # ` cut the quoted root `x  # y` into `cd 'x)  # y'`."""
    bash = _usable_bash()
    if bash is None:
        pytest.skip("bash is unavailable")
    neo = _StackedGraph(
        _blast_script(
            [("x  # y/tests/test_a.py", "x  # y/src/a.py")],
            {"x  # y/tests/test_a.py": "test"},
            [],
        ),
        {
            "x  # y/src/a.py": ("x  # y", "pytest", "file"),
            "x  # y/tests/test_a.py": ("x  # y", "pytest", "test"),
            "web/src/x.ts": ("web", "npx vitest run", "file"),
        },
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests(
        "mono", ["x  # y/src/a.py", "web/src/x.ts"]
    )

    assert result["test_command"] == (
        "(cd 'x  # y' && pytest tests/test_a.py)\n"
        "(cd web && npx vitest run)  # no tests selected in this stack — run full suite"
    )
    check = subprocess.run(
        [bash, "-n"], input=result["test_command"].encode("utf-8"), capture_output=True
    )
    assert check.returncode == 0, check.stderr


# --- F10 / F16: changed test files the selection misses, selected tests no runner runs ------


def test_a_changed_test_outside_the_selection_runs_its_stacks_suite() -> None:
    """F10: `web/__tests__/foo.ts` is a test file no selected test runs, so web runs its suite."""
    neo = _StackedGraph(
        _blast_script(
            [
                ("api/tests/test_a.py", "api/src/a.py"),
                ("web/src/a.test.ts", "web/src/a.ts"),
            ],
            {"api/tests/test_a.py": "test", "web/src/a.test.ts": "test"},
            [],
        ),
        {
            "api/src/a.py": ("api", "pytest", "file"),
            "api/tests/test_a.py": ("api", "pytest", "test"),
            "web/src/a.ts": ("web", "npx vitest run", "file"),
            "web/src/a.test.ts": ("web", "npx vitest run", "test"),
            "web/__tests__/foo.ts": ("web", "npx vitest run", "test"),
        },
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests(
        "mono", ["api/src/a.py", "web/src/a.ts", "web/__tests__/foo.ts"]
    )

    assert result["test_files"] == ["api/tests/test_a.py", "web/src/a.test.ts"]
    # The web stack's suite replaces its narrow selected command; api keeps its own.
    assert result["test_commands"] == [
        "cd api && pytest tests/test_a.py",
        "cd web && npx vitest run",
    ]
    assert result["test_command"] == (
        "(cd api && pytest tests/test_a.py)\n"
        "(cd web && npx vitest run)  # a changed test file was not selected — run full suite"
    )
    assert result["suite_fallbacks"] == [
        {
            "stack_root": "web",
            "runner": "npx vitest run",
            "command": "cd web && npx vitest run",
            "changed_files": ["web/__tests__/foo.ts"],  # `web/src/a.ts` has a selected test
            "reason": "changed_test_not_selected",
        }
    ]


def test_a_selected_test_with_no_known_runner_is_reported_instead_of_dropped() -> None:
    """F16: `ui/x.test.ts` is selected but its stack has no runner, so nothing runs it."""
    neo = _StackedGraph(
        _blast_script([("ui/x.test.ts", "src/app.py")], {"ui/x.test.ts": "test"}, []),
        {
            "src/app.py": (".", "pytest", "file"),
            "ui/x.test.ts": ("", "", "test"),
        },
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests(
        "mono", ["src/app.py", "ui/x.test.ts"]
    )

    assert result["test_files"] == ["ui/x.test.ts"]
    assert result["no_runner_files"] == ["ui/x.test.ts"]  # listed once, though it also changed
    # The pytest stack still runs its own suite; no command claims to run the `.ts` test.
    assert result["test_commands"] == ["pytest"]
    assert result["test_command"] == "pytest  # no specific tests found — run full suite"


def test_an_unstamped_selected_test_with_no_runner_is_reported_too() -> None:
    """F16: `_runner_by_extension` finds no runner for a `.ts` file and no stamp exists either."""
    neo = _StackedGraph(
        _blast_script([("ui/x.test.ts", "src/app.py")], {"ui/x.test.ts": "test"}, []),
        {"src/app.py": (".", "pytest", "file")},
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests("mono", ["src/app.py"])

    assert result["test_files"] == ["ui/x.test.ts"]
    assert result["no_runner_files"] == ["ui/x.test.ts"]
    assert result["test_commands"] == ["pytest"]


# --- F11 / F12: unindexed paths, the project path and an empty answer -------------------------


def _project_stamp_script(
    stamps: list[dict[str, Any]], blast: list[tuple[str, list[dict[str, Any]]]]
) -> list[tuple[str, list[dict[str, Any]]]]:
    """*blast* plus the `_project_stamps` answer the empty-answer fallback reads (F12)."""
    return [("RETURN DISTINCT t.structure_stack_root", stamps), *blast]


def test_an_unindexed_path_alone_runs_the_projects_suites() -> None:
    """F11/F12: `api/new.py` was never scanned, so nothing is emitted for it and the suites run."""
    neo = _StackedGraph(
        _project_stamp_script(
            [{"stack_root": "api", "runner": "pytest"}], _blast_script([], {}, [])
        ),
        {"api/src/a.py": ("api", "pytest", "file")},
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests("mono", ["api/new.py"])

    assert result["unindexed_paths"] == ["api/new.py"]
    assert result["test_commands"] == ["cd api && pytest"]
    assert result["test_command"] == "cd api && pytest  # no specific tests found — run full suite"
    assert result["no_runner_files"] == []


def test_an_unindexed_path_beside_a_selected_test_adds_no_root_pytest() -> None:
    """F11: `api/new.py` gets no stack of its own, so no bare root `pytest` lands beside api's."""
    neo = _StackedGraph(
        _project_stamp_script(
            [{"stack_root": "api", "runner": "pytest"}],
            _blast_script(
                [("api/tests/test_a.py", "api/src/a.py")], {"api/tests/test_a.py": "test"}, []
            ),
        ),
        {
            "api/src/a.py": ("api", "pytest", "file"),
            "api/tests/test_a.py": ("api", "pytest", "test"),
        },
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests(
        "mono", ["api/src/a.py", "api/new.py"]
    )

    assert "api/new.py" in result["unindexed_paths"]
    assert result["test_files"] == ["api/tests/test_a.py"]
    assert result["test_commands"] == ["cd api && pytest tests/test_a.py"]
    assert result["test_command"] == "cd api && pytest tests/test_a.py"


def test_an_unindexed_non_python_path_in_an_unstamped_project_gets_no_pytest() -> None:
    """F11/F12: with no stamps at all the by-extension fallback finds no runner for a `.ts`."""
    neo = _StackedGraph(_blast_script([], {}, []), {})
    result = StructureGraphWriter(neo4j=neo).query_affected_tests("mono", ["web/new.ts"])

    assert result["unindexed_paths"] == ["web/new.ts"]
    assert result["test_commands"] == []
    assert "pytest" not in result["test_command"]


def test_a_readme_alone_in_an_unstamped_project_is_reported_without_a_command() -> None:
    """F12: a document has no runner to invent, so it is named rather than handed a `pytest`."""
    neo = _StackedGraph(_blast_script([], {}, []), {"README.md": ("", "", "document")})
    result = StructureGraphWriter(neo4j=neo).query_affected_tests("mono", ["README.md"])

    assert result["no_runner_files"] == ["README.md"]
    assert result["test_commands"] == []
    assert result["test_command"] == "# no test runner known for the changed files"


def test_the_project_path_means_the_projects_own_suites() -> None:
    """F12: `.` is the project node, so it asks for every stamped suite and names no file."""
    neo = _StackedGraph(
        _project_stamp_script(
            [
                {"stack_root": ".", "runner": "pytest"},
                {"stack_root": "web", "runner": "npx vitest run"},
            ],
            _blast_script([], {}, []),
        ),
        {".": ("", "", "project")},
    )
    result = StructureGraphWriter(neo4j=neo).query_affected_tests("mono", ["."])

    assert result["test_commands"] == ["pytest", "cd web && npx vitest run"]
    assert result["test_command"] == (
        "pytest  # no specific tests found — run full suite\n"
        "(cd web && npx vitest run)  # no specific tests found — run full suite"
    )
    assert result["no_runner_files"] == []


def test_the_project_path_in_an_unstamped_project_keeps_pytest() -> None:
    """An old graph has no suites to list, so `.` runs what naming no path runs."""
    neo = _StackedGraph(_blast_script([], {}, []), {".": ("", "", "project")})
    result = StructureGraphWriter(neo4j=neo).query_affected_tests("mono", ["."])

    assert result["test_commands"] == ["pytest"]
    assert result["no_runner_files"] == []


def test_an_unindexed_python_path_in_an_unstamped_project_keeps_pytest() -> None:
    """F12: the old graph's by-extension fallback still finds `pytest` for an unindexed `.py`."""
    neo = _StackedGraph(_blast_script([], {}, []), {})
    result = StructureGraphWriter(neo4j=neo).query_affected_tests("mono", ["api/new.py"])

    assert result["unindexed_paths"] == ["api/new.py"]
    assert result["test_commands"] == ["pytest"]
    assert result["test_command"] == "pytest  # no specific tests found — run full suite"


def test_transitive_dependents_come_nearest_first() -> None:
    """#1487: a shortened list must keep the closest files, not the first in the alphabet."""
    neo = _ScriptedNeo4j(
        _blast_script(
            [("src/z.py", "src/a.py"), ("src/y.py", "src/z.py"), ("src/b.py", "src/y.py")],
            {},
            [],
        )
    )
    radius = StructureGraphWriter(neo4j=neo).query_blast_radius("p", ["src/a.py"])

    assert radius["directly_affected"] == ["src/z.py"]
    assert radius["transitively_affected"] == ["src/y.py", "src/b.py"]


def test_affected_source_files_keep_the_nearest_first_order() -> None:
    """The selector shows only the start of this list, so a direct importer must lead it."""
    neo = _ScriptedNeo4j(
        _blast_script(
            [("src/z.py", "src/a.py"), ("src/y.py", "src/z.py"), ("src/b.py", "src/y.py")],
            {},
            [],
        )
    )
    selected = StructureGraphWriter(neo4j=neo).query_affected_tests("p", ["src/a.py"])
    assert selected["affected_source_files"] == ["src/z.py", "src/y.py", "src/b.py"]


def _radius(transitive: list[str]) -> dict:
    return {
        "changed": ["src/a.py"], "directly_affected": [], "transitively_affected": transitive,
        "affected_tests": [], "cross_project_refs": [],
        "coverage": {"known": True, "partial_index": False},
    }


def test_a_long_transitive_list_is_cut_to_the_first_20_and_counted() -> None:
    from menhir.mcp.tools.recall.query_structure import _format_blast_radius

    out = _format_blast_radius(_radius([f"src/m{i:03}.py" for i in range(287)]), "p")

    assert "Transitively affected (287, nearest first):" in out
    assert out.count("  <<- ") == 20
    assert "<<- src/m019.py" in out and "src/m020.py" not in out
    assert "... and 267 more" in out
    assert "Total impact: 288 files" in out


def test_a_short_transitive_list_is_shown_whole() -> None:
    from menhir.mcp.tools.recall.query_structure import _format_blast_radius

    out = _format_blast_radius(_radius([f"src/m{i:03}.py" for i in range(20)]), "p")

    assert "Transitively affected (20):" in out
    assert out.count("  <<- ") == 20 and "more" not in out


def _selected(coverage: dict) -> str:
    from menhir.mcp.tools.recall.query_structure import _format_affected_tests

    return _format_affected_tests(
        {
            "changed_files": ["src/a.py"], "affected_source_files": [],
            "test_files": ["tests/test_a.py"], "test_command": "pytest tests/test_a.py",
            "test_commands": ["pytest tests/test_a.py"], "unindexed_paths": [],
            "coverage": coverage,
        }
    )


def test_a_test_list_from_a_partial_index_says_it_may_be_short() -> None:
    """#1487: 720 of menhir's 1,057 source files got a short list with no warning."""
    out = _selected(
        {"known": True, "partial_index": True, "files_indexed": 2000, "files_eligible": 3281}
    )

    assert "INCOMPLETE" in out and "2000/3281 files indexed" in out
    assert "Run the full suite" in out
    assert "tests/test_a.py" in out


def test_a_test_list_from_an_unverified_index_says_so() -> None:
    assert "COVERAGE UNVERIFIED" in _selected({"known": False})


def test_a_test_list_from_a_complete_index_has_no_warning() -> None:
    out = _selected({"known": True, "partial_index": False})

    assert "INCOMPLETE" not in out and "UNVERIFIED" not in out and "full suite" not in out


def _limited(files_symbols_truncated: int) -> str:
    from menhir.mcp.tools.recall.query_structure import _format_blast_radius

    return _format_blast_radius({
        "changed": ["a.py"], "directly_affected": [], "transitively_affected": [],
        "affected_tests": [], "cross_project_refs": [],
        "coverage": {"known": True, "files_symbols_truncated": files_symbols_truncated},
    }, "p")


def test_missing_function_callers_are_said_when_a_symbol_cap_was_reached() -> None:
    assert "Functions in 7 files are missing or cut short" in _limited(7)
    assert "symbol cap" not in _limited(0)


def test_a_file_without_indexed_symbols_is_not_reported_as_having_none() -> None:
    from menhir.mcp.tools.recall.query_structure import _format_context, _format_symbols

    cut = {"path": "tests/test_a.py", "symbols": [], "truncated": True}
    assert "symbol cap was reached" in _format_symbols(cut, "tests/test_a.py", "p")
    assert "symbol cap was reached" in _format_context(cut)
    assert "No symbols found" in _format_symbols({"symbols": [], "truncated": False}, "tests/test_a.py", "p")
    assert "(none)" in _format_context({**cut, "truncated": False})


def test_a_rewritten_file_loses_a_stale_truncation_mark() -> None:
    neo = _Recording()
    writer = StructureGraphWriter(neo4j=neo)
    writer._write_symbols([], ["b.py"], "p", project_id="pid-1", session_id="s", user_id="u",
                          now="t", changed_paths={"a.py", "b.py"})
    marks = [p["marks"] for _q, p in neo.calls if "marks" in p]
    assert marks == [[{"path": "a.py", "truncated": False}, {"path": "b.py", "truncated": True}]]


def test_an_unchanged_file_is_rewritten_when_the_symbol_cap_takes_or_drops_it(monkeypatch) -> None:
    """The cap is project-wide, so an edit elsewhere moves the line past files nobody touched."""
    seen: list[set[str]] = []
    neo = _Recording()
    writer = StructureGraphWriter(neo4j=neo)
    scan = _scan()
    paths = [f.rel_path for f in scan.files]
    let_in, pushed_out, still_out = paths[:3]
    scan.truncated_symbol_files = [pushed_out, still_out]
    monkeypatch.setattr(writer, "get_file_mtimes", lambda *_a: {f.rel_path: f.file_mtime for f in scan.files})
    monkeypatch.setattr(writer, "_stored_scanner_schema", lambda *_a: SCANNER_SCHEMA_VERSION)
    monkeypatch.setattr(writer, "stored_truncated_paths", lambda *_a: {let_in, still_out, "gone.py"})
    monkeypatch.setattr(writer, "_increment_heat", lambda *_a: pytest.fail("nothing was edited"))
    monkeypatch.setattr(
        writer, "_write_symbols", lambda *_a, changed_paths, **_k: (seen.append(changed_paths), (0, 0))[1]
    )
    writer.write_project(scan, "s", "u")
    assert seen == [{let_in, pushed_out}]
