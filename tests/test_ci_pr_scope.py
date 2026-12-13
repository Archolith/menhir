"""The CI docs-only scope check (.github/scripts/pr_scope.sh) skips tests only for docs-only PRs.

Required because a wrong "docs-only" verdict silently skips the online and cross-platform jobs while
their required checks still report green. Each case builds a real merge commit, as GitHub checks out
for a pull_request event, and runs the script against it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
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


def _merge_repo(tmp_path: Path, changed: list[str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "switch", "-q", "-c", "pr")
    for rel in changed:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("changed\n", encoding="utf-8")
        _git(repo, "add", rel)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "pr")
    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "pr")
    return repo


def _scope(repo: Path, tmp_path: Path, event: str = "pull_request") -> str:
    out = tmp_path / "github_output"
    out.write_text("", encoding="utf-8")
    env = {**os.environ, "GITHUB_EVENT_NAME": event, "GITHUB_OUTPUT": str(out)}
    subprocess.run([_bash(), str(SCRIPT)], cwd=repo, env=env, check=True, capture_output=True)
    return out.read_text(encoding="utf-8").strip()


@pytest.mark.parametrize("changed", [
    ["docs/guide.md"], [".agent/plans/p.md"], ["CHANGELOG.md", "README.md"],
    ["docs/img/diagram.png", ".agent/mcp-tools.yaml"],
])
def test_docs_only_pr_skips(tmp_path: Path, changed: list[str]) -> None:
    assert _scope(_merge_repo(tmp_path, changed), tmp_path) == "code=false"


@pytest.mark.parametrize("changed", [
    ["src/menhir/x.py"], ["docs/guide.md", "src/menhir/x.py"], ["tests/fixtures/notes.md"],
    [".github/workflows/tests.yml"], ["pyproject.toml"], ["scripts/release.py"], [],
])
def test_anything_else_runs_everything(tmp_path: Path, changed: list[str]) -> None:
    assert _scope(_merge_repo(tmp_path, changed), tmp_path) == "code=true"


@pytest.mark.parametrize("event", ["push", "workflow_dispatch", "schedule", "merge_group", ""])
def test_non_pr_events_run_everything(tmp_path: Path, event: str) -> None:
    assert _scope(_merge_repo(tmp_path, ["docs/guide.md"]), tmp_path, event=event) == "code=true"


def test_missing_parent_fails_instead_of_skipping(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "only commit")
    with pytest.raises(subprocess.CalledProcessError):
        _scope(repo, tmp_path)
