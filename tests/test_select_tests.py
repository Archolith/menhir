"""scripts/select_tests.py picks every test a change can affect, or says to run them all.

Required because CI runs only the picked tests on a pull request push, so a link the picker does not
see is a failure that shows up as late as the merge queue.
"""

from __future__ import annotations

import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "select_tests.py"
picker = SimpleNamespace(**runpy.run_path(str(SCRIPT), run_name="select_tests"))

ONLINE = "import pytest\npytestmark = pytest.mark.online\n"
READS_REPO = "from pathlib import Path\nTEXT = (Path(__file__).parents[1] / 'x').read_text()\n"
CENSUS = {"tests/test_census.py": READS_REPO}


def _select(files: dict[str, str], *changed: str, status: str = "M", online: bool = False):
    facts = {path: picker.read_facts(text) for path, text in files.items() if path.endswith(".py")}
    graph = picker.ImportGraph(files, facts)
    return picker.select(dict.fromkeys(changed, status), graph, online=online)


def _picked(files: dict[str, str], *changed: str, online: bool = False) -> list[str]:
    selection = _select(files, *changed, online=online)
    assert not selection.everything, selection.reason
    return selection.tests


def _chain(length: int, test: str = "") -> dict[str, str]:
    """tests/test_t.py imports m1, which imports m2, and so on to m<length>."""
    files = {f"src/menhir/m{n}.py": f"from menhir import m{n + 1}\n" for n in range(1, length)}
    return {**files, f"src/menhir/m{length}.py": "", "tests/test_t.py": f"import menhir.m1\n{test}"}


@pytest.mark.parametrize("line", [
    "from menhir.pkg.mod import thing",
    "from menhir.pkg import mod",
    "import menhir.pkg.mod",
    "from menhir.pkg import thing",
    "def test_x():\n    from menhir.pkg.mod import thing",
    "TARGET = 'menhir.pkg.mod.thing'",
    "TARGET = 'menhir.pkg.thing'",
    "NAMED = ROOT / 'src/menhir/pkg/mod.py'",
    "from tests._helper import x",
])
def test_every_way_a_test_names_a_module_counts(line: str) -> None:
    files = {
        "src/menhir/__init__.py": "",
        "src/menhir/pkg/__init__.py": "from .mod import thing\n",
        "src/menhir/pkg/mod.py": "thing = 1\n",
        "tests/_helper.py": "from menhir.pkg.mod import thing\n",
        "tests/test_it.py": line + "\n",
        "tests/test_unrelated.py": "import json\n",
    }
    assert _picked(files, "src/menhir/pkg/mod.py") == ["tests/test_it.py"]


def test_a_relative_import_inside_a_package_is_followed() -> None:
    files = {
        "src/menhir/a/__init__.py": "",
        "src/menhir/a/top.py": "from ..b.low import f\nfrom .side import g\n",
        "src/menhir/a/side.py": "",
        "src/menhir/b/low.py": "",
        "tests/test_top.py": "from menhir.a.top import run\n",
    }
    assert _picked(files, "src/menhir/b/low.py") == ["tests/test_top.py"]
    assert _picked(files, "src/menhir/a/side.py") == ["tests/test_top.py"]


def test_offline_follows_three_imports_and_online_two() -> None:
    files = _chain(4, ONLINE)
    assert _picked(files, "src/menhir/m3.py") == ["tests/test_t.py"]
    assert _picked(files, "src/menhir/m2.py", online=True) == ["tests/test_t.py"]
    assert _picked(files, "src/menhir/m3.py", online=True) == []
    assert _select(files, "src/menhir/m4.py").everything


def test_online_picks_only_files_with_online_tests() -> None:
    files = {**_chain(1), "tests/test_live.py": "import menhir.m1\n" + ONLINE}
    selection = _select(files, "src/menhir/m1.py", online=True)
    assert selection.tests == selection.all_tests == ["tests/test_live.py"]


@pytest.mark.parametrize("path", ["docs/a.md", ".agent/plan.md", "CHANGELOG.md", "scanner/README.md"])
def test_docs_run_the_repository_readers_and_the_tests_that_name_them(path: str) -> None:
    files = {**_chain(1), **CENSUS, path: "", "tests/test_named.py": f"DOC = {path!r}\n"}
    assert _picked(files, path) == ["tests/test_census.py", "tests/test_named.py"]


def test_repository_readers_always_run_also_through_a_helper_or_a_script() -> None:
    files = {
        **_chain(1),
        **CENSUS,
        "tests/_scan.py": READS_REPO,
        "tests/test_by_helper.py": "from tests._scan import TEXT\n",
        "scripts/inventory.py": "from pathlib import Path\nROOT = Path(__file__).parents[1].rglob('*')\n",
        "tests/test_by_script.py": "SCRIPT = 'inventory.py'\n",
    }
    assert _picked(files, "tests/test_t.py") == [
        "tests/test_by_helper.py", "tests/test_by_script.py", "tests/test_census.py", "tests/test_t.py",
    ]


def test_a_folder_conftest_picks_the_tests_below_it() -> None:
    files = {
        **_chain(1),
        "tests/live/conftest.py": "from tests._x import y\n",
        "tests/_x.py": "",
        "tests/live/test_a.py": "",
    }
    assert _picked(files, "tests/live/conftest.py") == ["tests/live/test_a.py"]
    assert _picked(files, "tests/_x.py") == ["tests/live/test_a.py"]


@pytest.mark.parametrize("path", [
    "pyproject.toml", "pytest.ini", "uv.lock", "tests/conftest.py", "tests/_shard_plugin.py",
    "tests/_falkor_query_log.py", ".github/workflows/tests.yml", ".forgejo/workflows/tests.yml", ".github/scripts/pr_scope.sh",
    "scripts/select_tests.py",
])
def test_shared_setup_runs_everything(path: str) -> None:
    files = {**_chain(1), path: "", "tests/test_named.py": f"NAME = {path!r}\n"}
    selection = _select(files, path, "src/menhir/m1.py")
    assert selection.everything and path in selection.reason


@pytest.mark.parametrize("path", ["src/menhir/lonely.py", "deploy/new.sh", "src/menhir/prompt.md"])
def test_a_file_no_test_leads_to_runs_everything(path: str) -> None:
    selection = _select({**_chain(1), path: ""}, path, "src/menhir/m1.py")
    assert selection.everything and path in selection.reason


def test_removing_a_file_runs_everything_unless_it_was_a_test() -> None:
    assert _select(_chain(1), "src/menhir/gone.py", status="D").everything
    assert _select(_chain(1), "tests/_gone_helper.py", status="D").everything
    assert _select(_chain(1), "tests/test_gone.py", status="D").tests == []


def test_no_changes_runs_everything() -> None:
    assert _select(_chain(1)).everything


def test_the_shared_setup_it_names_exists() -> None:
    """A renamed plugin or config file must not drop out of the run-everything rule unseen."""
    root = SCRIPT.parents[1]
    named = [
        "pyproject.toml", "pytest.ini", "uv.lock", ".github/workflows/tests.yml",
        "tests/__init__.py", "tests/conftest.py", "tests/timing_files.txt",
        "tests/online_test_seconds.json",
        "tests/_falkor_query_log.py", "tests/_full_suite_guard.py", "tests/_neo4j_worker_uri.py", "tests/_selection_plugin.py",
        "tests/_shard_plugin.py", "tests/_temp_cleanup.py", "tests/_test_shard.py", *picker.OTHER_CHECKS,
    ]
    assert [path for path in named if not (root / path).is_file()] == []
    imported = picker.read_facts((root / "tests/conftest.py").read_text(encoding="utf-8")).imports
    helpers = {module.replace(".", "/") + ".py" for _, module, _, _ in imported if module.startswith("tests.")}
    assert sorted(path for path in helpers if not picker.RUN_EVERYTHING.fullmatch(path)) == []
