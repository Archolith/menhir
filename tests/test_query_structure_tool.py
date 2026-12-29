from __future__ import annotations

import asyncio
import shutil
import subprocess
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.mcp.error_contract import error_of, text_of


def _make_tool(backend: MagicMock):
    from menhir.mcp.tools.recall.query_structure import QueryStructureTool

    tool = QueryStructureTool()
    tool.get_backend = MagicMock(return_value=backend)
    return tool


def test_query_structure_reports_unknown_project_before_empty_results() -> None:
    backend = MagicMock()
    backend.query_structure = AsyncMock(
        return_value=[
            {
                "name": "cth.mcp.memory",
                "stack": "python",
                "description": "Core bot-facing docs for cth.mcp.memory.",
            }
        ]
    )
    tool = _make_tool(backend)

    raw = asyncio.run(
        tool.execute(query_type="files", project="cth.context-engine", path="src/")
    )
    error_of(raw, code="not_found")  # #669
    result = text_of(raw)

    assert "Project 'cth.context-engine' is not ingested" in result
    assert "ingest_project" in result
    assert "No files found" not in result
    backend.query_structure.assert_awaited_once_with("", "projects")


def test_query_structure_projects_listing_still_works() -> None:
    backend = MagicMock()
    backend.query_structure = AsyncMock(
        return_value=[
            {
                "name": "cth.mcp.memory",
                "stack": "python",
                "description": "Core bot-facing docs for cth.mcp.memory.",
            }
        ]
    )
    tool = _make_tool(backend)

    result = asyncio.run(tool.endpoint(query_type="projects"))

    assert "Ingested projects:" in result
    assert "cth.mcp.memory (python)" in result


def test_query_structure_projects_listing_shows_last_write_attribution() -> None:
    backend = MagicMock()
    backend.query_structure = AsyncMock(
        return_value=[
            {
                "name": "attributed",
                "stack": "python",
                "description": "d",
                "last_write": {
                    "by": "alice\n[evil] é",
                    "source": "observation:up-1",
                    "auth": "verified",
                    "at": 5,
                },
            },
            {"name": "legacy", "stack": "python", "description": "d", "last_write": None},
        ]
    )
    tool = _make_tool(backend)

    result = asyncio.run(tool.endpoint(query_type="projects"))

    lines = {line.split(" ")[2]: line for line in result.splitlines() if line.startswith("  ")}
    assert (
        "[last write: by=alice??evil? ? auth=verified source=observation:up-1] "
        in lines["attributed"]
    )
    assert "last write" not in lines["legacy"]


def test_query_structure_blast_radius_threads_namespace_without_nameerror() -> None:
    """Regression: `namespace` used to be read by the `blast_radius` branch inside
    `_dispatch` without ever being passed into `_dispatch`, raising a bare NameError
    on every call regardless of whether a namespace was supplied."""
    backend = MagicMock()
    projects_result = [{"name": "cth.mcp.memory", "stack": "python", "description": ""}]
    blast_radius_result = {
        "changed": ["a.py"],
        "directly_affected": [],
        "transitively_affected": [],
        "affected_tests": [],
        "cross_project_refs": [],
    }

    async def fake_query_structure(project, query_type, params=None):
        if query_type == "projects":
            return projects_result
        assert query_type == "blast_radius"
        assert params == {"file_paths": ["a.py"], "namespace": "myns"}
        return blast_radius_result

    backend.query_structure = AsyncMock(side_effect=fake_query_structure)
    tool = _make_tool(backend)

    result = asyncio.run(
        tool.endpoint(
            query_type="blast_radius",
            project="cth.mcp.memory",
            path="a.py",
            namespace="myns",
        )
    )

    assert "NameError" not in result
    assert "Blast radius for cth.mcp.memory:" in result


# ---------------------------------------------------------------------------
# Coverage-qualified negatives
#
# A structural query that finds nothing has two meanings: the thing genuinely has no
# dependents/tests, or it was never indexed. Reporting the second as the first is how a
# truncated index produces a false all-clear -- the exact failure this suite pins.
# ---------------------------------------------------------------------------

def _projects(**overrides):
    base = {
        "name": "p1", "stack": "python", "description": "d",
        "root_path": "", "files_eligible": 100, "files_indexed": 100,
        "partial_index": False,
    }
    base.update(overrides)
    return [base]


def _blast(**overrides):
    base = {
        "changed": ["a.py"], "directly_affected": [], "transitively_affected": [],
        "affected_tests": [], "cross_project_refs": [], "related_memories": [],
        "open_todos": [], "function_callers": [], "unindexed_paths": [],
        "coverage": {"known": True, "partial_index": False,
                     "files_eligible": 100, "files_indexed": 100},
    }
    base.update(overrides)
    return base


def _run(backend, **kwargs):
    return asyncio.run(_make_tool(backend).endpoint(**kwargs))


def _run_text(backend, **kwargs):
    """Through execute, so a #669 refusal arrives as the isError text a client reads."""
    return text_of(asyncio.run(_make_tool(backend).execute(**kwargs)))


def _backend(projects_result, other_result):
    backend = MagicMock()

    async def fake(project, query_type, params=None):
        return projects_result if query_type == "projects" else other_result

    backend.query_structure = AsyncMock(side_effect=fake)
    return backend


def test_legacy_project_never_claims_full_index() -> None:
    """A project scanned before coverage tracking must NOT be reported as complete.

    Regression: the first implementation printed "(project fully indexed)" whenever
    partial_index was falsy, which is exactly the state of every pre-existing graph --
    turning an unknown into a false assurance.
    """
    legacy = _projects(files_eligible=None, files_indexed=None, partial_index=False)
    data = _blast(coverage={"known": False, "partial_index": False})
    out = _run(_backend(legacy, data), query_type="blast_radius", project="p1", path="a.py")

    assert "fully indexed" not in out
    assert "UNVERIFIED" in out or "unverified" in out


def test_partial_project_negative_is_qualified() -> None:
    partial = _projects(files_eligible=100, files_indexed=40, partial_index=True)
    data = _blast(coverage={"known": True, "partial_index": True,
                            "files_eligible": 100, "files_indexed": 40})
    out = _run(_backend(partial, data), query_type="blast_radius", project="p1", path="a.py")

    assert "not evidence of absence" in out
    assert "fully indexed" not in out


def test_fully_indexed_project_may_assert_absence() -> None:
    out = _run(_backend(_projects(), _blast()),
               query_type="blast_radius", project="p1", path="a.py")
    assert "fully indexed" in out


@pytest.mark.parametrize("query_type", ["blast_radius", "affected_tests", "imports", "tests"])
def test_an_import_that_was_not_followed_leaves_no_all_clear(query_type: str) -> None:
    """#1487: every file was indexed, but 3 of them import project code through an unknown alias."""
    coverage = {"known": True, "partial_index": False, "files_unfollowed_imports": 3}
    data = {
        "blast_radius": _blast(coverage=coverage),
        "affected_tests": {"changed_files": ["a.ts"], "affected_source_files": [], "test_files": [],
                           "test_command": "npm test", "coverage": coverage},
        "imports": {"imports": [], "imported_by": []},
        "tests": [],
    }[query_type]
    out = _run(_backend(_projects(files_unfollowed_imports=3), data),
               query_type=query_type, project="p1", path="a.ts")
    assert "fully indexed" not in out
    assert "3 files import project code in a way Menhir could not follow, so this is not evidence of absence" in out


def test_a_list_that_an_unfollowed_import_may_shorten_says_so() -> None:
    from menhir.mcp.tools.recall.query_structure import _format_affected_tests, _format_blast_radius

    coverage = {"known": True, "partial_index": False, "files_unfollowed_imports": 1}
    radius = _format_blast_radius(
        _blast(coverage=coverage, affected_tests=[{"test": "a.test.ts", "covers": "a.ts"}]), "p1"
    )
    assert "1 file imports project code in a way Menhir could not follow, so files that use a changed" in radius
    tests = _format_affected_tests({
        "changed_files": ["a.ts"], "affected_source_files": [], "test_files": ["a.test.ts"],
        "test_command": "npx vitest run a.test.ts", "coverage": coverage,
    })
    assert "so tests may be missing from this list" in tests


@pytest.mark.parametrize(
    ("query_type", "data"),
    [
        ("imports", {"imports": ["b.ts"], "imported_by": ["c.ts"]}),
        ("tests", [{"test": "a.test.ts", "source": "a.ts"}]),
        ("context", {"path": "a.ts", "symbols": [], "imported_by": ["c.ts"]}),
    ],
)
def test_links_listed_as_they_are_say_that_some_may_be_missing(query_type: str, data: object) -> None:
    def ask(path: str) -> str:
        return _run(_backend(_projects(files_unfollowed_imports=3), data),
                    query_type=query_type, project="p1", path=path)

    assert "so files that import or test this may be missing above" in ask("a.ts")
    assert "could not follow" not in ask("a.py")


@pytest.mark.parametrize("query_type", ["blast_radius", "affected_tests"])
def test_an_unfollowed_script_import_says_nothing_about_python(query_type: str) -> None:
    coverage = {"known": True, "partial_index": False, "files_unfollowed_imports": 3}
    data = {
        "blast_radius": _blast(coverage=coverage),
        "affected_tests": {"changed_files": ["a.py"], "affected_source_files": [], "test_files": [],
                           "test_command": "pytest", "coverage": coverage},
    }[query_type]
    out = _run(_backend(_projects(files_unfollowed_imports=3), data),
               query_type=query_type, project="p1", path="a.py")
    assert "project fully indexed" in out
    assert "could not follow" not in out


def test_unfollowed_imports_do_not_qualify_a_list_of_files() -> None:
    out = _run(_backend(_projects(files_unfollowed_imports=3), []), query_type="files", project="p1", path="x")
    assert "could not follow" not in out


def test_unindexed_path_refuses_instead_of_reporting_zero() -> None:
    data = _blast(unindexed_paths=["ghost.py"])
    raw = asyncio.run(_make_tool(_backend(_projects(), data)).execute(
        query_type="blast_radius", project="p1", path="ghost.py"))
    error_of(raw, code="not_indexed")  # #669
    out = text_of(raw)

    assert "not indexed" in out.lower()
    assert "Total impact" not in out, "must not emit a zero-impact answer"


def test_endpoints_negative_is_qualified_when_coverage_unknown() -> None:
    legacy = _projects(files_eligible=None, files_indexed=None)
    out = _run(_backend(legacy, []), query_type="endpoints", project="p1")

    assert "No endpoints found" in out
    assert "not evidence of absence" in out


def test_files_negative_is_qualified_when_partial() -> None:
    partial = _projects(files_eligible=100, files_indexed=40, partial_index=True)
    out = _run(_backend(partial, []), query_type="files", project="p1")

    assert "not evidence of absence" in out


@pytest.mark.parametrize("query_type", ["dependencies", "documents", "symbols"])
@pytest.mark.parametrize(
    ("project_meta", "expected"),
    [
        ({"files_eligible": 100, "files_indexed": 100}, "fully indexed"),
        ({"files_eligible": 100, "files_indexed": 40, "partial_index": True},
         "not evidence of absence"),
        ({"files_eligible": None, "files_indexed": None}, "unverified"),
    ],
)
def test_additional_empty_structure_answers_explain_coverage(
    query_type: str, project_meta: dict, expected: str,
) -> None:
    out = _run(_backend(_projects(**project_meta), {"symbols": []} if query_type == "symbols" else []),
               query_type=query_type, project="p1")
    assert expected in out.lower()


@pytest.mark.parametrize(
    ("project_meta", "expected"),
    [
        ({"files_eligible": 100, "files_indexed": 100}, "fully indexed"),
        ({"files_eligible": 100, "files_indexed": 40, "partial_index": True},
         "partially indexed"),
        ({"files_eligible": None, "files_indexed": None}, "unverified"),
    ],
)
def test_no_affected_tests_explains_coverage(project_meta: dict, expected: str) -> None:
    data = {
        "test_files": [], "unindexed_paths": [], "test_command": "pytest",
        "changed_files": ["a.py"],
        "coverage": {"partial_index": bool(project_meta.get("partial_index")),
                     "files_indexed": project_meta.get("files_indexed"),
                     "files_eligible": project_meta.get("files_eligible")},
    }
    out = _run_text(_backend(_projects(**project_meta), data),
                    query_type="affected_tests", project="p1", path="a.py")
    assert expected in out.lower()


def test_blast_radius_renders_dependents_section_alone() -> None:
    data = _blast(cross_project_dependents=[{"project": "consumer", "mechanism": "http"}])
    out = _run(_backend(_projects(), data),
               query_type="blast_radius", project="p1", path="a.py")

    assert "Cross-project impact (projects that depend on this one):" in out
    assert "  <- consumer via http" in out
    assert "Depends on (not impacted by this change):" not in out


def test_blast_radius_renders_depends_on_section_alone() -> None:
    data = _blast(
        cross_project_refs=[{"target": "provider", "mechanism": "import"}],
        cross_project_dependents=[],
    )
    out = _run(_backend(_projects(), data),
               query_type="blast_radius", project="p1", path="a.py")

    assert "Depends on (not impacted by this change):" in out
    assert "  -> provider via import" in out
    assert "Cross-project impact (projects that depend on this one):" not in out


def test_blast_radius_renders_both_cross_project_sections() -> None:
    data = _blast(
        cross_project_refs=[{"target": "provider", "mechanism": "import"}],
        cross_project_dependents=[{"project": "consumer", "mechanism": "http"}],
    )
    out = _run(_backend(_projects(), data),
               query_type="blast_radius", project="p1", path="a.py")

    assert "Cross-project impact (projects that depend on this one):" in out
    assert "  <- consumer via http" in out
    assert "Depends on (not impacted by this change):" in out
    assert "  -> provider via import" in out
    assert out.index("<- consumer via http") < out.index("-> provider via import")


def test_blast_radius_renders_no_cross_project_sections_when_empty() -> None:
    data = _blast(cross_project_refs=[], cross_project_dependents=[])
    out = _run(_backend(_projects(), data),
               query_type="blast_radius", project="p1", path="a.py")

    assert "Cross-project impact" not in out
    assert "Depends on" not in out


def _affected_tests(**overrides):
    base = {
        "changed_files": ["src/app.py"], "affected_source_files": [],
        "test_files": ["tests/test_app.py"],
        "test_command": "pytest tests/test_app.py",
        "test_commands": ["pytest tests/test_app.py"],
        "unindexed_paths": [],
        "coverage": {"known": True, "partial_index": False,
                     "files_eligible": 100, "files_indexed": 100},
    }
    base.update(overrides)
    return base


def test_affected_tests_lists_suite_fallbacks_with_file_and_stack_root() -> None:
    data = _affected_tests(
        changed_files=["src/app.py", "web/src/x.ts", "web/src/y.ts"],
        test_commands=["pytest tests/test_app.py", "cd web && npx vitest run"],
        suite_fallbacks=[
            {
                "stack_root": "web", "runner": "npx vitest run",
                "command": "cd web && npx vitest run",
                "changed_files": ["web/src/x.ts", "web/src/y.ts"],
            },
        ],
    )
    out = _run(_backend(_projects(), data), query_type="affected_tests",
               project="p1", path="src/app.py,web/src/x.ts,web/src/y.ts")

    assert (
        "No runnable test was selected in the stack of these changed files; run its full suite:"
        in out
    )
    assert "  web/src/x.ts (stack root: web)" in out
    assert "  web/src/y.ts (stack root: web)" in out
    assert "No test runner known for:" not in out
    assert "Commands (one per stack root):" in out
    assert out.index("web/src/x.ts (stack root: web)") < out.index("Commands (one per stack root):")


def test_affected_tests_names_changed_tests_that_forced_a_suite_apart() -> None:
    data = _affected_tests(
        changed_files=["src/app.py", "tests/helpers.py"],
        test_command="pytest", test_commands=["pytest"],
        suite_fallbacks=[
            {
                "stack_root": ".", "runner": "pytest", "command": "pytest",
                "changed_files": ["tests/helpers.py"], "reason": "changed_test_not_selected",
            },
        ],
    )
    out = _run(_backend(_projects(), data), query_type="affected_tests",
               project="p1", path="src/app.py,tests/helpers.py")

    assert "The selected tests do not run these changed test files" in out
    assert "  tests/helpers.py (stack root: .)" in out
    assert "No runnable test was selected" not in out


def test_affected_tests_lists_files_with_no_known_runner() -> None:
    data = _affected_tests(
        changed_files=["src/app.py", "ui/widget.ts"],
        no_runner_files=["ui/widget.ts"],
    )
    out = _run(_backend(_projects(), data), query_type="affected_tests",
               project="p1", path="src/app.py,ui/widget.ts")

    assert "No test runner known for:" in out
    assert "  ui/widget.ts" in out
    assert "No runnable test was selected" not in out


def test_no_affected_tests_lists_files_with_no_known_runner() -> None:
    data = _affected_tests(
        changed_files=["ui/widget.ts"], test_files=[], test_commands=[],
        test_command="# no test runner known for the changed files",
        suite_fallbacks=[],
        no_runner_files=["ui/widget.ts"],
    )
    out = _run_text(_backend(_projects(), data), query_type="affected_tests",
                    project="p1", path="ui/widget.ts")

    assert "No test runner known for:" in out
    assert "  ui/widget.ts" in out
    assert "run full test suite" not in out


@pytest.mark.parametrize("extra", [{}, {"suite_fallbacks": [], "no_runner_files": []}])
def test_affected_tests_omits_fallback_sections_when_absent_or_empty(extra: dict) -> None:
    data = _affected_tests(**extra)
    out = _run(_backend(_projects(), data), query_type="affected_tests",
               project="p1", path="src/app.py")

    assert "No runnable test was selected" not in out
    assert "No test runner known for:" not in out


def _usable_bash() -> str | None:
    """A `bash` that really runs: on Windows `bash` may be a WSL stub with no distro."""
    found = shutil.which("bash")
    if found is None:
        return None
    probe = subprocess.run([found, "-c", "true"], capture_output=True, check=False)
    return found if probe.returncode == 0 else None


def test_affected_tests_prints_the_runnable_command_block() -> None:
    """F9: the printed block used to be the raw `test_commands`, i.e. bare `cd web && ...`."""
    bash = _usable_bash()
    if bash is None:
        pytest.skip("bash is unavailable")
    data = _affected_tests(
        changed_files=["src/app.py", "web/src/x.ts"],
        test_command=(
            "pytest tests/test_app.py\n"
            "(cd web && npx vitest run)  # no specific tests found — run full suite"
        ),
        test_commands=["pytest tests/test_app.py", "cd web && npx vitest run"],
        suite_fallbacks=[
            {
                "stack_root": "web", "runner": "npx vitest run",
                "command": "cd web && npx vitest run",
                "changed_files": ["web/src/x.ts"],
            },
        ],
    )
    out = _run(_backend(_projects(), data), query_type="affected_tests",
               project="p1", path="src/app.py,web/src/x.ts")

    _, heading, tail = out.partition("Commands (one per stack root):\n")
    assert heading, "the commands heading is missing"
    printed = [line[2:] for line in tail.splitlines() if line.startswith("  ")]
    assert printed == data["test_command"].splitlines()

    check = subprocess.run(
        [bash, "-n"], input="\n".join(printed).encode("utf-8"), capture_output=True
    )
    assert check.returncode == 0, check.stderr


@pytest.mark.parametrize("extra", [{}, {"suite_fallbacks": [], "no_runner_files": []}])
def test_no_affected_tests_omits_no_runner_section_when_absent_or_empty(extra: dict) -> None:
    data = _affected_tests(test_files=[], test_commands=[], test_command="pytest", **extra)
    out = _run_text(_backend(_projects(), data), query_type="affected_tests",
                    project="p1", path="src/app.py")

    assert "No test runner known for:" not in out


# ---------------------------------------------------------------------------
# A path that is in the graph but is not a file says what it is
#
# blast_radius and affected_tests report those paths in non_file_paths, by role. Telling
# the caller to re-scan for a directory, a symbol or the project root is advice that cannot
# work: the path is indexed, it is merely not a file. A backend that sends no
# non_file_paths (an older server) keeps today's wording exactly.
# ---------------------------------------------------------------------------

_DIRECTORY_NOTE = (
    "src/pkg is a directory; list its files with query_type=files path=src/pkg/ and pass those"
)


@pytest.mark.parametrize(
    ("path", "role", "expected"),
    [
        ("src/pkg", "directory", _DIRECTORY_NOTE),
        ("a.py::Foo", "symbol", "a.py::Foo is a symbol; pass its file a.py"),
        (".", "project", ". is the project root; pass changed files"),
        ("endpoint:x.py:GET /x", "endpoint", "endpoint:x.py:GET /x is an endpoint, not a file"),
    ],
)
def test_blast_radius_says_what_a_non_file_path_is(path: str, role: str, expected: str) -> None:
    data = _blast(unindexed_paths=[path], non_file_paths={path: role})
    raw = asyncio.run(_make_tool(_backend(_projects(), data)).execute(
        query_type="blast_radius", project="p1", path=path))
    error_of(raw, code="not_indexed")
    out = text_of(raw)

    assert f"  ? {expected}" in out
    assert "Cannot answer blast radius for p1: not indexed." in out
    assert "Re-scan with ingest_project" not in out


def test_blast_radius_names_a_non_file_and_a_missing_path_apart() -> None:
    data = _blast(unindexed_paths=["src/pkg", "ghost.py"], non_file_paths={"src/pkg": "directory"})
    raw = asyncio.run(_make_tool(_backend(_projects(), data)).execute(
        query_type="blast_radius", project="p1", path="src/pkg,ghost.py"))
    error_of(raw, code="not_indexed")
    out = text_of(raw)

    assert f"  ? {_DIRECTORY_NOTE}" in out
    assert "  ? ghost.py" in out
    assert "ghost.py is a" not in out
    assert "Re-scan with ingest_project(path=..., force=True), then retry." in out


def test_blast_radius_without_non_file_paths_keeps_todays_refusal_exactly() -> None:
    data = _blast(unindexed_paths=["ghost.py"])
    raw = asyncio.run(_make_tool(_backend(_projects(), data)).execute(
        query_type="blast_radius", project="p1", path="ghost.py"))
    error_of(raw, code="not_indexed")

    assert text_of(raw) == (
        "Cannot answer blast radius for p1: not indexed.\n\n"
        "  ? ghost.py\n\n"
        "These paths are absent from the structure graph, so no dependency, test, or "
        "impact conclusion can be drawn about them -- an empty result would be misleading "
        "rather than reassuring. Project index holds 100/100 eligible files.\n"
        "Re-scan with ingest_project(path=..., force=True), then retry."
    )


def test_a_directory_note_never_doubles_the_slash() -> None:
    from menhir.mcp.tools.recall.query_structure import _unindexed_path_line

    assert _unindexed_path_line("src/pkg/", "directory") == f"  ? {_DIRECTORY_NOTE}"


@pytest.mark.parametrize(
    ("path", "role", "expected"),
    [
        ("src/pkg", "directory", _DIRECTORY_NOTE),
        ("a.py::Foo", "symbol", "a.py::Foo is a symbol; pass its file a.py"),
        (".", "project", ". is the project root; pass changed files"),
        ("endpoint:x.py:GET /x", "endpoint", "endpoint:x.py:GET /x is an endpoint, not a file"),
    ],
)
def test_no_affected_tests_says_what_a_non_file_path_is(
    path: str, role: str, expected: str
) -> None:
    data = _affected_tests(
        test_files=[], test_commands=[], test_command="pytest",
        changed_files=[path], unindexed_paths=[path], non_file_paths={path: role},
    )
    raw = asyncio.run(_make_tool(_backend(_projects(), data)).execute(
        query_type="affected_tests", project="p1", path=path))
    error_of(raw, code="not_indexed")
    out = text_of(raw)

    assert f"  ? {expected}" in out
    assert "Re-scan with ingest_project" not in out


def test_no_affected_tests_names_a_non_file_and_a_missing_path_apart() -> None:
    data = _affected_tests(
        test_files=[], test_commands=[], test_command="pytest",
        changed_files=["src/pkg", "ghost.py"],
        unindexed_paths=["src/pkg", "ghost.py"],
        non_file_paths={"src/pkg": "directory"},
    )
    raw = asyncio.run(_make_tool(_backend(_projects(), data)).execute(
        query_type="affected_tests", project="p1", path="src/pkg,ghost.py"))
    error_of(raw, code="not_indexed")
    out = text_of(raw)

    assert f"  ? {_DIRECTORY_NOTE}" in out
    assert "  ? ghost.py" in out
    assert "Re-scan with ingest_project(path=..., force=True), then retry." in out


def test_no_affected_tests_without_non_file_paths_keeps_todays_refusal() -> None:
    data = _affected_tests(
        test_files=[], test_commands=[], test_command="pytest",
        changed_files=["ghost.py"], unindexed_paths=["ghost.py"],
    )
    raw = asyncio.run(_make_tool(_backend(_projects(), data)).execute(
        query_type="affected_tests", project="p1", path="ghost.py"))
    error_of(raw, code="not_indexed")
    out = text_of(raw)

    assert "  ? ghost.py" in out
    assert "An empty test set here reflects a missing index, not untested code." in out
    assert "Re-scan with ingest_project(path=..., force=True), then retry." in out


def test_affected_tests_selector_says_what_a_non_file_path_is() -> None:
    data = _affected_tests(
        changed_files=["src/app.py", "a.py::Foo"],
        unindexed_paths=["a.py::Foo"],
        non_file_paths={"a.py::Foo": "symbol"},
    )
    out = _run(_backend(_projects(), data), query_type="affected_tests",
               project="p1", path="src/app.py,a.py::Foo")

    assert "INCOMPLETE" in out
    assert "  ? a.py::Foo is a symbol; pass its file a.py" in out
    assert "tests/test_app.py" in out


def test_affected_tests_selector_without_non_file_paths_keeps_todays_warning() -> None:
    data = _affected_tests(changed_files=["src/app.py", "ghost.py"], unindexed_paths=["ghost.py"])
    out = _run(_backend(_projects(), data), query_type="affected_tests",
               project="p1", path="src/app.py,ghost.py")

    assert "INCOMPLETE: these changed files are not in the structure graph" in out
    assert "  ? ghost.py" in out
    assert "ghost.py is a" not in out


def _probe_backend(answer: object, context: object):
    """Projects plus *answer* for the query under test, *context* for the indexed probe."""
    backend = MagicMock()

    async def fake(project, query_type, params=None):
        if query_type == "projects":
            return _projects()
        return context if query_type == "context" else answer

    backend.query_structure = AsyncMock(side_effect=fake)
    return backend


@pytest.mark.parametrize(
    ("query_type", "answer"),
    [
        ("imports", {"imports": [], "imported_by": []}),
        ("tests", []),
        ("symbols", {"symbols": [], "truncated": False}),
    ],
)
def test_a_non_file_path_is_refused_instead_of_answering_none_found(
    query_type: str, answer: object
) -> None:
    """_path_indexed probes with the context query, which now matches only file roles."""
    backend = _probe_backend(answer, {"error": "File not found in structure graph: src/pkg"})
    raw = asyncio.run(_make_tool(backend).execute(
        query_type=query_type, project="p1", path="src/pkg"))
    error_of(raw, code="not_indexed")
    out = text_of(raw)

    assert "not indexed" in out
    assert "fully indexed" not in out
    assert "not an indexed file (absent, or a directory, symbol or other non-file entry)" in out
    assert "pass a file path" in out


class _QueryStore:
    """Records the Cypher a structure read sends; answers no rows."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def execute(self, query: str, params: dict | None = None) -> list[dict]:
        self.calls.append((query, dict(params or {})))
        return []


def test_context_query_matches_only_indexed_file_roles() -> None:
    from menhir.domain.structure_paths import INDEXED_FILE_ROLES
    from menhir.infrastructure.graph_structure_reads import GraphStructureReads

    store = _QueryStore()
    result = GraphStructureReads(store).query_context("p1", "src/pkg")

    assert result == {"error": "File not found in structure graph: src/pkg"}
    query, params = store.calls[0]
    role_list = ", ".join(f"'{role}'" for role in sorted(INDEXED_FILE_ROLES))
    assert f"f.structure_role IN [{role_list}]" in query
    assert "coalesce(f.structure_role, '') <> 'removed_file'" in query
    assert params == {"p": "p1", "path": "src/pkg"}


_LINK_GAP_CASES = [
    ("src/A.java", "Java files can use each other without an import, and Menhir can miss those links"),
    ("src/A.kt", "Kotlin files can use each other without an import, and Menhir can miss those links"),
    ("pkg/a.go", "Go files can use each other without an import, and Menhir can miss those links"),
    ("src/a.c", "C files can use each other without an import, and Menhir can miss those links"),
    ("src/a.rb", "Menhir does not read import links for .rb files"),
    ("web/app.min.js", "Menhir does not read import links for .min.js files"),
]


def _fully_indexed_coverage():
    return {
        "known": True, "partial_index": False, "files_eligible": 100, "files_indexed": 100,
    }


def _negative_answer(query_type: str, path: str):
    coverage = _fully_indexed_coverage()
    return {
        "blast_radius": _blast(coverage=coverage),
        "affected_tests": {
            "changed_files": [path], "affected_source_files": [], "test_files": [],
            "test_command": "pytest", "coverage": coverage,
        },
        "imports": {"imports": [], "imported_by": []},
        "tests": [],
    }[query_type]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/A.java", "Java files can use each other without an import, and Menhir can miss those links"),
        ("src/A.kt", "Kotlin files can use each other without an import, and Menhir can miss those links"),
        ("pkg/a.go", "Go files can use each other without an import, and Menhir can miss those links"),
        ("src/a.c", "C files can use each other without an import, and Menhir can miss those links"),
        ("src/a.cpp", "C++ files can use each other without an import, and Menhir can miss those links"),
        ("src/a.rb", "Menhir does not read import links for .rb files"),
        ("ui/App.vue", "Menhir does not read import links for .vue files"),
        ("web/app.min.js", "Menhir does not read import links for .min.js files"),
        ("Makefile", "Menhir does not read import links for files with no extension"),
        ("src/a.py", ""),
        ("src/a.ts", ""),
        ("src/a.tsx", ""),
        ("src/a.js", ""),
        ("src/a.rs", "Rust files can use each other without an import, and Menhir can miss those links"),
        ("", ""),
        (".", ""),
    ],
)
def test_import_link_gap(path: str, expected: str) -> None:
    from menhir.infrastructure.polyglot_treesitter_core import import_link_gap

    assert import_link_gap(path) == expected


@pytest.mark.parametrize("query_type", ["blast_radius", "affected_tests", "imports", "tests"])
@pytest.mark.parametrize(("path", "clause"), _LINK_GAP_CASES)
def test_an_unlinked_language_never_reads_as_fully_indexed(
    query_type: str, path: str, clause: str
) -> None:
    out = _run(
        _backend(_projects(), _negative_answer(query_type, path)),
        query_type=query_type, project="p1", path=path,
    )

    assert clause in out
    assert "fully indexed" not in out


@pytest.mark.parametrize("query_type", ["blast_radius", "affected_tests", "imports", "tests"])
@pytest.mark.parametrize("path", ["src/a.py", "src/a.ts"])
def test_linked_languages_still_say_project_fully_indexed(query_type: str, path: str) -> None:
    out = _run(
        _probe_backend(_negative_answer(query_type, path), {"path": path}),
        query_type=query_type, project="p1", path=path,
    )

    assert "project fully indexed" in out


@pytest.mark.parametrize(
    ("query_type", "answer"),
    [
        (
            "blast_radius",
            _blast(
                coverage=_fully_indexed_coverage(),
                changed=["pkg/a.go"],
                directly_affected=["pkg/b.go"],
                affected_tests=[{"test": "pkg/a_test.go", "covers": "pkg/a.go", "via": "covers"}],
            ),
        ),
        (
            "affected_tests",
            {
                "changed_files": ["pkg/a.go"], "affected_source_files": [],
                "test_files": ["pkg/a_test.go"], "test_command": "go test ./...",
                "test_commands": ["go test ./..."], "coverage": _fully_indexed_coverage(),
            },
        ),
        ("imports", {"imports": ["pkg/b.go"], "imported_by": ["pkg/c.go"]}),
        ("tests", [{"test": "pkg/a_test.go", "source": "pkg/a.go"}]),
        ("context", {"path": "pkg/a.go", "symbols": [], "imported_by": ["pkg/b.go"]}),
    ],
)
def test_a_listed_answer_for_an_unlinked_language_warns_once(
    query_type: str, answer: object
) -> None:
    out = _run(
        _backend(_projects(), answer),
        query_type=query_type, project="p1", path="pkg/a.go",
    )

    clause = "Go files can use each other without an import, and Menhir can miss those links"
    assert out.count(clause) == 1
    assert "fully indexed" not in out


@pytest.mark.parametrize(
    ("query_type", "answer"),
    [
        ("blast_radius", _blast(coverage={
            "known": True, "partial_index": False,
            "files_eligible": 100, "files_indexed": 100, "files_unfollowed_imports": 3,
        })),
        ("affected_tests", {
            "changed_files": ["src/a.ts", "pkg/b.go"], "affected_source_files": [],
            "test_files": [], "test_command": "pytest",
            "coverage": {
                "known": True, "partial_index": False,
                "files_eligible": 100, "files_indexed": 100, "files_unfollowed_imports": 3,
            },
        }),
    ],
)
def test_unfollowed_imports_and_a_link_gap_share_one_line(
    query_type: str, answer: object
) -> None:
    out = _run(
        _backend(_projects(files_unfollowed_imports=3), answer),
        query_type=query_type, project="p1", path="src/a.ts,pkg/b.go",
    )

    lines = [
        line for line in out.splitlines()
        if "could not follow" in line or "Go files can use each other" in line
    ]
    assert len(lines) == 1
    assert "could not follow" in lines[0]
    assert "Go files can use each other" in lines[0]


# ---------------------------------------------------------------------------
# #104: a project bound to ANOTHER host is not STALE here
#
# Only the host that owns a project's directory can tell whether its root still exists.
# Reporting another host's project as STALE because a local path is missing reads the
# absence of the directory on THIS machine as the deletion of the project.
# ---------------------------------------------------------------------------

_THIS_HOST = "workstation"
_OTHER_HOST = "laptop"
_OTHER_HOST_NOTE = (
    f"Note: p1 was indexed on host {_OTHER_HOST}; its root cannot be checked from here, "
    "so this is as of its last scan."
)


def _pin_binding_host(monkeypatch: pytest.MonkeyPatch, host: str = _THIS_HOST) -> None:
    from menhir.mcp.tools.recall import query_structure

    monkeypatch.setattr(query_structure, "binding_host", lambda: host)


def test_an_other_host_project_is_listed_without_stale_and_with_a_footer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_binding_host(monkeypatch)
    projects = _projects(root_path="C:/Not/On/This/Machine/p1", bound_host=_OTHER_HOST)
    out = _run(_backend(projects, []), query_type="projects")

    assert "STALE" not in out
    assert f"[OTHER HOST: {_OTHER_HOST}]" in out
    assert "OTHER HOST (1): p1" in out
    assert _THIS_HOST in out
    assert "cannot be checked from here" in out
    assert "as of its last scan" in out
    assert "menhir sync --send-observation <PROJECT_KEY>" in out
    assert 'identity_action="adopt"' in out
    assert "adopt_project_id" in out
    assert "operator tier" in out


def test_a_host_that_differs_only_in_case_is_still_checked_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_binding_host(monkeypatch, "workstation")
    projects = _projects(
        root_path="no-such-root-104-anywhere", bound_host="WorkStation"
    )
    out = _run(_backend(projects, []), query_type="projects")

    assert "[STALE: root_path missing]" in out
    assert "STALE (1): p1" in out
    assert "OTHER HOST" not in out


def test_a_project_with_no_bound_host_keeps_todays_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_binding_host(monkeypatch)
    projects = _projects(root_path="")
    out = _run(_backend(projects, []), query_type="projects")

    assert "[NEVER SCANNED: no root_path]" in out
    assert "OTHER HOST" not in out
    assert "indexed:" not in out
    assert _THIS_HOST not in out


def test_other_host_status_decides_without_calling_isdir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from menhir.mcp.tools.recall import query_structure

    _pin_binding_host(monkeypatch)
    probed: list[str] = []
    monkeypatch.setattr(
        query_structure.os.path, "isdir", lambda p: probed.append(str(p)) or False
    )

    status = query_structure._root_status(
        {"name": "p1", "root_path": "/srv/p1", "bound_host": _OTHER_HOST}
    )

    assert status == "other_host"
    assert probed == []
    # Before the no-root case too: an other-host stub is still that host's project.
    assert query_structure._root_status(
        {"name": "p1", "root_path": "", "bound_host": _OTHER_HOST}
    ) == "other_host"


def test_a_remote_host_project_says_to_sync_from_that_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_binding_host(monkeypatch)
    projects = _projects(root_path="C:/Not/Here/p1", bound_host="remote:laptop")
    out = _run(_backend(projects, []), query_type="projects")

    assert "[OTHER HOST: remote:laptop]" in out
    assert "STALE" not in out
    assert "menhir sync --send-observation <PROJECT_KEY>" in out


@pytest.mark.parametrize(
    ("indexed_commit", "indexed_dirty", "expected"),
    [
        ("abcdef0123456789abcdef", False, " [indexed: abcdef01]"),
        ("abcdef0123456789abcdef", True, " [indexed: abcdef01 +uncommitted]"),
        ("", False, None),
        ("", True, None),
    ],
)
def test_projects_listing_shows_the_indexed_commit_and_dirty_flag(
    indexed_commit: str, indexed_dirty: bool, expected: str | None
) -> None:
    projects = _projects(indexed_commit=indexed_commit, indexed_dirty=indexed_dirty)
    out = _run(_backend(projects, []), query_type="projects")

    if expected is None:
        assert "indexed:" not in out
        return
    assert expected in out
    assert "abcdef0123456789" not in out, "only the first 8 characters are shown"


def test_single_project_on_another_host_gets_a_note_not_a_stale_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_binding_host(monkeypatch)
    projects = _projects(root_path="C:/Not/On/This/Machine/p1", bound_host=_OTHER_HOST)
    out = _run(
        _backend(projects, _blast(coverage=_fully_indexed_coverage())),
        query_type="blast_radius", project="p1", path="a.py",
    )

    assert "[STALE]" not in out
    assert out.startswith(_OTHER_HOST_NOTE)


def test_the_other_host_note_is_kept_on_a_not_indexed_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_binding_host(monkeypatch)
    projects = _projects(root_path="C:/Not/On/This/Machine/p1", bound_host=_OTHER_HOST)
    raw = asyncio.run(
        _make_tool(_backend(projects, _blast(unindexed_paths=["ghost.py"]))).execute(
            query_type="blast_radius", project="p1", path="ghost.py"
        )
    )
    error_of(raw, code="not_indexed")
    out = text_of(raw)

    assert out.startswith(_OTHER_HOST_NOTE)
    assert "[STALE]" not in out


def test_a_single_project_on_this_host_with_no_root_keeps_the_stale_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_binding_host(monkeypatch)
    projects = _projects(root_path="no-such-root-104-anywhere", bound_host=_THIS_HOST)
    out = _run(
        _backend(projects, _blast(coverage=_fully_indexed_coverage())),
        query_type="blast_radius", project="p1", path="a.py",
    )

    assert out.startswith("[STALE] p1")
    assert "OTHER HOST" not in out


class _ProjectsStore:
    """Answers the project-listing query with fixed rows; records the Cypher it was sent."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict]] = []

    def execute(self, query: str, params: dict | None = None) -> list[dict]:
        self.calls.append((query, dict(params or {})))
        return self.rows


@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
def test_list_structure_projects_rows_carry_host_and_index_fields(engine: str) -> None:
    from menhir.infrastructure.falkor_backend import FalkorBackend
    from menhir.infrastructure.neo4j_backend import Neo4jBackend

    rows = [
        {
            "name": "bound", "description": "", "lw_by": None, "lw_source": None,
            "lw_auth": None, "lw_at": None, "stack": "python", "root_path": "/srv/bound",
            "files_eligible": 2, "files_indexed": 1, "partial_index": False,
            "files_unfollowed_imports": None, "bound_host": _OTHER_HOST,
            "indexed_commit": "abcdef0123456789", "indexed_dirty": True,
            "structure_revision": 42,
        },
        {
            "name": "unset", "description": "", "lw_by": None, "lw_source": None,
            "lw_auth": None, "lw_at": None, "stack": "python", "root_path": "",
            "files_eligible": None, "files_indexed": None, "partial_index": False,
            "files_unfollowed_imports": None, "bound_host": None,
            "indexed_commit": None, "indexed_dirty": None,
        },
    ]
    store = _ProjectsStore(rows)
    backend = Neo4jBackend(store) if engine == "neo4j" else FalkorBackend(store)

    listed = {r["name"]: r for r in backend.list_structure_projects()}

    assert listed["bound"]["bound_host"] == _OTHER_HOST
    assert listed["bound"]["indexed_commit"] == "abcdef0123456789"
    assert listed["bound"]["indexed_dirty"] is True
    assert listed["bound"]["structure_revision"] == 42
    assert listed["unset"]["structure_revision"] is None
    assert listed["unset"]["bound_host"] == ""
    assert listed["unset"]["indexed_commit"] == ""
    assert listed["unset"]["indexed_dirty"] is False

    query = store.calls[0][0]
    for needle in (
        "coalesce(pi.bound_host, '') AS bound_host",
        "coalesce(properties(n)['indexed_commit'], '') AS indexed_commit",
        "coalesce(properties(n)['indexed_dirty'], false) AS indexed_dirty",
        "properties(n)['structure_revision'] AS structure_revision",
    ):
        assert needle in query, needle


@pytest.mark.parametrize("first_scan", [True, False])
@pytest.mark.parametrize("query_type", ["blast_radius", "affected_tests", "imports", "tests", "overview"])
def test_a_project_that_is_still_being_saved_gives_no_all_clear(query_type: str, first_scan: bool) -> None:
    """A large project is saved folder by folder, and any folder to come may hold a caller."""
    coverage = {"known": True, "partial_index": True, "files_eligible": 100, "files_indexed": 100,
                "folders_total": 40, "folders_pending": 12, "first_scan": first_scan}
    data = {
        "blast_radius": _blast(coverage=coverage),
        "affected_tests": {"changed_files": ["a.py"], "affected_source_files": [], "test_files": [],
                           "test_command": "pytest", "coverage": coverage},
        "imports": {"imports": [], "imported_by": []},
        "tests": [],
        "overview": {"project": "p1", "description": "", "stack": "python", "entities": {}, "edges": {},
                     "coverage": coverage, "contains_repos": []},
    }[query_type]
    out = _run_text(_backend(_projects(**coverage), data), query_type=query_type, project="p1", path="a.py")
    assert out.count("12 of 40 folders") == 1
    assert ("not stored yet" if first_scan else "still show the previous scan") in out
    assert "fully indexed" not in out and "100/100" not in out and "cap dropped" not in out


@pytest.mark.parametrize(("query_type", "data"), [
    ("files", [{"path": "a.py", "role": "file"}]),
    ("imports", {"imports": ["b.py"], "imported_by": ["c.py"]}),
])
@pytest.mark.parametrize(("meta", "warning"), [
    ({"folders_total": 40, "folders_pending": 12, "first_scan": True}, "not stored yet"),
    ({"folders_total": 40, "folders_pending": 12, "first_scan": False}, "still show the previous scan"),
    ({"files_indexed": 40}, "40/100"),
])
def test_matches_warn_when_the_index_is_incomplete(
    query_type: str, data: list | dict, meta: dict, warning: str,
) -> None:
    projects = _projects(partial_index=True, **meta)
    out = _run_text(_backend(projects, data), query_type=query_type, project="p1", path="a.py")
    assert "a.py" in out
    assert out.count(warning) == 1
    assert "fully indexed" not in out


def test_unindexed_path_keeps_its_error_and_one_save_warning() -> None:
    projects = _projects(partial_index=True, folders_total=40, folders_pending=12, first_scan=False)
    backend = _backend(projects, _blast(unindexed_paths=["ghost.py"], coverage=projects[0]))
    raw = asyncio.run(_make_tool(backend).execute(query_type="blast_radius", project="p1", path="ghost.py"))
    error_of(raw, code="not_indexed")
    assert text_of(raw).count("12 of 40 folders still show the previous scan") == 1


@pytest.mark.parametrize("finishing", [False, True])
def test_query_retries_when_a_save_starts_or_finishes(finishing: bool) -> None:
    complete = _projects()
    partial = _projects(partial_index=True, folders_total=40, folders_pending=12)
    before, after = (partial, complete) if finishing else (complete, partial)
    backend = MagicMock()
    backend.query_structure = AsyncMock(side_effect=[
        before, [{"path": "stale.py", "role": "file"}], after,
        [{"path": "current.py", "role": "file"}], after,
    ])
    out = _run(backend, query_type="files", project="p1")
    assert "current.py" in out and "stale.py" not in out
    assert ("12 of 40 folders" in out) == (not finishing)


def test_a_continuously_changing_revision_cannot_give_an_all_clear() -> None:
    backend = MagicMock()
    backend.query_structure = AsyncMock(side_effect=[
        _projects(structure_revision=0), [], _projects(structure_revision=1), [],
        _projects(structure_revision=2), [], _projects(structure_revision=3),
    ])
    raw = asyncio.run(_make_tool(backend).execute(query_type="files", project="p1"))
    error_of(raw, code="not_indexed")
    assert "kept changing" in text_of(raw)


def test_file_descriptions_cannot_suppress_the_coverage_warning() -> None:
    data = [{"path": "a.py", "role": "file", "description": "the parser is only partially indexed"}]
    out = _run(_backend(_projects(partial_index=True, files_indexed=40), data), query_type="files", project="p1")
    assert "40/100 files" in out


def test_complete_file_matches_keep_their_original_output() -> None:
    backend = _backend(_projects(), [{"path": "a.py", "role": "file"}])
    assert _run(backend, query_type="files", project="p1") == "Files in p1 (1):\n  a.py"


def test_the_project_list_says_which_project_is_still_being_saved() -> None:
    projects = _projects(partial_index=True, folders_total=40, folders_pending=12, first_scan=True)
    out = _run(_backend(projects, None), query_type="projects")
    assert "STILL BEING SAVED" in out and "12 of 40 folders" in out
    assert "cap" not in out


# ---------------------------------------------------------------------------
# Tests-only holes in what the structure graph maps or reads
# ---------------------------------------------------------------------------

def test_tests_query_without_path_names_the_mapped_languages() -> None:
    out = _run(_backend(_projects(), []), query_type="tests", project="p1")

    assert (
        "No test mappings found in p1. Menhir maps tests only for Python, TypeScript and "
        "JavaScript files."
    ) in out
    assert "fully indexed" not in out


@pytest.mark.parametrize(
    ("project_meta", "expected"),
    [
        ({"files_eligible": 100, "files_indexed": 40, "partial_index": True},
         "only partially indexed"),
        ({"files_eligible": None, "files_indexed": None}, "completeness is unverified"),
        ({"partial_index": True, "folders_total": 40, "folders_pending": 12, "first_scan": True},
         "12 of 40 folders"),
        ({"files_unfollowed_imports": 3}, "3 files import project code"),
    ],
)
def test_tests_query_without_path_keeps_coverage_qualifiers(
    project_meta: dict, expected: str
) -> None:
    out = _run(_backend(_projects(**project_meta), []), query_type="tests", project="p1")

    assert "No test mappings found in p1." in out
    assert "Menhir maps tests only for Python, TypeScript and JavaScript files." in out
    assert expected in out
    assert "fully indexed" not in out


@pytest.mark.parametrize(
    ("path", "gap"),
    [
        ("src/Foo.cs", "Menhir does not read symbols from .cs files"),
        ("web/app.min.js", "Menhir does not read symbols from .min.js files"),
        ("ui/App.vue", "Menhir does not read symbols from .vue files"),
    ],
)
def test_symbols_for_an_unparsed_file_says_menhir_does_not_read_them(
    path: str, gap: str
) -> None:
    backend = _probe_backend(
        {"symbols": [], "truncated": False},
        {"path": path, "summary": "", "symbols": [], "imports": [], "imported_by": []},
    )
    out = _run(backend, query_type="symbols", project="p1", path=path)

    assert gap in out
    assert path in out
    assert "No symbols found" not in out
    assert "fully indexed" not in out


@pytest.mark.parametrize(
    ("path", "gap"),
    [
        ("src/Foo.cs", "Menhir does not read symbols from .cs files"),
        ("web/app.min.js", "Menhir does not read symbols from .min.js files"),
        ("ui/App.vue", "Menhir does not read symbols from .vue files"),
    ],
)
def test_context_for_an_unparsed_file_says_menhir_does_not_read_them(
    path: str, gap: str
) -> None:
    context = {
        "path": path, "summary": "", "truncated": False, "symbols": [],
        "imports": [], "imported_by": [], "tested_by": [],
    }
    out = _run(_backend(_projects(), context), query_type="context", project="p1", path=path)

    assert gap in out
    assert "(none)" not in out


def test_symbols_for_an_unindexed_unparsed_file_still_refuses() -> None:
    backend = _probe_backend(
        {"symbols": [], "truncated": False},
        {"error": "File not found in structure graph: src/Foo.cs"},
    )
    raw = asyncio.run(
        _make_tool(backend).execute(query_type="symbols", project="p1", path="src/Foo.cs")
    )
    error_of(raw, code="not_indexed")
    assert "Menhir does not read symbols" not in text_of(raw)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/a.py", ""),
        ("src/a.ts", ""),
        ("src/Foo.cs", "Menhir does not read symbols from .cs files"),
        ("web/app.min.js", "Menhir does not read symbols from .min.js files"),
        ("ui/App.vue", "Menhir does not read symbols from .vue files"),
        ("", ""),
    ],
)
def test_symbol_read_gap(path: str, expected: str) -> None:
    from menhir.infrastructure.polyglot_treesitter_core import symbol_read_gap

    assert symbol_read_gap(path) == expected


# ---------------------------------------------------------------------------
# A failed index probe and an empty filtered documents answer never claim completeness
# ---------------------------------------------------------------------------

_PROBE_NOTE = (
    " — NOTE: could not check whether this path is indexed, so this is not evidence of absence."
)


def _failing_probe_backend(answer: object, project_meta: dict | None = None):
    projects = _projects(**(project_meta or {}))
    backend = MagicMock()

    async def fake(project, query_type, params=None):
        if query_type == "projects":
            return projects
        return {} if query_type == "context" else answer

    backend.query_structure = AsyncMock(side_effect=fake)
    return backend


@pytest.mark.parametrize(
    ("query_type", "answer"),
    [
        ("imports", {"imports": [], "imported_by": []}),
        ("tests", []),
        ("symbols", {"symbols": [], "truncated": False}),
    ],
)
def test_a_failed_index_probe_never_reads_as_fully_indexed(
    query_type: str, answer: object
) -> None:
    out = _run(
        _failing_probe_backend(answer),
        query_type=query_type, project="p1", path="src/a.py",
    )

    assert "fully indexed" not in out
    assert _PROBE_NOTE in out


@pytest.mark.parametrize(
    ("query_type", "answer"),
    [
        ("imports", {"imports": [], "imported_by": []}),
        ("tests", []),
        ("symbols", {"symbols": [], "truncated": False}),
    ],
)
def test_a_failed_index_probe_keeps_another_coverage_qualifier(
    query_type: str, answer: object
) -> None:
    out = _run(
        _failing_probe_backend(
            answer, {"files_eligible": 100, "files_indexed": 40, "partial_index": True}
        ),
        query_type=query_type, project="p1", path="src/a.py",
    )

    assert "only partially indexed" in out
    assert "could not check whether this path is indexed" not in out


def test_empty_filtered_documents_answer_names_the_filter() -> None:
    out = _run(_backend(_projects(), []), query_type="documents", project="p1", path="docs")

    assert "No documents found for p1 under 'docs'" in out
    assert "fully indexed" not in out
    assert "not in the index" in out


def test_empty_unfiltered_documents_answer_is_unchanged() -> None:
    out = _run(_backend(_projects(), []), query_type="documents", project="p1")

    assert out == "No documents found for p1. (project fully indexed)"


def test_tests_query_on_the_root_is_the_no_path_answer() -> None:
    backend = _probe_backend([], {"error": "File not found in structure graph"})

    out = _run(backend, query_type="tests", project="p1", path="./")

    assert "No test mappings found in p1. Menhir maps tests only for" in out
