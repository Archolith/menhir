"""The CI scope check (.github/scripts/pr_scope.sh) narrows only pull request runs it can map.

Required because a wrong verdict silently skips tests while their required checks still report
green. Each case builds a real merge commit, as GitHub checks out for a pull_request event, and runs
the script against it. What select_tests.py picks is pinned in tests/test_select_tests.py.
"""

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "pr_scope.sh"


def _bash() -> str:
    if sys.platform == "win32":
        # Git Bash, never WSL's System32 bash, which cannot see this checkout's paths the same way.
        git = shutil.which("git")
        if git:
            # git.exe lives in Git/cmd, Git/bin or Git/mingw64/bin depending on PATH.
            for cand in [Path(git).parent / "bash.exe"] + [p / "bin" / "bash.exe" for p in Path(git).parents[:3]]:
                if cand.exists():
                    return str(cand)
        pytest.skip("Git Bash not found")
    found = shutil.which("bash")
    if not found:
        pytest.skip("bash not found")
    return found


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


#: One module with a test, one without, and a test that reads the repository.
FILES = {
    "src/menhir/used.py": "X = 1\n",
    "src/menhir/unused.py": "Y = 1\n",
    "tests/test_used.py": "from menhir.used import X\n",
    "tests/test_used_online.py": "import pytest\nfrom menhir.used import X\npytestmark = pytest.mark.online\n",
    "tests/test_other.py": "Z = 1\n",
    "tests/test_census.py": "from pathlib import Path\nFILES = Path(__file__).parents[1].rglob('*.py')\n",
}
EVERYTHING = {"run": "true", "selection": ""}
SKIPPED = {"run": "false", "selection": ""}


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(repo, "add", rel)


def _merge_repo(tmp_path: Path, changed: list[str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    for rel, text in FILES.items():
        _write(repo, rel, text)
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "switch", "-q", "-c", "pr")
    for rel in changed:
        _write(repo, rel, FILES.get(rel, "") + "# changed\n")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "pr")
    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "pr")
    return repo


@pytest.fixture(scope="module")
def merged(tmp_path_factory: pytest.TempPathFactory) -> Callable[..., Path]:
    """The merge checkout for a set of changed files, built once per set; do not edit it."""

    @functools.cache
    def build(*changed: str) -> Path:
        return _merge_repo(tmp_path_factory.mktemp("merged"), list(changed))

    return build


def _scope(repo: Path, tmp_path: Path, job: str, **env: str) -> dict[str, str]:
    """The script's outputs; `selection` is replaced by the picked files, space-separated."""
    out = tmp_path / "github_output"
    out.write_text("", encoding="utf-8")
    (tmp_path / "summary").write_text("", encoding="utf-8")
    settings = {
        **os.environ,
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_HEAD_REF": "fix/x",
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "RUNNER_TEMP": str(tmp_path),
        **env,
    }
    subprocess.run([_bash(), str(SCRIPT), job], cwd=repo, env=settings, check=True, capture_output=True)
    outputs = dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines())
    if outputs["selection"]:
        picked = (tmp_path / "selected-tests.txt").read_text(encoding="utf-8")
        outputs["selection"] = " ".join(picked.split())
    return outputs


def test_a_push_runs_only_the_affected_tests_and_names_the_rest(merged: Callable[..., Path], tmp_path: Path) -> None:
    repo = merged("src/menhir/used.py")
    offline = _scope(repo, tmp_path, "offline")
    assert offline == {
        "run": "true", "selection": "tests/test_census.py tests/test_used.py tests/test_used_online.py",
    }
    assert "- `tests/test_other.py`" in (tmp_path / "summary").read_text(encoding="utf-8")
    assert _scope(repo, tmp_path, "online") == {"run": "true", "selection": "tests/test_used_online.py"}
    assert _scope(repo, tmp_path, "platform") == SKIPPED
    assert "merge queue" in (tmp_path / "summary").read_text(encoding="utf-8")


def test_a_push_that_affects_no_online_test_skips_the_online_job(merged: Callable[..., Path], tmp_path: Path) -> None:
    assert _scope(merged("tests/test_other.py"), tmp_path, "online") == SKIPPED


@pytest.mark.parametrize("changed", [
    ["docs/guide.md"], [".agent/plans/p.md"], ["CHANGELOG.md", "README.md"],
    ["docs/img/diagram.png", ".agent/mcp-tools.yaml"],
])
def test_docs_only_pr_runs_the_tests_that_read_the_repository(
    merged: Callable[..., Path], tmp_path: Path, changed: list[str]
) -> None:
    repo = merged(*changed)
    assert _scope(repo, tmp_path, "offline") == {"run": "true", "selection": "tests/test_census.py"}
    assert _scope(repo, tmp_path, "online") == SKIPPED
    assert _scope(repo, tmp_path, "platform") == SKIPPED


@pytest.mark.parametrize("changed", [
    ["src/menhir/unused.py"], ["docs/guide.md", "src/menhir/unused.py"], ["tests/fixtures/notes.md"],
    [".github/workflows/tests.yml"], ["pyproject.toml"], ["src/menhir/used.py", "tests/conftest.py"], [],
])
def test_a_change_it_cannot_map_runs_everything(
    merged: Callable[..., Path], tmp_path: Path, changed: list[str]
) -> None:
    assert _scope(merged(*changed), tmp_path, "offline") == EVERYTHING


@pytest.mark.parametrize("job", ["online", "platform"])
def test_the_other_jobs_run_everything_too(merged: Callable[..., Path], tmp_path: Path, job: str) -> None:
    assert _scope(merged("src/menhir/unused.py"), tmp_path, job) == EVERYTHING


@pytest.mark.parametrize("job", ["offline", "online", "platform"])
@pytest.mark.parametrize("env", [
    {"GITHUB_EVENT_NAME": "push"}, {"GITHUB_EVENT_NAME": "workflow_dispatch"},
    {"GITHUB_EVENT_NAME": "schedule"}, {"GITHUB_EVENT_NAME": "merge_group"}, {"GITHUB_EVENT_NAME": ""},
    {"GITHUB_HEAD_REF": "release/9.9.9"}, {"GITHUB_SERVER_URL": "https://forge.example.invalid"},
], ids=lambda env: "-".join(env.values()) or "no-event")
def test_runs_that_must_be_complete_run_everything(
    merged: Callable[..., Path], tmp_path: Path, env: dict[str, str], job: str
) -> None:
    assert _scope(merged("src/menhir/used.py"), tmp_path, job, **env) == EVERYTHING


def test_a_picker_failure_runs_everything(tmp_path: Path) -> None:
    repo = _merge_repo(tmp_path, ["src/menhir/used.py"])
    (repo / "src/menhir/used.py").write_text("def broken(:\n", encoding="utf-8")
    for job in ("offline", "online", "platform"):
        assert _scope(repo, tmp_path, job) == EVERYTHING


def test_missing_parent_fails_instead_of_skipping(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _write(repo, "README.md", "x\n")
    _git(repo, "commit", "-q", "-m", "only commit")
    with pytest.raises(subprocess.CalledProcessError):
        _scope(repo, tmp_path, "offline")


@pytest.mark.parametrize("name", [".github", ".forgejo"])
def test_every_job_names_its_scope_and_only_two_jobs_take_a_selection(name: str) -> None:
    text = (SCRIPT.parents[2] / name / "workflows" / "tests.yml").read_text(encoding="utf-8")
    assert sorted(re.findall(r"pr_scope\.sh (\w+)$", text, re.MULTILINE)) == [
        "offline", "online", "platform", "platform",
    ]
    assert text.count("TEST_SELECTION: ${{ steps.scope.outputs.selection }}") == 2
    assert text.count("bash .github/scripts/run_tests.sh") == 2


def _run_tests(tmp_path: Path, exit_code: int, selection: str) -> tuple[int, str]:
    fake = tmp_path / "bin" / "pytest"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\necho "args: $*"\nexit {exit_code}\n', encoding="utf-8", newline="\n")
    fake.chmod(0o755)
    path = f"{fake.parent}{os.pathsep}{os.environ['PATH']}"
    done = subprocess.run(
        [_bash(), str(SCRIPT.with_name("run_tests.sh")), "-v", "-m", "online and not timing"],
        env={**os.environ, "PATH": path, "TEST_SELECTION": selection}, capture_output=True, text=True,
    )
    return done.returncode, done.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="CI runs run_tests.sh on Linux only")
@pytest.mark.parametrize(("exit_code", "selection", "expected"), [
    (0, "", 0), (1, "", 1), (5, "", 5), (0, "picked.txt", 0), (1, "picked.txt", 1), (5, "picked.txt", 0),
])
def test_only_a_picked_run_may_collect_nothing(
    tmp_path: Path, exit_code: int, selection: str, expected: int
) -> None:
    code, output = _run_tests(tmp_path, exit_code, selection)
    assert code == expected
    assert output.splitlines()[0] == "args: -v -m online and not timing" + (" @picked.txt" if selection else "")
