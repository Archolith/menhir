"""Unit tests for interactive and CLI-flag graph backend selection in `menhir setup` (#109)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from menhir.cli import app
from menhir.cli import setup as cli_setup
from menhir.cli import up as cli_up
from menhir.cli.setup import SetupError, apply_setup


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


@pytest.mark.unit
def test_apply_setup_backend_falkor_writes_env_and_is_idempotent(tmp_path: Path) -> None:
    repo = _make_checkout(tmp_path / "menhir")

    first = apply_setup(repo, configure_git_hooks=False, backend="falkor")
    env_text = (repo / ".env").read_text(encoding="utf-8")
    assert "MENHIR_GRAPH_BACKEND=falkor" in env_text
    assert f"MENHIR_FALKOR_PATH={(repo / 'menhir.rdb').resolve()}" in env_text
    assert any("MENHIR_GRAPH_BACKEND" in c for c in first)

    # Operator customizes MENHIR_FALKOR_PATH; rerunning setup without --falkor-path preserves it.
    custom_path = str((tmp_path / "custom.rdb").resolve())
    updated = env_text.replace(str((repo / "menhir.rdb").resolve()), custom_path)
    (repo / ".env").write_text(updated, encoding="utf-8")

    second = apply_setup(repo, configure_git_hooks=False, backend="falkor")
    assert second == []
    assert f"MENHIR_FALKOR_PATH={custom_path}" in (repo / ".env").read_text(encoding="utf-8")


@pytest.mark.unit
def test_apply_setup_backend_validation_errors(tmp_path: Path) -> None:
    repo = _make_checkout(tmp_path / "menhir")

    with pytest.raises(SetupError, match="cannot be combined"):
        apply_setup(repo, configure_git_hooks=False, backend="falkor", compose_neo4j=True)

    with pytest.raises(SetupError, match="drop --no-env"):
        apply_setup(repo, create_env=False, configure_git_hooks=False, backend="falkor")

    with pytest.raises(SetupError, match="--backend must be one of"):
        apply_setup(repo, configure_git_hooks=False, backend="sqlite")


@pytest.mark.unit
def test_apply_setup_backend_neo4j_writes_env(tmp_path: Path) -> None:
    repo = _make_checkout(tmp_path / "menhir")

    apply_setup(repo, configure_git_hooks=False, backend="neo4j")
    assert "MENHIR_GRAPH_BACKEND=neo4j" in (repo / ".env").read_text(encoding="utf-8")


@pytest.mark.unit
def test_cli_setup_interactive_prompts_for_backend_and_offers_falkor_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_checkout(tmp_path / "menhir")
    installed_calls: list[bool] = []

    monkeypatch.setattr(cli_setup, "_is_interactive_stdin", lambda: True)
    monkeypatch.setattr(cli_setup, "_falkor_platform_note", lambda: None)
    monkeypatch.setattr(cli_setup, "_falkor_runtime_installed", lambda: False)
    monkeypatch.setattr(cli_setup, "_install_falkor_runtime", lambda: installed_calls.append(True))
    monkeypatch.setattr(cli_up, "report_readiness", lambda _p: (None, []))
    monkeypatch.setattr(cli_up, "next_step_hint", lambda _b: "")

    result = CliRunner().invoke(
        app,
        ["setup", "--repo", str(repo), "--no-git-hooks"],
        input="falkor\ny\n",
    )
    assert result.exit_code == 0, result.output
    assert "MENHIR_GRAPH_BACKEND=falkor" in (repo / ".env").read_text(encoding="utf-8")
    assert len(installed_calls) == 1


@pytest.mark.unit
def test_cli_setup_interactive_skips_prompt_when_configured_or_compose_neo4j(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_checkout(tmp_path / "menhir")
    (repo / ".env").write_text("MENHIR_GRAPH_BACKEND=neo4j\n", encoding="utf-8")

    monkeypatch.setattr(cli_setup, "_is_interactive_stdin", lambda: True)
    monkeypatch.setattr(
        typer,
        "prompt",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("typer.prompt must not be called")),
    )
    monkeypatch.setattr(cli_up, "report_readiness", lambda _p: (None, []))
    monkeypatch.setattr(cli_up, "next_step_hint", lambda _b: "")

    res1 = CliRunner().invoke(app, ["setup", "--repo", str(repo), "--no-git-hooks"])
    assert res1.exit_code == 0, res1.output

    # Fresh repo with --compose-neo4j also skips backend prompt.
    repo2 = _make_checkout(tmp_path / "menhir2")
    res2 = CliRunner().invoke(
        app, ["setup", "--repo", str(repo2), "--no-git-hooks", "--compose-neo4j"]
    )
    assert res2.exit_code == 0, res2.output


@pytest.mark.unit
def test_cli_setup_noninteractive_falkor_prints_install_hint_when_runtime_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_checkout(tmp_path / "menhir")

    monkeypatch.setattr(cli_setup, "_is_interactive_stdin", lambda: False)
    monkeypatch.setattr(cli_setup, "_falkor_runtime_installed", lambda: False)
    monkeypatch.setattr(cli_up, "report_readiness", lambda _p: (None, []))
    monkeypatch.setattr(cli_up, "next_step_hint", lambda _b: "")

    result = CliRunner().invoke(
        app,
        ["setup", "--repo", str(repo), "--no-git-hooks", "--backend", "falkor"],
    )
    assert result.exit_code == 0, result.output
    assert 'pip install "archolith-menhir[falkor]"' in result.output
    assert "MENHIR_GRAPH_BACKEND=falkor" in (repo / ".env").read_text(encoding="utf-8")
