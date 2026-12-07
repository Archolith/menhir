"""Unit and setup-to-readiness tests for interactive and CLI-flag graph backend selection (#109)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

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
def test_apply_setup_backend_falkor_uses_state_dir_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_checkout(tmp_path / "menhir")
    state = tmp_path / "menhir-state"
    monkeypatch.setenv("MENHIR_STATE_DIR", str(state))

    first = apply_setup(repo, configure_git_hooks=False, backend="falkor")
    env_text = (repo / ".env").read_text(encoding="utf-8")
    expected_default = (state / "menhir.rdb").resolve()
    assert "MENHIR_GRAPH_BACKEND=falkor" in env_text
    assert f"MENHIR_FALKOR_PATH={expected_default}" in env_text
    # Default database must live under MENHIR_STATE_DIR, never inside the Git checkout.
    assert not expected_default.is_relative_to(repo.resolve())
    assert any("MENHIR_GRAPH_BACKEND" in c for c in first)

    # Operator customizes MENHIR_FALKOR_PATH; rerunning setup without --falkor-path preserves it.
    custom_path = str((tmp_path / "custom.rdb").resolve())
    updated = env_text.replace(str(expected_default), custom_path)
    (repo / ".env").write_text(updated, encoding="utf-8")

    second = apply_setup(repo, configure_git_hooks=False, backend="falkor")
    assert second == []
    assert f"MENHIR_FALKOR_PATH={custom_path}" in (repo / ".env").read_text(encoding="utf-8")


@pytest.mark.unit
def test_apply_setup_normalizes_relative_falkor_path_and_rejects_invalid_combinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_checkout(tmp_path / "menhir")
    monkeypatch.chdir(tmp_path)

    apply_setup(repo, configure_git_hooks=False, backend="falkor", falkor_path="data/local.rdb")
    expected_abs = (tmp_path / "data" / "local.rdb").resolve()
    assert f"MENHIR_FALKOR_PATH={expected_abs}" in (repo / ".env").read_text(encoding="utf-8")

    with pytest.raises(SetupError, match="not a directory"):
        apply_setup(repo, configure_git_hooks=False, backend="falkor", falkor_path=str(tmp_path))

    with pytest.raises(SetupError, match="cannot be combined"):
        apply_setup(repo, configure_git_hooks=False, backend="falkor", compose_neo4j=True)

    with pytest.raises(SetupError, match="drop --no-env"):
        apply_setup(repo, create_env=False, configure_git_hooks=False, backend="falkor")

    with pytest.raises(SetupError, match="--backend must be one of"):
        apply_setup(repo, configure_git_hooks=False, backend="sqlite")

    repo_neo4j = _make_checkout(tmp_path / "menhir-neo4j")
    with pytest.raises(SetupError, match="--falkor-path requires --backend falkor"):
        apply_setup(repo_neo4j, configure_git_hooks=False, backend="neo4j", falkor_path="data/local.rdb")


@pytest.mark.unit
def test_apply_setup_clean_wheel_install_in_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "wheel-state"
    state.mkdir()
    monkeypatch.setenv("MENHIR_STATE_DIR", str(state))

    changes = apply_setup(state, configure_git_hooks=False, backend="falkor")
    assert any("created" in c for c in changes)
    env_text = (state / ".env").read_text(encoding="utf-8")
    assert "MENHIR_GRAPH_BACKEND=falkor" in env_text
    assert f"MENHIR_FALKOR_PATH={(state / 'menhir.rdb').resolve()}" in env_text


@pytest.mark.unit
def test_cli_setup_interactive_fresh_install_prompts_and_offers_falkor_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_checkout(tmp_path / "menhir")
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    installed_calls: list[bool] = []

    monkeypatch.setattr(cli_setup, "_is_interactive_stdin", lambda: True)
    monkeypatch.setattr(cli_setup, "_falkor_platform_note", lambda: None)
    monkeypatch.setattr(cli_setup, "_falkor_runtime_status", lambda: (False, None))
    monkeypatch.setattr(cli_setup, "_install_falkor_runtime", lambda: installed_calls.append(True))
    monkeypatch.setattr(cli_up, "report_readiness", lambda _p: (None, False))
    monkeypatch.setattr(cli_up, "next_step_hint", lambda _b, **_kw: "")

    result = CliRunner().invoke(
        app,
        ["setup", "--repo", str(repo), "--no-git-hooks"],
        input="falkor\ny\n",
    )
    assert result.exit_code == 0, result.output
    assert "MENHIR_GRAPH_BACKEND=falkor" in (repo / ".env").read_text(encoding="utf-8")
    assert len(installed_calls) == 1


@pytest.mark.unit
def test_cli_setup_preserves_existing_neo4j_install_and_requires_confirmation_to_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_checkout(tmp_path / "menhir")
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    # Pre-existing Neo4j .env predating #109 (no MENHIR_GRAPH_BACKEND key).
    (repo / ".env").write_text("NEO4J_URI=bolt://localhost:7687\nNEO4J_USER=neo4j\n", encoding="utf-8")

    monkeypatch.setattr(cli_setup, "_is_interactive_stdin", lambda: True)
    monkeypatch.setattr(
        typer,
        "prompt",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("typer.prompt must not run on existing install")),
    )
    monkeypatch.setattr(cli_up, "report_readiness", lambda _p: (None, False))
    monkeypatch.setattr(cli_up, "next_step_hint", lambda _b, **_kw: "")

    # 1. Rerun without --backend preserves existing Neo4j install silently.
    res_preserve = CliRunner().invoke(app, ["setup", "--repo", str(repo), "--no-git-hooks"])
    assert res_preserve.exit_code == 0, res_preserve.output
    assert "MENHIR_GRAPH_BACKEND=falkor" not in (repo / ".env").read_text(encoding="utf-8")

    # 2. Explicit --backend falkor on existing Neo4j install warns and cancels if declined.
    res_cancel = CliRunner().invoke(
        app,
        ["setup", "--repo", str(repo), "--no-git-hooks", "--backend", "falkor"],
        input="n\n",
    )
    assert res_cancel.exit_code != 0
    assert "does NOT migrate existing memories" in res_cancel.output
    assert "MENHIR_GRAPH_BACKEND=falkor" not in (repo / ".env").read_text(encoding="utf-8")

    # 3. Confirming the switch proceeds cleanly.
    monkeypatch.setattr(cli_setup, "_falkor_runtime_status", lambda: (True, "0.11.0"))
    res_confirm = CliRunner().invoke(
        app,
        ["setup", "--repo", str(repo), "--no-git-hooks", "--backend", "falkor"],
        input="y\n",
    )
    assert res_confirm.exit_code == 0, res_confirm.output
    assert "MENHIR_GRAPH_BACKEND=falkor" in (repo / ".env").read_text(encoding="utf-8")


@pytest.mark.unit
def test_cli_setup_recovers_incomplete_falkor_runtime_and_detects_version_mismatch_on_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_checkout(tmp_path / "menhir")
    (repo / ".env").write_text(
        f"MENHIR_GRAPH_BACKEND=falkor\nMENHIR_FALKOR_PATH={tmp_path / 'menhir.rdb'}\n",
        encoding="utf-8",
    )
    installed_calls: list[bool] = []

    monkeypatch.setattr(cli_setup, "_is_interactive_stdin", lambda: True)
    monkeypatch.setattr(cli_setup, "_falkor_runtime_status", lambda: (False, "0.9.0"))
    monkeypatch.setattr(cli_setup, "_install_falkor_runtime", lambda: installed_calls.append(True))
    monkeypatch.setattr(cli_up, "report_readiness", lambda _p: (None, False))
    monkeypatch.setattr(cli_up, "next_step_hint", lambda _b, **_kw: "")

    # Rerun without --backend: backend is already falkor in .env, so setup still detects
    # the mismatched version (0.9.0 != 0.11.0) and offers installation.
    res = CliRunner().invoke(
        app,
        ["setup", "--repo", str(repo), "--no-git-hooks"],
        input="y\n",
    )
    assert res.exit_code == 0, res.output
    assert "Found falkordblite==0.9.0" in res.output
    assert len(installed_calls) == 1


@pytest.mark.unit
def test_cli_setup_to_readiness_report_is_backend_aware_for_falkor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the REAL setup -> report_readiness -> next_step_hint flow for FalkorDBLite
    (without mocking report_readiness) and verify no Neo4j-specific strings leak."""
    import os
    from menhir import core as menhir_core

    repo = _make_checkout(tmp_path / "menhir")
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("ENV_FILE", raising=False)
    monkeypatch.delenv("MENHIR_GRAPH_BACKEND", raising=False)
    monkeypatch.delenv("MENHIR_FALKOR_PATH", raising=False)

    monkeypatch.setattr(cli_setup, "_is_interactive_stdin", lambda: False)
    monkeypatch.setattr(cli_setup, "_falkor_runtime_status", lambda: (False, None))

    fake_caps = SimpleNamespace(
        graphiti_dependency_ready=True,
        venv_ready=True,
        neo4j_ready=True,
        neo4j_status="ok",
        graphiti_llm_ready=True,
        embedder_ready=True,
        startup_mode="full",
        unlisted_models=(),
        openai_credential_status="",
    )
    monkeypatch.setattr(menhir_core, "collect_runtime_capabilities", lambda _s: fake_caps)

    try:
        result = CliRunner().invoke(
            app,
            ["setup", "--repo", str(repo), "--no-git-hooks", "--backend", "falkor"],
        )
    finally:
        for leaked in ("ENV_FILE", "MENHIR_GRAPH_BACKEND", "MENHIR_FALKOR_PATH"):
            os.environ.pop(leaked, None)
    assert result.exit_code == 0, result.output
    assert 'pip install "archolith-menhir[falkor]"' in result.output
    assert "falkor: embedded store ready" in result.output
    assert "MENHIR_BACKEND_URL" in result.output
    assert "neo4j: reachable" not in result.output
    assert "--compose-neo4j" not in result.output


@pytest.mark.unit
def test_gitignore_excludes_embedded_falkor_database_artifacts() -> None:
    gitignore = (Path(__file__).resolve().parents[1] / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("*.rdb", "*.rdb.lock", "*.rdb.settings"):
        assert pattern in gitignore
