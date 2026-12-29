"""Forgejo runs .forgejo/workflows/ only; its tests.yml must match GitHub's except for the artifact action."""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# actions/upload-artifact@v4 and download-artifact@v4 refuse any server other than github.com; Forgejo's forks speak the same
# protocol. GitHub cannot resolve a URL in `uses:`, so this one line has to differ.
SUBSTITUTIONS = {
    "uses: actions/upload-artifact@v4\n": "uses: https://data.forgejo.org/forgejo/upload-artifact@v4\n",
    "uses: actions/download-artifact@v4\n": "uses: https://data.forgejo.org/forgejo/download-artifact@v4\n",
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


def test_every_artifact_action_has_a_forgejo_fork() -> None:
    github = (REPO / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    used = {line.strip() + "\n" for line in github.splitlines() if "-artifact@" in line}
    assert used, "the workflow no longer uses artifact actions"
    assert sorted(used - set(SUBSTITUTIONS)) == []


def test_the_falkor_query_check_expects_one_artifact_per_online_shard() -> None:
    github = (REPO / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    online = github[github.index("\n  online-shard:") :]
    matrix = re.search(r'shard: \[((?:"\d+/\d+",? ?)+)\]', online)
    assert matrix, "online-shard matrix not found"
    shards = re.findall(r'"\d+/(\d+)"', matrix.group(1))
    expected = re.search(r"EXPECTED_SHARDS: (\d+)", github)
    assert expected, "online-tests no longer counts the FalkorDB query artifacts"
    assert {int(total) for total in shards} == {len(shards)} == {int(expected.group(1))}


def test_forgejo_runs_only_the_tests_workflow() -> None:
    # The release workflows depend on GitHub attestations and ghcr.io; they stay GitHub-only.
    names = sorted(p.name for p in (REPO / ".forgejo" / "workflows").iterdir())
    assert names == ["tests.yml"]
