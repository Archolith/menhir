"""Forgejo runs .forgejo/workflows/ only; its tests.yml must match GitHub's except for the artifact action."""
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# actions/upload-artifact@v4 refuses any server other than github.com; Forgejo's fork speaks the same
# protocol. GitHub cannot resolve a URL in `uses:`, so this one line has to differ.
SUBSTITUTIONS = {
    "uses: actions/upload-artifact@v4\n": "uses: https://data.forgejo.org/forgejo/upload-artifact@v4\n",
}


def test_forgejo_tests_workflow_matches_github() -> None:
    github = (REPO / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    forgejo = (REPO / ".forgejo" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    expected = github
    for old, new in SUBSTITUTIONS.items():
        expected = expected.replace(old, new)
    assert forgejo == expected, (
        "edit .github/workflows/tests.yml, copy it to .forgejo/workflows/tests.yml, and reapply "
        "the substitutions listed in this test"
    )


def test_forgejo_runs_only_the_tests_workflow() -> None:
    # The release workflows depend on GitHub attestations and ghcr.io; they stay GitHub-only.
    names = sorted(p.name for p in (REPO / ".forgejo" / "workflows").iterdir())
    assert names == ["tests.yml"]
