"""Unit coverage for the opt-in turn-capture hook (#1110)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from menhir.cli import app
from menhir.cli.hook import install_hooks, installed_capture_state, uninstall
from menhir.cli.setup import apply_setup


def _make_checkout(path: Path) -> Path:
    path.mkdir()
    (path / "pyproject.toml").write_text(
        '[project]\nname = "archolith-menhir"\n',
        encoding="utf-8",
    )
    (path / ".env.example").write_text("NEO4J_URI=bolt://localhost:7687\n", encoding="utf-8")
    hooks_dir = path / ".githooks"
    hooks_dir.mkdir()
    (hooks_dir / "pre-push").write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    return path


def _settings(repo: Path) -> dict:
    path = repo / ".claude" / "settings.local.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _prompt_commands(repo: Path) -> list[str]:
    """Every command string registered under UserPromptSubmit, in order."""
    commands: list[str] = []
    # Uninstall drops the "hooks" key once nothing is left in it.
    for entry in _settings(repo).get("hooks", {}).get("UserPromptSubmit", []):
        for hook in entry.get("hooks", []):
            commands.append(hook["command"])
    return commands


@pytest.mark.unit
def test_capture_off_by_default_installs_no_capture_command(tmp_path: Path) -> None:
    """Catches capture being installed without the operator opting in."""
    repo = _make_checkout(tmp_path / "menhir")

    _settings_path, commands = install_hooks(
        location="project", workspace="example", project_dir=repo
    )

    assert "capture" not in commands
    prompt_commands = _prompt_commands(repo)
    assert not any("--event capture" in command for command in prompt_commands)
    assert all("menhir.cli" in command for command in prompt_commands)


@pytest.mark.unit
def test_capture_on_adds_capture_after_recall_in_one_entry(tmp_path: Path) -> None:
    """Catches capture landing in a second entry, or ahead of recall, so recall is skipped."""
    repo = _make_checkout(tmp_path / "menhir")

    _settings_path, commands = install_hooks(
        location="project", workspace="example", project_dir=repo, capture_turns=True
    )

    assert "--event capture" in commands["capture"]
    entries = _settings(repo)["hooks"]["UserPromptSubmit"]
    assert len(entries) == 1
    hooks = entries[0]["hooks"]
    assert [hook["command"] for hook in hooks] == [commands["recall"], commands["capture"]]
    assert all("menhir.cli" in hook["command"] for hook in hooks)
    # Capture writes to the namespace recall reads.
    assert "--workspace example" in commands["capture"]


@pytest.mark.unit
def test_reinstall_without_a_choice_keeps_capture(tmp_path: Path) -> None:
    """Catches a plain reinstall (no --capture-turns flag) silently switching capture off."""
    repo = _make_checkout(tmp_path / "menhir")
    install_hooks(location="project", workspace="example", project_dir=repo, capture_turns=True)

    _settings_path, commands = install_hooks(location="project", workspace="example", project_dir=repo)

    assert "capture" in commands
    prompt_commands = _prompt_commands(repo)
    assert sum("--event capture" in command for command in prompt_commands) == 1


@pytest.mark.unit
def test_reinstall_without_capture_removes_it_and_keeps_third_party(tmp_path: Path) -> None:
    """Catches a reinstall that leaves the old capture command running, or wipes co-registered hooks."""
    repo = _make_checkout(tmp_path / "menhir")
    install_hooks(location="project", workspace="example", project_dir=repo, capture_turns=True)

    settings_path = repo / ".claude" / "settings.local.json"
    config = json.loads(settings_path.read_text(encoding="utf-8"))
    config["hooks"]["UserPromptSubmit"][0]["hooks"].append(
        {"type": "command", "command": "echo other"}
    )
    settings_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

    _settings_path, commands = install_hooks(
        location="project", workspace="example", project_dir=repo, capture_turns=False
    )

    prompt_commands = _prompt_commands(repo)
    assert not any("--event capture" in command for command in prompt_commands)
    assert commands["recall"] in prompt_commands
    assert "echo other" in prompt_commands


@pytest.mark.unit
def test_uninstall_removes_capture_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Catches uninstall leaving the capture command behind after the recall hooks are gone."""
    repo = _make_checkout(tmp_path / "menhir")
    install_hooks(location="project", workspace="example", project_dir=repo, capture_turns=True)
    monkeypatch.chdir(repo)

    uninstall(location="project")

    assert not any("menhir.cli" in command for command in _prompt_commands(repo))


@pytest.mark.unit
def test_apply_setup_reports_capture(tmp_path: Path) -> None:
    """Catches setup enabling capture silently, with no line telling the operator it happened."""
    repo = _make_checkout(tmp_path / "menhir")

    changes = apply_setup(repo, install_claude=True, workspace="example", capture_turns=True)

    assert "enabled turn capture (UserPromptSubmit) for counts and current values" in changes
    assert any("--event capture" in command for command in _prompt_commands(repo))


@pytest.mark.unit
def test_setup_cli_noninteractive_leaves_capture_off(tmp_path: Path) -> None:
    """Catches the non-TTY prompt defaulting capture on, or hanging waiting for an answer."""
    repo = _make_checkout(tmp_path / "menhir")

    result = CliRunner().invoke(
        app,
        [
            "setup",
            "--repo", str(repo),
            "--install-claude-hooks",
            "--workspace", "example",
            "--no-git-hooks",
            "--no-env",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Turn capture is off" in result.output
    assert not any("--event capture" in command for command in _prompt_commands(repo))


@pytest.mark.unit
def test_setup_cli_capture_flag_turns_it_on(tmp_path: Path) -> None:
    """Catches --capture-turns being accepted but not reaching the installed hook config."""
    repo = _make_checkout(tmp_path / "menhir")

    result = CliRunner().invoke(
        app,
        [
            "setup",
            "--repo", str(repo),
            "--install-claude-hooks",
            "--workspace", "example",
            "--no-git-hooks",
            "--no-env",
            "--capture-turns",
        ],
    )

    assert result.exit_code == 0, result.output
    assert any("--event capture" in command for command in _prompt_commands(repo))


@pytest.mark.unit
def test_setup_cli_noninteractive_rerun_keeps_capture(tmp_path: Path) -> None:
    """Catches a non-interactive setup rerun turning off capture the operator enabled earlier."""
    repo = _make_checkout(tmp_path / "menhir")
    base = ["setup", "--repo", str(repo), "--install-claude-hooks", "--workspace", "example",
            "--no-git-hooks", "--no-env"]
    assert CliRunner().invoke(app, [*base, "--capture-turns"]).exit_code == 0

    result = CliRunner().invoke(app, base)

    assert result.exit_code == 0, result.output
    assert "Turn capture is off" not in result.output
    assert any("--event capture" in command for command in _prompt_commands(repo))


@pytest.mark.unit
def test_malformed_settings_entries_do_not_crash_reinstall(tmp_path: Path) -> None:
    """Catches the capture check raising on hand-edited settings (null command, non-list hooks)."""
    repo = _make_checkout(tmp_path / "menhir")
    settings_path = repo / ".claude" / "settings.local.json"
    settings_path.parent.mkdir()
    settings_path.write_text(json.dumps({"hooks": {"UserPromptSubmit": [
        {"hooks": 5}, {"hooks": [{"type": "command", "command": None}]}, "junk",
    ]}}), encoding="utf-8")

    _settings_path, commands = install_hooks(location="project", workspace="example", project_dir=repo)

    assert "capture" not in commands


@pytest.mark.unit
def test_installed_capture_state_tells_first_install_from_declined(tmp_path: Path) -> None:
    """Catches setup re-asking with "yes" as the default after the operator declined capture."""
    repo = _make_checkout(tmp_path / "menhir")
    assert installed_capture_state("project", repo) is None
    install_hooks(location="project", workspace="example", project_dir=repo, capture_turns=False)
    assert installed_capture_state("project", repo) is False
    install_hooks(location="project", workspace="example", project_dir=repo, capture_turns=True)
    assert installed_capture_state("project", repo) is True
