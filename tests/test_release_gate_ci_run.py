"""All three release checks need the whole test suite to have run on the exact commit.

Required because `tests` runs that skip almost everything still end green: a pull request run covers
only the affected tests, and a nightly or `e2e_only` run covers only stdio-e2e. Every case below runs
against scripts/release.py and against the test-gate step of both publish workflows.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
_SPEC = importlib.util.spec_from_file_location("release_gate_ci_run", ROOT / "scripts" / "release.py")
assert _SPEC is not None and _SPEC.loader is not None
release = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = release  # dataclasses resolve annotations through sys.modules
_SPEC.loader.exec_module(release)
gate = sys.modules["release_test_gate"]

SHA = "a" * 40
STEP = "Require the whole test suite to have passed on this exact SHA"
# As GitHub reports them: a skipped matrix job keeps its unexpanded name.
STDIO_ONLY = {
    "stdio-e2e": "success", "lint": "skipped", "quality-ratchet": "skipped", "offline-tests": "skipped",
    "offline-tests (${{ matrix.os }}, py${{ matrix.python }})": "skipped",
    "offline-shard (windows-latest, py3.12, ${{ matrix.shard }})": "skipped",
    "offline-tests (windows-latest, py3.12)": "skipped",
    "online-shard (${{ matrix.shard }})": "skipped", "online-tests": "skipped", "section-audit": "skipped",
}
FULL = {
    **dict.fromkeys(gate.FULL_SUITE_JOBS, "success"),
    **{f"online-shard ({n}/4)": "success" for n in range(1, 5)},
    "section-audit": "success", "stdio-e2e": "skipped",
}


def _run(event: str, jobs: dict[str, str], conclusion: str = "success") -> dict[str, Any]:
    return {"event": event, "status": "completed", "conclusion": conclusion, "jobs": jobs}


NIGHTLY = _run("schedule", STDIO_ONLY)
E2E_ONLY = _run("workflow_dispatch", STDIO_ONLY)
PARTIAL_PR = _run("pull_request", FULL)  # every check reports green on a partial run
QUEUE = _run("merge_group", FULL)

REFUSED = {
    "no run at all": ([], "never ran"),
    "nightly only": ([NIGHTLY], "offline-tests: skipped"),
    "e2e_only only": ([E2E_ONLY], "offline-tests (ubuntu-latest, py3.13): missing"),
    "pull request only": ([PARTIAL_PR], "is a pull request run"),
    "every partial kind together": ([NIGHTLY, E2E_ONLY, PARTIAL_PR], "never ran"),
    "a required job is missing": (
        [_run("push", {k: v for k, v in FULL.items() if k != "online-tests"})], "online-tests: missing",
    ),
    "a full run is red": ([_run("push", {**FULL, "lint": "failure"}, "failure")], "not green"),
    "a full run was cancelled": ([QUEUE, _run("push", {}, "cancelled")], "not green"),
    "a red nightly beside a full run": ([QUEUE, _run("schedule", STDIO_ONLY, "failure")], "not green"),
}
ACCEPTED = {
    "merge queue": [QUEUE],
    "push": [_run("push", FULL)],
    "manual full run": [_run("workflow_dispatch", {**FULL, "stdio-e2e": "success"})],
    "full run beside every partial kind": [NIGHTLY, E2E_ONLY, PARTIAL_PR, QUEUE],
}


def _numbered(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**run, "databaseId": n, "url": f"https://x/{n}"} for n, run in enumerate(runs, 1)]


def _answer(runs: list[dict[str, Any]], command: tuple[str, ...]) -> Any:
    """What `gh run list` or `gh run view <id> --json jobs` prints for these runs."""
    if command[:2] == ("run", "list"):
        assert command[command.index("--commit") + 1] == SHA
        return [{k: v for k, v in run.items() if k != "jobs"} for run in runs]
    assert command[:2] == ("run", "view")
    jobs = runs[int(command[2]) - 1]["jobs"]
    return {"jobs": [{"name": name, "conclusion": conclusion} for name, conclusion in jobs.items()]}


def _ask_release_script(
    runs: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[bool, str]:
    monkeypatch.setattr(release, "gh_json", lambda *command: _answer(runs, command))
    try:
        return True, release.check_ci(release.Context(tag="v9.9.9", version="9.9.9", head=SHA))
    except release.CheckFailed as error:
        return False, str(error)


_FAKE_GH = f"""#!{sys.executable}
import json, os, sys
runs = json.load(open(os.environ["FAKE_RUNS"], encoding="utf-8"))
command = sys.argv[1:]
if command[:2] == ["run", "list"]:
    assert command[command.index("--commit") + 1] == {SHA!r}
    print(json.dumps([{{k: v for k, v in run.items() if k != "jobs"}} for run in runs]))
else:
    jobs = runs[int(command[2]) - 1]["jobs"]
    print(json.dumps({{"jobs": [{{"name": n, "conclusion": c}} for n, c in jobs.items()]}}))
"""


def _ask_workflow(name: str) -> Callable[..., tuple[bool, str]]:
    """Run the workflow's own gate step, with `gh` and `git` replaced on PATH."""

    def ask(runs: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[bool, str]:
        if sys.platform == "win32" or not shutil.which("bash"):
            pytest.skip("the publish workflows run on Linux")
        tools = tmp_path / "bin"
        tools.mkdir()
        (tools / "gh").write_text(_FAKE_GH, encoding="utf-8")
        (tools / "git").write_text(f"#!/bin/sh\necho '{SHA}\trefs/tags/v9.9.9'\n", encoding="utf-8")
        (tools / "python3").symlink_to(sys.executable)
        for tool in ("gh", "git"):
            (tools / tool).chmod(0o755)
        (tmp_path / "runs.json").write_text(json.dumps(runs), encoding="utf-8")
        steps = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))["jobs"]["test-gate"]["steps"]
        (script,) = [step["run"] for step in steps if step.get("name") == STEP]
        env = {
            **os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "FAKE_RUNS": str(tmp_path / "runs.json"), "GH_TOKEN": "x", "RELEASE_REF": "refs/tags/v9.9.9",
            "GITHUB_REPOSITORY": "o/r",
        }
        done = subprocess.run(
            ["bash", "-e", "-c", script], cwd=ROOT, env=env, capture_output=True, text=True, timeout=50
        )
        assert done.returncode in (0, 1), done.stderr
        return done.returncode == 0, done.stdout + done.stderr

    return ask


CHECKS = {
    "release.py": _ask_release_script,
    "publish-pypi.yml": _ask_workflow("publish-pypi.yml"),
    "publish-client.yml": _ask_workflow("publish-client.yml"),
}


@pytest.mark.parametrize("check", CHECKS)
@pytest.mark.parametrize("case", REFUSED)
def test_a_commit_without_a_full_green_run_is_refused(
    case: str, check: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs, reason = REFUSED[case]
    passed, output = CHECKS[check](_numbered(runs), tmp_path, monkeypatch)
    assert not passed, output
    assert reason in output


@pytest.mark.parametrize("check", CHECKS)
@pytest.mark.parametrize("case", ACCEPTED)
def test_one_full_green_run_is_enough(
    case: str, check: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = _numbered(ACCEPTED[case])
    passed, output = CHECKS[check](runs, tmp_path, monkeypatch)
    assert passed, output
    assert runs[-1]["url"] in output


def test_it_waits_for_running_tests_and_then_gives_up() -> None:
    running = _numbered([{**QUEUE, "status": "in_progress", "conclusion": None}])
    finished = _numbered([QUEUE])
    listings = [running, running, finished]
    slept: list[float] = []

    def gh_json(*command: str) -> Any:
        return _answer(listings.pop(0) if command[1] == "list" else finished, command)

    ask = {"timeout": 600, "sleep": slept.append, "log": lambda line: None}
    assert gate.require_full_run(SHA, gh_json, **ask) == "https://x/1"
    assert len(slept) == 2
    with pytest.raises(gate.NotTested, match="timed out"):
        gate.require_full_run(SHA, lambda *command: _answer(running, command), **ask)


def _job_names(job_id: str, job: dict[str, Any]) -> list[str]:
    name = job.get("name", job_id)
    names = []
    for entry in job.get("strategy", {}).get("matrix", {}).get("include", [{}]):
        names.append(re.sub(r"\$\{\{ matrix\.(\w+) \}\}", lambda m, e=entry: str(e.get(m[1], m[0])), name))
    return names


def test_the_full_suite_list_matches_the_workflow() -> None:
    """A new, renamed or dropped test job must be reflected in the gate."""
    jobs = yaml.safe_load((WORKFLOWS / "tests.yml").read_text(encoding="utf-8"))["jobs"]
    shards = {jobs[j]["needs"] for j in jobs if "needs" in jobs[j]}
    counted = set(jobs) - shards - {"section-audit", "stdio-e2e"}  # report-only; not in the merge queue
    assert sorted(name for j in counted for name in _job_names(j, jobs[j])) == sorted(gate.FULL_SUITE_JOBS)
    assert shards == {"offline-tests-windows-shard", "online-shard"}
