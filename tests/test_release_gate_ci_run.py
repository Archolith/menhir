"""The release gate counts only complete `tests` runs, never a partial pull request run."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import release  # noqa: E402

SHA = "a" * 40


def _run(event: str, conclusion: str = "success") -> dict[str, str]:
    return {"status": "completed", "conclusion": conclusion, "url": f"https://x/{event}", "event": event}


def _check(monkeypatch: pytest.MonkeyPatch, *runs: dict[str, str]) -> str:
    monkeypatch.setattr(release, "gh_json", lambda *args: list(runs))
    return release.check_ci(release.Context(tag="v9.9.9", version="9.9.9", head=SHA))


@pytest.mark.parametrize("events", [["merge_group"], ["push"], ["pull_request", "merge_group"]])
def test_a_green_complete_run_passes(monkeypatch: pytest.MonkeyPatch, events: list[str]) -> None:
    assert f"{len(events)} tests.yml run(s) green" in _check(monkeypatch, *map(_run, events))


@pytest.mark.parametrize("events", [[], ["pull_request"], ["pull_request", "pull_request"]])
def test_no_complete_run_refuses(monkeypatch: pytest.MonkeyPatch, events: list[str]) -> None:
    with pytest.raises(release.CheckFailed, match="no complete `tests` workflow run"):
        _check(monkeypatch, *map(_run, events))


def test_a_red_pull_request_run_still_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(release.CheckFailed, match="not green"):
        _check(monkeypatch, _run("pull_request", "failure"), _run("push"))


def test_the_publish_workflow_asks_for_a_complete_run() -> None:
    text = (ROOT / ".github" / "workflows" / "publish-pypi.yml").read_text(encoding="utf-8")
    assert "--workflow tests --json status,conclusion,event)" in text
    assert """complete=$(jq '[.[] | select(.event != "pull_request")] | length' <<< "$runs")""" in text
    assert 'if [ "$complete" -eq 0 ]; then' in text
