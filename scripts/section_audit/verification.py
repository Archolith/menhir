"""Attach local results or matching GitHub Actions evidence to an inert audit snapshot."""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any

from scripts.select_tests import Facts, ImportGraph, read_facts

from .inventory import GitEvidenceError, Inventory

_WORKFLOW = ".github/workflows/tests.yml"
_CONFIG = {_WORKFLOW, "pyproject.toml", "uv.lock", "pytest.ini", "setup.cfg", "tox.ini"}
_STAMP = r"\d{4}-\d\d-\d\dT[\d:.]+Z "
_CHECKOUT = re.compile(
    rf"^{_STAMP}\[command\][^\n]* log -1 --format=%H\r?\n{_STAMP}([a-f0-9]{{40}})\r?$",
    re.MULTILINE,
)


def dependencies(inv: Inventory, node: str) -> list[str]:
    """Resolve imports from committed blobs, even when the checkout is dirty."""
    path, sep, case = node.partition("::")
    if (
        not inv.ref
        or not sep
        or not case
        or not path.startswith("tests/")
        or not path.endswith(".py")
    ):
        raise GitEvidenceError(
            "use --ref HEAD and a full tests/file.py::test_name node ID"
        )
    if path not in inv.blobs or not node.isprintable():
        raise GitEvidenceError(
            "test must be tracked at the reviewed commit and have a printable ID"
        )
    paths = sorted(p for p in inv.blobs if p.endswith(".py"))
    try:
        objects = subprocess.run(
            ["git", "-C", str(inv.root), "cat-file", "--batch"],
            input="".join(inv.blobs[p] + "\n" for p in paths).encode(),
            check=True,
            capture_output=True,
        ).stdout
        facts = {}
        offset = 0
        for name in paths:
            end = objects.index(b"\n", offset)
            size = int(objects[offset:end].split()[2])
            offset = end + 1
            # Filename literals in test data (e.g. "main.py") are not imports.
            source = objects[offset : offset + size].decode("utf-8-sig")
            facts[name] = Facts(imports=read_facts(source).imports)
            offset += size + 1
    except (
        OSError,
        subprocess.CalledProcessError,
        ValueError,
        IndexError,
        SyntaxError,
    ) as exc:
        raise GitEvidenceError(
            "could not resolve imports at the reviewed commit"
        ) from exc
    graph = ImportGraph(inv.blobs, facts)
    pending = [path, *(_CONFIG.intersection(inv.blobs))]
    # Shared conftests define fixtures for every backend. Pin their direct
    # inputs without following unused fixtures into the entire application.
    fixtures = {
        p
        for p in paths
        if p.split("/")[-1] == "conftest.py"
        and path.startswith(p.removesuffix("conftest.py"))
    }
    shared = set(fixtures)
    for fixture in fixtures:
        shared.update(graph.targets[fixture])
    seen: set[str] = set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        pending.extend(graph.targets.get(name, ()))
        parts = name.split("/")
        for i in range(1, len(parts)):
            init = "/".join([*parts[:i], "__init__.py"])
            if init in inv.blobs:
                pending.append(init)
    return sorted(seen | shared)


def _api(endpoint: str) -> str:
    try:
        return subprocess.run(
            ["gh", "api", "--hostname", "github.com", endpoint],
            capture_output=True,
            timeout=30,
            check=True,
        ).stdout.decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitEvidenceError(
            "GitHub unavailable. Check gh authentication and network access."
        ) from exc


def _result(log: str, node: str) -> tuple[str, str] | None:
    """Credit only one exact pass after one checkout. Preserve explicit failures."""
    commits = list(_CHECKOUT.finditer(log))
    status = r"(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS|RERUN)"
    exact = re.escape(node)
    # xdist reports the outcome first, serial pytest prints the node first.
    outcomes = list(
        re.finditer(
            rf"^{_STAMP}(?:\[gw\d+\] +\[ *\d+%\] +)?{status} {exact}[ \t]*\r?$",
            log,
            re.MULTILINE,
        )
    )
    outcomes.extend(
        re.finditer(
            rf"^{_STAMP}{exact} +{status} +\[ *\d+%\][ \t]*\r?$", log, re.MULTILINE
        )
    )
    if not outcomes:
        return None
    if len(commits) != 1 or any(m.start() < commits[0].end() for m in outcomes):
        raise GitEvidenceError("cannot identify a unique checkout before the test")
    sha = commits[0].group(1)
    if any(m.group(1) == "FAILED" for m in outcomes):
        return sha, "FAILED"
    return sha, outcomes[0].group(1) if len(outcomes) == 1 else "ambiguous"


def _search(record: dict[str, Any], node: str, job_prefix: str) -> dict[str, str]:
    repo = record["repository"]
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise GitEvidenceError("configure a GitHub origin for CI evidence")
    api = f"repos/{repo}"
    expected = {item["path"]: item["blob"] for item in record["evidence"]["files"]}
    if _WORKFLOW not in expected:
        raise GitEvidenceError("tests workflow missing from the pinned snapshot")
    runs = json.loads(
        _api(f"{api}/actions/workflows/tests.yml/runs?status=completed&per_page=10")
    )
    for run in runs["workflow_runs"]:
        if (
            run["path"] != _WORKFLOW
            or (run.get("head_repository") or {}).get("full_name") != repo
        ):
            continue
        run_id = int(run["id"])
        jobs = json.loads(_api(f"{api}/actions/runs/{run_id}/jobs?per_page=100"))
        for job in jobs["jobs"]:
            if not job["name"].startswith(job_prefix) or job["conclusion"] not in (
                "success",
                "failure",
            ):
                continue
            job_id = int(job["id"])
            result = _result(_api(f"{api}/actions/jobs/{job_id}/logs"), node)
            if result is None:
                continue
            sha, outcome = result
            if sha != record["reviewed_commit"]:
                tree = json.loads(_api(f"{api}/git/trees/{sha}?recursive=1"))
                if tree["truncated"]:
                    continue
                blobs = {
                    f["path"]: f["sha"] for f in tree["tree"] if f["type"] == "blob"
                }
                if any(blobs.get(p) != oid for p, oid in expected.items()):
                    continue
            url = f"https://github.com/{repo}/actions/runs/{run_id}/job/{job_id}"
            command = f"pytest -v {node} ({job['name']}, {sha}, {url})"
            if outcome == "FAILED":
                return {"command": command, "result": "fail"}
            if outcome != "PASSED" or job["conclusion"] != "success":
                raise GitEvidenceError(
                    f"matching CI job reported {outcome} ({job['conclusion']}) at {url}"
                )
            return {
                "command": command,
                "result": "pass",
                "verification": "verified-ci",
            }
    raise GitEvidenceError(
        "no equivalent test pass in the last ten completed tests runs"
    )


def attach_result(
    record: dict[str, Any], node: str, local: str, job_prefix: str
) -> None:
    """A failed assertion cannot be replaced by an older CI pass."""
    item = {"command": f"pytest {node}", "result": local}
    if local == "pass":
        item["verification"] = "verified-local"
    elif local == "blocked":
        if not job_prefix.strip():
            raise GitEvidenceError(
                "supply --ci-job with the required CI job name or prefix"
            )
        try:
            item = _search(record, node, job_prefix)
        except (
            GitEvidenceError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
        ) as exc:
            reason = (
                str(exc)
                if isinstance(exc, GitEvidenceError)
                else "invalid GitHub response"
            )
            record["unknowns"].append(
                f"Local execution blocked for {node}. CI lookup: {reason}"
            )
            item.update(result="not_run", verification="blocked")
        else:
            record["evidence"]["configurations"].append(
                f"Local execution blocked for {node}. Checked GitHub Actions."
            )
    record["evidence"]["test_results"].append(item)
