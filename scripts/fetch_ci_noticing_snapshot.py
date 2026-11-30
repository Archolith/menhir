"""Snapshot GitHub Actions workflow/job durations into an identifier-only JSONL file.

Read-only helper for P0 noticing replay (``scripts/replay_noticing.py --ci-log``).
Calls ``gh api`` to fetch completed workflow runs and their jobs, then writes
only identifier-shaped and numeric fields (never commit messages, actor names,
raw branch names, or log output).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


#: Per-call timeout for ``gh api`` so a stalled network cannot hang the snapshot.
_GH_TIMEOUT_SECONDS = 60

#: Safety bound on job pages per run (100 jobs per page).
_MAX_JOB_PAGES = 20


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        return datetime.fromisoformat(text).astimezone(UTC)
    except ValueError:
        return None


def _branch_kind(head_branch: str | None, event: str | None) -> str:
    if event == "pull_request":
        return "pr"
    if head_branch in {"main", "master"}:
        return "main"
    return "other"


def _branch_token(head_branch: Any) -> str | None:
    """Opaque per-branch key; the raw branch name never enters the snapshot."""
    if not isinstance(head_branch, str) or not head_branch.strip():
        return None
    return hashlib.sha256(head_branch.strip().encode("utf-8")).hexdigest()[:16]


def _attempt(job_attempt: Any, run_attempt: Any) -> int:
    for raw in (job_attempt, run_attempt):
        try:
            if raw is not None and int(raw) >= 1:
                return int(raw)
        except (TypeError, ValueError):
            continue
    return 1


def _gh_api_json(endpoint: str) -> Any:
    try:
        proc = subprocess.run(
            ["gh", "api", endpoint],
            capture_output=True,
            text=True,
            check=False,
            timeout=_GH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"gh api {endpoint} timed out after {_GH_TIMEOUT_SECONDS}s") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"gh api {endpoint} failed ({proc.returncode}): {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def extract_job_records(
    *,
    repo: str,
    run: dict[str, Any],
    jobs: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build identifier-only JSONL records from a GitHub Actions run + jobs payload."""
    workflow_name = str(run.get("name") or run.get("path") or "workflow")
    if workflow_name.endswith((".yml", ".yaml")):
        workflow_name = Path(workflow_name).stem
    run_id = str(run.get("id", "0"))
    event = str(run.get("event") or "unknown")
    bkind = _branch_kind(run.get("head_branch"), event)

    records: list[dict[str, Any]] = []
    for job in jobs:
        if job.get("status") != "completed":
            continue
        started = _parse_iso(job.get("started_at"))
        completed = _parse_iso(job.get("completed_at"))
        if started is None or completed is None:
            continue
        duration_ms = max(0, int((completed - started).total_seconds() * 1000))
        records.append(
            {
                "repo": repo,
                "workflow": workflow_name,
                "job": str(job.get("name") or "job"),
                "run_id": run_id,
                "job_id": str(job.get("id", "0")),
                "started_at": started.isoformat(),
                "completed_at": completed.isoformat(),
                "duration_ms": duration_ms,
                "conclusion": str(job.get("conclusion") or "unknown"),
                "event": event,
                "branch_kind": bkind,
                "branch_token": _branch_token(run.get("head_branch")),
                "run_attempt": _attempt(job.get("run_attempt"), run.get("run_attempt")),
            }
        )
    return records


def fetch_ci_snapshot(
    *,
    repo: str,
    out_path: Path,
    days: int = 30,
    max_runs: int = 100,
) -> int:
    cutoff = datetime.now(UTC) - timedelta(days=days)
    per_page = min(100, max_runs)
    collected_runs: list[dict[str, Any]] = []
    page = 1
    while len(collected_runs) < max_runs:
        payload = _gh_api_json(
            f"repos/{repo}/actions/runs?status=completed&per_page={per_page}&page={page}"
        )
        runs = payload.get("workflow_runs") or []
        if not runs:
            break
        reached_cutoff = False
        for run in runs:
            created = _parse_iso(run.get("created_at"))
            if created is not None and created < cutoff:
                reached_cutoff = True
                break
            collected_runs.append(run)
            if len(collected_runs) >= max_runs:
                break
        if reached_cutoff or len(runs) < per_page:
            break
        page += 1

    all_records: list[dict[str, Any]] = []
    for run in collected_runs:
        run_id = run.get("id")
        if not run_id:
            continue
        jobs: list[dict[str, Any]] = []
        for job_page in range(1, _MAX_JOB_PAGES + 1):
            jobs_payload = _gh_api_json(
                f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&page={job_page}"
            )
            page_jobs = jobs_payload.get("jobs") or []
            jobs.extend(page_jobs)
            if len(page_jobs) < 100:
                break
        all_records.extend(extract_job_records(repo=repo, run=run, jobs=jobs))

    all_records.sort(key=lambda r: (r["completed_at"], r["run_id"], r["job_id"]))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic write: temp file in the same directory, then os.replace over the destination.
    fd, tmp_name = tempfile.mkstemp(prefix=f".{out_path.name}.", suffix=".tmp", dir=out_path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            for rec in all_records:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
        os.replace(tmp_name, out_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return len(all_records)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch GitHub Actions job durations for P0 noticing replay.")
    parser.add_argument("--repo", default="Archolith/menhir", help="GitHub owner/repo (default: Archolith/menhir).")
    parser.add_argument("--days", type=int, default=30, help="Lookback window in days (default: 30).")
    parser.add_argument("--max-runs", type=int, default=300, help="Maximum completed runs to inspect (default: 300).")
    parser.add_argument("--out", type=Path, required=True, help="Output JSONL path.")
    args = parser.parse_args(argv)

    count = fetch_ci_snapshot(repo=args.repo, out_path=args.out, days=args.days, max_runs=args.max_runs)
    print(f"Wrote {count} CI job record(s) to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
