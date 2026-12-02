"""publish-client.yml releases archolith-menhir-client on its own tags (#1156)."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
TEXT = (WORKFLOWS / "publish-client.yml").read_text(encoding="utf-8")
CLIENT = yaml.safe_load(TEXT)
SERVER = yaml.safe_load((WORKFLOWS / "publish-pypi.yml").read_text(encoding="utf-8"))


def _on(workflow: dict) -> dict:
    # PyYAML reads the bare key `on` as True.
    return workflow.get("on", workflow.get(True))


def _tags(workflow: dict) -> list[str]:
    return _on(workflow)["push"]["tags"]


def _matches(patterns: list[str], tag: str) -> bool:
    return any(fnmatch.fnmatchcase(tag, pattern) for pattern in patterns)


def _step(job: dict, name: str) -> dict:
    (step,) = [step for step in job["steps"] if step.get("name") == name]
    return step


def _code(script: str) -> list[str]:
    return [line.strip() for line in script.splitlines() if line.strip() and not line.strip().startswith("#")]


def test_client_and_server_releases_never_start_on_each_others_tags() -> None:
    client, server = _tags(CLIENT), _tags(SERVER)
    assert _matches(client, "client-v0.1.0") and not _matches(server, "client-v0.1.0")
    assert _matches(server, "v0.3.23") and not _matches(client, "v0.3.23")
    assert set(_on(CLIENT)) == {"push", "workflow_dispatch"}
    assert set(_on(CLIENT)["push"]) == {"tags"}


def test_the_client_uses_the_same_exact_commit_test_gate_as_the_server() -> None:
    name = "Require every tests.yml run for this exact SHA to be completed and green"
    client = _step(CLIENT["jobs"]["test-gate"], name)
    server = _step(SERVER["jobs"]["test-gate"], name)
    assert _code(client["run"]) == _code(server["run"])
    assert client["env"] == server["env"]
    assert CLIENT["jobs"]["build"]["needs"] == "test-gate"


def test_the_tag_must_match_the_client_version_in_both_places() -> None:
    script = _step(CLIENT["jobs"]["build"], "Require tag to match the client version")["run"]
    assert "client/pyproject.toml" in script
    assert "client/src/menhir_client/__init__.py" in script
    assert r'r"client-v([0-9]+\.[0-9]+\.[0-9]+)"' in script


def test_the_build_is_the_client_and_pypi_is_asked_about_the_client() -> None:
    build = CLIENT["jobs"]["build"]
    assert "python -m build client --outdir dist" in _step(build, "Build and inspect distributions")["run"]
    state = _step(build, "Use the published files if PyPI already has this version")["run"]
    assert "--project archolith-menhir-client" in state


def test_the_smoke_installs_the_wheel_alone_and_refuses_the_server_stack() -> None:
    smoke = _step(CLIENT["jobs"]["build"], "Smoke the installed wheel on its own")["run"]
    assert 'cd "$RUNNER_TEMP"' in smoke
    for module in ("menhir", "graphiti_core", "fastapi"):
        assert f'"{module}"' in smoke


def test_only_the_publish_job_can_mint_a_pypi_token() -> None:
    assert CLIENT["permissions"] == {"contents": "read"}
    for name, job in CLIENT["jobs"].items():
        has_token = job.get("permissions", {}).get("id-token") == "write"
        assert has_token == (name == "publish"), name
    publish = CLIENT["jobs"]["publish"]
    assert publish["environment"]["name"] == "pypi"
    assert publish["if"] == "${{ needs.build.outputs.already_published == 'false' }}"


def test_the_github_release_does_not_take_latest_from_the_server() -> None:
    script = _step(CLIENT["jobs"]["github-release"], "Create immutable release record")["run"]
    assert "--latest=false" in script and "--verify-tag" in script


def test_third_party_actions_are_pinned_to_full_commit_ids() -> None:
    uses = re.findall(r"(?m)^\s+uses: ([^\s#]+)", TEXT)
    assert uses
    for action in uses:
        _, separator, revision = action.partition("@")
        assert separator == "@" and re.fullmatch(r"[0-9a-f]{40}", revision), action
