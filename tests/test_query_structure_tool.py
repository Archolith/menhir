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
    assert "12 of 40 folders" in out
    assert ("not stored yet" if first_scan else "still show the previous scan") in out
    assert "fully indexed" not in out and "100/100" not in out and "cap dropped" not in out


def test_the_project_list_says_which_project_is_still_being_saved() -> None:
    projects = _projects(partial_index=True, folders_total=40, folders_pending=12, first_scan=True)
    out = _run(_backend(projects, None), query_type="projects")
    assert "STILL BEING SAVED" in out and "12 of 40 folders" in out
    assert "cap" not in out
