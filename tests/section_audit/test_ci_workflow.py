"""Text-level contract for the report-only section-audit CI job (no yaml library)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = (ROOT / ".github" / "workflows" / "tests.yml", ROOT / ".forgejo" / "workflows" / "tests.yml")


def _jobs(text: str) -> dict[str, str]:
    lines = text.splitlines()
    start = lines.index("jobs:")
    jobs: dict[str, list[str]] = {}
    current: str | None = None
    for line in lines[start + 1 :]:
        match = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if match:
            current = match.group(1)
            jobs[current] = [line]
        elif current is not None:
            jobs[current].append(line)
    return {name: "\n".join(body) for name, body in jobs.items()}


@pytest.mark.parametrize("path", WORKFLOWS, ids=("github", "forgejo"))
def test_section_audit_job_is_report_only(path: Path) -> None:
    jobs = _jobs(path.read_text(encoding="utf-8"))
    assert "section-audit" in jobs
    block = jobs["section-audit"]
    assert "contents: read" in block
    assert "fetch-depth: 0" in block
    assert "path: menhir" in block
    assert "if: github.event_name != 'schedule' && !inputs.e2e_only" in block
    assert re.search(r"ci-report\s+--event-name\s+\"\$\{\{ github\.event_name \}\}\"", block)
    assert '--event-path "$GITHUB_EVENT_PATH"' in block
    assert "secrets." not in block
    assert not re.search(r"^    needs:", block, re.MULTILINE)
    assert "continue-on-error" not in block


@pytest.mark.parametrize("path", WORKFLOWS, ids=("github", "forgejo"))
def test_no_job_depends_on_section_audit(path: Path) -> None:
    for name, block in _jobs(path.read_text(encoding="utf-8")).items():
        if name == "section-audit":
            continue
        for needs in re.findall(r"^    needs:\s*(.*(?:\n      - .*)*)", block, re.MULTILINE):
            assert "section-audit" not in needs, f"{name} needs section-audit"
