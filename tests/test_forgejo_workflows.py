"""Forgejo runs .forgejo/workflows/ only; its tests.yml must stay identical to GitHub's."""
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_forgejo_tests_workflow_matches_github() -> None:
    github = (REPO / ".github" / "workflows" / "tests.yml").read_bytes()
    forgejo = (REPO / ".forgejo" / "workflows" / "tests.yml").read_bytes()
    assert forgejo == github, "edit .github/workflows/tests.yml and copy it to .forgejo/workflows/tests.yml"


def test_forgejo_runs_only_the_tests_workflow() -> None:
    # The release workflows depend on GitHub attestations and ghcr.io; they stay GitHub-only.
    names = sorted(p.name for p in (REPO / ".forgejo" / "workflows").iterdir())
    assert names == ["tests.yml"]
