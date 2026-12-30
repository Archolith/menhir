#!/usr/bin/env python3
"""Refuse a release unless the whole test suite ran and passed on its exact commit.

scripts/release.py and the test-gate jobs of publish-pypi.yml and publish-client.yml all call this,
so the three cannot drift. A green `tests` run is not enough on its own:

- a pull request run covers only the affected tests, and tests a merge commit, not this one;
- a nightly run, and a manual run with `e2e_only`, skip every job but stdio-e2e and still end green.

So every run on the commit must be green, and in at least one of them every job in FULL_SUITE_JOBS
must have run and succeeded.

    python scripts/release_test_gate.py --repo Archolith/menhir --sha <commit>

Standard library and the GitHub CLI only: the publish workflows run it before installing anything.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from collections.abc import Callable
from typing import Any

#: The jobs of tests.yml that together run the whole suite. `online-tests` and the Windows job
#: succeed only when all their shards did. stdio-e2e is not among them: it runs on release pull
#: requests, nightly and by hand, never in the merge queue.
FULL_SUITE_JOBS = (
    "lint",
    "quality-ratchet",
    "offline-tests",
    "offline-tests (ubuntu-latest, py3.13)",
    "offline-tests (windows-latest, py3.12)",
    "online-tests",
)
POLL_SECONDS = 30
RUN_FIELDS = "databaseId,status,conclusion,event,url"

GhJson = Callable[..., Any]


class NotTested(Exception):
    """The commit has no complete, green test run."""


def full_suite_gaps(jobs: list[dict[str, Any]]) -> list[str]:
    """What keeps a run's jobs from being a full pass; empty when the whole suite passed."""
    gaps = []
    for name in FULL_SUITE_JOBS:
        conclusions = [str(job.get("conclusion")) for job in jobs if job.get("name") == name]
        if not conclusions:
            gaps.append(f"{name}: missing")
        elif any(conclusion != "success" for conclusion in conclusions):
            gaps.append(f"{name}: {', '.join(conclusions)}")
    return gaps


def full_run_url(runs: list[dict[str, Any]], sha: str, gh_json: GhJson) -> str:
    """The URL of a finished run of the whole suite, or NotTested saying what is missing."""
    failed = [run for run in runs if run["conclusion"] != "success"]
    if failed:
        listed = ", ".join(f"{run['conclusion']} {run['url']}" for run in failed)
        raise NotTested(f"tests.yml is not green on {sha[:8]}: {listed}")
    seen = []
    for run in runs:
        if run["event"] == "pull_request":
            seen.append(f"{run['url']} is a pull request run, which can cover only the affected tests")
            continue
        # The jobs of the run's latest attempt, which is also what its status describes.
        gaps = full_suite_gaps(gh_json("run", "view", str(run["databaseId"]), "--json", "jobs")["jobs"])
        if not gaps:
            return str(run["url"])
        seen.append(f"{run['url']} ({run['event']}) did not run everything: {'; '.join(gaps)}")
    raise NotTested("\n".join([
        f"the whole test suite never ran on {sha[:8]}. Start it on a branch or tag at that commit with",
        "`gh workflow run tests.yml --ref <branch or tag>`",
        *seen,
    ]))


def require_full_run(
    sha: str,
    gh_json: GhJson,
    *,
    timeout: float,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
) -> str:
    """Wait for the commit's `tests` runs to finish; return a full green run's URL or raise NotTested."""
    waited = 0.0
    while True:
        runs = gh_json("run", "list", "--commit", sha, "--workflow", "tests", "--limit", "100", "--json", RUN_FIELDS)
        pending = [run for run in runs if run["status"] != "completed"]
        if not pending:
            return full_run_url(runs, sha, gh_json)
        if waited >= timeout:
            raise NotTested(f"timed out waiting for tests.yml on {sha[:8]}")
        log(f"tests.yml still running on {sha[:8]} ({len(pending)} of {len(runs)} pending) ...")
        sleep(POLL_SECONDS)
        waited += POLL_SECONDS


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--sha", required=True, help="the full commit id")
    parser.add_argument("--timeout", type=float, default=30 * 60, help="seconds to wait for running tests")
    args = parser.parse_args(argv)

    def gh_json(*command: str) -> Any:
        done = subprocess.run(["gh", *command, "--repo", args.repo], check=True, stdout=subprocess.PIPE, text=True)
        return json.loads(done.stdout)

    try:
        url = require_full_run(args.sha, gh_json, timeout=args.timeout)
    except NotTested as error:
        # %0A keeps every line inside the one GitHub annotation.
        print("::error::" + str(error).replace("\n", "%0A"))
        return 1
    print(f"The whole test suite passed on {args.sha}: {url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
