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
    from dotenv import dotenv_values

    repo = _make_checkout(tmp_path / "menhir")
    state = tmp_path / "menhir-state"
    monkeypatch.setenv("MENHIR_STATE_DIR", str(state))
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_apply._falkor_platform_note", lambda: None)

    first = apply_setup(repo, configure_git_hooks=False, backend="falkor")
    parsed = dotenv_values(repo / ".env", interpolate=False)
    expected_default = (state / "menhir.rdb").resolve()
    assert parsed["MENHIR_GRAPH_BACKEND"] == "falkor"
    assert parsed["MENHIR_FALKOR_PATH"] == str(expected_default)
    # Default database must live under MENHIR_STATE_DIR, never inside the Git checkout.
    assert not expected_default.is_relative_to(repo.resolve())
    assert any("MENHIR_GRAPH_BACKEND" in c for c in first)

    # Operator customizes MENHIR_FALKOR_PATH; rerunning setup without --falkor-path preserves it.
    custom_path = str((tmp_path / "custom.rdb").resolve())
    cli_setup.upsert_env_keys(repo / ".env", {"MENHIR_FALKOR_PATH": custom_path})

    second = apply_setup(repo, configure_git_hooks=False, backend="falkor")
    assert second == []
    assert dotenv_values(repo / ".env", interpolate=False)["MENHIR_FALKOR_PATH"] == custom_path


@pytest.mark.unit
def test_apply_setup_normalizes_relative_falkor_path_and_rejects_invalid_combinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dotenv import dotenv_values

    repo = _make_checkout(tmp_path / "menhir")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_apply._falkor_platform_note", lambda: None)

    apply_setup(repo, configure_git_hooks=False, backend="falkor", falkor_path="data/local.rdb")
    expected_abs = (tmp_path / "data" / "local.rdb").resolve()
    assert dotenv_values(repo / ".env", interpolate=False)["MENHIR_FALKOR_PATH"] == str(expected_abs)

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
    from dotenv import dotenv_values

    state = tmp_path / "wheel-state"
    state.mkdir()
    monkeypatch.setenv("MENHIR_STATE_DIR", str(state))
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_apply._falkor_platform_note", lambda: None)

    changes = apply_setup(state, configure_git_hooks=False, backend="falkor")
    assert any("created" in c for c in changes)
    parsed = dotenv_values(state / ".env", interpolate=False)
    assert parsed["MENHIR_GRAPH_BACKEND"] == "falkor"
    assert parsed["MENHIR_FALKOR_PATH"] == str((state / "menhir.rdb").resolve())


@pytest.mark.unit
def test_cli_setup_interactive_fresh_install_prompts_and_offers_falkor_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_checkout(tmp_path / "menhir")
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    installed_calls: list[bool] = []

    monkeypatch.setattr("menhir.cli.cli_setup_interactive._is_interactive_stdin", lambda: True)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_apply._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_runtime_status", lambda: (False, None))
    monkeypatch.setattr("menhir.cli.cli_setup_falkor._falkor_runtime_status", lambda: (False, None))
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._install_falkor_runtime", lambda: installed_calls.append(True))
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
def test_cli_setup_interactive_fresh_install_enter_defaults_to_neo4j_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Just Enter on a fresh Linux install picks the supported neo4j default; falkor is experimental."""
    repo = _make_checkout(tmp_path / "menhir")
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("ENV_FILE", raising=False)
    monkeypatch.delenv("MENHIR_GRAPH_BACKEND", raising=False)
    monkeypatch.setattr(cli_setup.sys, "platform", "linux")
    monkeypatch.setattr(cli_setup.platform, "libc_ver", lambda: ("glibc", "2.39"))
    installed_calls: list[bool] = []

    monkeypatch.setattr("menhir.cli.cli_setup_interactive._is_interactive_stdin", lambda: True)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._install_falkor_runtime", lambda: installed_calls.append(True))
    monkeypatch.setattr(cli_up, "report_readiness", lambda _p: (None, False))
    monkeypatch.setattr(cli_up, "next_step_hint", lambda _b, **_kw: "")

    result = CliRunner().invoke(
        app,
        ["setup", "--repo", str(repo), "--no-git-hooks"],
        input="\n",
    )
    assert result.exit_code == 0, result.output
    assert "experimental" in result.output
    assert "MENHIR_GRAPH_BACKEND=neo4j" in (repo / ".env").read_text(encoding="utf-8")
    assert installed_calls == []


@pytest.mark.unit
def test_cli_setup_preserves_existing_neo4j_install_and_requires_confirmation_to_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_checkout(tmp_path / "menhir")
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    # Pre-existing Neo4j .env predating #109 (no MENHIR_GRAPH_BACKEND key).
    (repo / ".env").write_text("NEO4J_URI=bolt://localhost:7687\nNEO4J_USER=neo4j\n", encoding="utf-8")

    monkeypatch.setattr("menhir.cli.cli_setup_interactive._is_interactive_stdin", lambda: True)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_apply._falkor_platform_note", lambda: None)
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
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_runtime_status", lambda: (True, "0.11.0"))
    monkeypatch.setattr("menhir.cli.cli_setup_falkor._falkor_runtime_status", lambda: (True, "0.11.0"))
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

    monkeypatch.setattr("menhir.cli.cli_setup_interactive._is_interactive_stdin", lambda: True)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_runtime_status", lambda: (False, "0.9.0"))
    monkeypatch.setattr("menhir.cli.cli_setup_falkor._falkor_runtime_status", lambda: (False, "0.9.0"))
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._install_falkor_runtime", lambda: installed_calls.append(True))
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
def test_cli_setup_existing_falkor_install_is_not_prompted_and_stays_falkor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interactive rerun on an existing falkor install keeps falkor and never asks for a backend."""
    repo = _make_checkout(tmp_path / "menhir")
    (repo / ".env").write_text(
        f"MENHIR_GRAPH_BACKEND=falkor\nMENHIR_FALKOR_PATH={tmp_path / 'menhir.rdb'}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("ENV_FILE", raising=False)
    monkeypatch.delenv("MENHIR_GRAPH_BACKEND", raising=False)
    monkeypatch.delenv("MENHIR_FALKOR_PATH", raising=False)

    monkeypatch.setattr("menhir.cli.cli_setup_interactive._is_interactive_stdin", lambda: True)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_apply._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_runtime_status", lambda: (True, "0.11.0"))
    monkeypatch.setattr("menhir.cli.cli_setup_falkor._falkor_runtime_status", lambda: (True, "0.11.0"))
    monkeypatch.setattr(
        typer,
        "prompt",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("typer.prompt must not run on existing install")),
    )
    monkeypatch.setattr(cli_up, "report_readiness", lambda _p: (None, False))
    monkeypatch.setattr(cli_up, "next_step_hint", lambda _b, **_kw: "")

    res = CliRunner().invoke(app, ["setup", "--repo", str(repo), "--no-git-hooks"])
    assert res.exit_code == 0, res.output
    env_text = (repo / ".env").read_text(encoding="utf-8")
    assert "MENHIR_GRAPH_BACKEND=falkor" in env_text
    assert "MENHIR_GRAPH_BACKEND=neo4j" not in env_text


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

    monkeypatch.setattr("menhir.cli.cli_setup_interactive._is_interactive_stdin", lambda: False)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_apply._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_runtime_status", lambda: (False, None))
    monkeypatch.setattr("menhir.cli.cli_setup_falkor._falkor_runtime_status", lambda: (False, None))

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


@pytest.mark.unit
def test_setup_uses_dotenv_parsing_process_env_precedence_and_conservative_existing_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify P1 #1, P2 #2, and P2 #3:
    - Quoted `MENHIR_GRAPH_BACKEND="falkor"` is normalized via python-dotenv.
    - Existing `.env` without `NEO4J_URI` (relying on default Neo4j URI) is still preserved.
    - Custom `ENV_FILE` and `.env`-defined `MENHIR_STATE_DIR` are respected.
    - `--compose-neo4j` against an existing Falkor `.env` fails BEFORE mutating `.env`."""
    from dotenv import dotenv_values

    repo = _make_checkout(tmp_path / "menhir")
    custom_env = tmp_path / "custom.env"
    state_from_env = tmp_path / "state-from-dotenv"
    cli_setup.upsert_env_keys(
        custom_env,
        {"MENHIR_GRAPH_BACKEND": "falkor", "MENHIR_STATE_DIR": str(state_from_env)},
    )
    monkeypatch.setenv("ENV_FILE", str(custom_env))
    monkeypatch.delenv("MENHIR_STATE_DIR", raising=False)
    monkeypatch.delenv("MENHIR_GRAPH_BACKEND", raising=False)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_apply._falkor_platform_note", lambda: None)

    # P2 #3: --compose-neo4j must reject an existing quoted Falkor config WITHOUT mutating it.
    before = custom_env.read_text(encoding="utf-8")
    with pytest.raises(SetupError, match="cannot be combined with embedded FalkorDBLite"):
        apply_setup(repo, configure_git_hooks=False, compose_neo4j=True)
    assert custom_env.read_text(encoding="utf-8") == before

    # P1 #1 + P2 #2: setup reads AND writes the active ENV_FILE (never creating a separate repo/.env),
    # and respects MENHIR_STATE_DIR declared inside that active ENV_FILE.
    apply_setup(repo, configure_git_hooks=False, backend="falkor")
    assert not (repo / ".env").exists()
    assert dotenv_values(custom_env, interpolate=False)["MENHIR_FALKOR_PATH"] == str(
        (state_from_env / "menhir.rdb").resolve()
    )

    # P1 #1: conflicting process env override is detected and rejected before mutating config.
    monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "neo4j")
    with pytest.raises(SetupError, match="Process environment sets MENHIR_GRAPH_BACKEND='neo4j'"):
        apply_setup(repo, configure_git_hooks=False, backend="falkor")
    monkeypatch.delenv("MENHIR_GRAPH_BACKEND", raising=False)

    # P1 #1: an existing .env without NEO4J_URI (default URI Neo4j install) is conservatively preserved.
    repo_default_neo4j = _make_checkout(tmp_path / "menhir-default-neo4j")
    (repo_default_neo4j / ".env").write_text("OPENAI_API_KEY=sk-test\n", encoding="utf-8")
    monkeypatch.delenv("ENV_FILE", raising=False)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._is_interactive_stdin", lambda: True)
    monkeypatch.setattr(
        typer,
        "prompt",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("prompt must not run on existing .env")),
    )
    monkeypatch.setattr(cli_up, "report_readiness", lambda _p: (None, False))
    monkeypatch.setattr(cli_up, "next_step_hint", lambda _b, **_kw: "")

    res = CliRunner().invoke(app, ["setup", "--repo", str(repo_default_neo4j), "--no-git-hooks"])
    assert res.exit_code == 0, res.output
    assert "MENHIR_GRAPH_BACKEND=falkor" not in (repo_default_neo4j / ".env").read_text(encoding="utf-8")


@pytest.mark.unit
def test_direct_menhir_up_check_uses_backend_aware_reporting_for_falkor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify P3 #4: direct `menhir up --check` passes backend into render_report and next_step_hint."""
    import os
    from menhir import core as menhir_core

    repo = _make_checkout(tmp_path / "menhir")
    (repo / ".env").write_text(
        f"MENHIR_GRAPH_BACKEND=falkor\nMENHIR_FALKOR_PATH={tmp_path / 'menhir.rdb'}\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("ENV_FILE", raising=False)
    monkeypatch.delenv("MENHIR_GRAPH_BACKEND", raising=False)
    monkeypatch.setattr(cli_up, "wait_for_neo4j", lambda **_kw: "ok")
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
        res = CliRunner().invoke(app, ["up", "--repo", str(repo), "--check"])
    finally:
        for leaked in ("ENV_FILE", "MENHIR_GRAPH_BACKEND", "MENHIR_FALKOR_PATH"):
            os.environ.pop(leaked, None)

    assert res.exit_code == 0, res.output
    assert "falkor: embedded store ready" in res.output
    assert "MENHIR_BACKEND_URL" in res.output
    assert "--compose-neo4j" not in res.output


@pytest.mark.unit
def test_up_pins_resolved_env_file_against_bystander_cwd_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify #1 (P1): up() pins absolute ENV_FILE during execution so a bystander .env in cwd
    cannot inject settings, and restores ENV_FILE afterward."""
    import os
    from menhir import core as menhir_core

    repo = _make_checkout(tmp_path / "menhir")
    (repo / ".env").write_text("MENHIR_GRAPH_BACKEND=falkor\n", encoding="utf-8")

    bystander_cwd = tmp_path / "bystander"
    bystander_cwd.mkdir()
    (bystander_cwd / ".env").write_text("MENHIR_GRAPH_BACKEND=neo4j\nOPENAI_API_KEY=bystander\n", encoding="utf-8")

    monkeypatch.chdir(bystander_cwd)
    monkeypatch.delenv("ENV_FILE", raising=False)
    monkeypatch.delenv("MENHIR_GRAPH_BACKEND", raising=False)
    monkeypatch.setattr(cli_up, "wait_for_neo4j", lambda **_kw: "ok")

    seen_env_file: list[str | None] = []

    def _capture_caps(_s: object) -> SimpleNamespace:
        seen_env_file.append(os.environ.get("ENV_FILE"))
        return SimpleNamespace(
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

    monkeypatch.setattr(menhir_core, "collect_runtime_capabilities", _capture_caps)
    try:
        res = CliRunner().invoke(app, ["up", "--repo", str(repo), "--check"])
    finally:
        os.environ.pop("MENHIR_GRAPH_BACKEND", None)

    assert res.exit_code == 0, res.output
    assert seen_env_file == [str((repo / ".env").resolve())]
    assert "ENV_FILE" not in os.environ
    assert "falkor: embedded store ready" in res.output


@pytest.mark.unit
def test_falkor_path_conflict_dotenv_roundtrip_inspect_platform_and_pip_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify #3 (path conflict), #4 (dotenv round-trip with spaces/export/duplicates),
    #5 (inspect_setup ENV_FILE), #6 (unsupported platform rejection), and #7 (post-pip verify)."""
    from dotenv import dotenv_values

    repo = _make_checkout(tmp_path / "menhir")
    custom_env = tmp_path / "active.env"
    custom_env.write_text(
        "export MENHIR_GRAPH_BACKEND=neo4j\n"
        "MENHIR_GRAPH_BACKEND=neo4j # duplicate with inline comment\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ENV_FILE", str(custom_env))
    monkeypatch.delenv("MENHIR_GRAPH_BACKEND", raising=False)
    monkeypatch.delenv("MENHIR_FALKOR_PATH", raising=False)

    # #5: inspect_setup checks active ENV_FILE instead of hardcoding repo/.env.
    items = cli_setup.inspect_setup(repo, check_git_hooks=False)
    assert items[0].status == "ok"
    assert items[0].detail == str(custom_env)

    # #3: conflicting MENHIR_FALKOR_PATH in process env is rejected before mutation.
    monkeypatch.setenv("MENHIR_FALKOR_PATH", str(tmp_path / "shell.rdb"))
    with pytest.raises(SetupError, match="Process environment sets MENHIR_FALKOR_PATH"):
        apply_setup(repo, configure_git_hooks=False, backend="falkor", falkor_path=str(tmp_path / "cli.rdb"))
    monkeypatch.delenv("MENHIR_FALKOR_PATH", raising=False)

    # #6: explicit --backend falkor on unsupported platform fails before mutation.
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_platform_note", lambda: "Unsupported platform test note")
    monkeypatch.setattr("menhir.cli.cli_setup_apply._falkor_platform_note", lambda: "Unsupported platform test note")
    with pytest.raises(SetupError, match="Unsupported platform test note"):
        apply_setup(repo, configure_git_hooks=False, backend="falkor")
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_apply._falkor_platform_note", lambda: None)

    # #4: paths with spaces and duplicate/export lines round-trip cleanly via python-dotenv.
    spaced_path = (tmp_path / "my memories" / "menhir #1.rdb").resolve()
    apply_setup(repo, configure_git_hooks=False, backend="falkor", falkor_path=str(spaced_path))
    parsed = dotenv_values(custom_env, interpolate=False)
    assert parsed["MENHIR_GRAPH_BACKEND"] == "falkor"
    assert parsed["MENHIR_FALKOR_PATH"] == str(spaced_path)

    # #7: _install_falkor_runtime verifies installed version even when pip exits 0.
    monkeypatch.setattr(
        cli_setup.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_runtime_status", lambda: (False, "0.9.0"))
    monkeypatch.setattr("menhir.cli.cli_setup_falkor._falkor_runtime_status", lambda: (False, "0.9.0"))
    with pytest.raises(SetupError, match="runtime verification failed"):
        cli_setup._install_falkor_runtime()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("platform_name", "libc_ver", "expect_supported"),
    [
        ("linux", ("glibc", "2.39"), True),
        ("linux", ("glibc", "2.38"), False),
        ("linux", ("", ""), False),
        ("linux", ("glibc", "2.39-0ubuntu8"), True),
        ("win32", ("", ""), False),
    ],
)
def test_falkor_platform_note_glibc_and_os_parsing(
    monkeypatch: pytest.MonkeyPatch,
    platform_name: str,
    libc_ver: tuple[str, str],
    expect_supported: bool,
) -> None:
    monkeypatch.setattr(cli_setup.sys, "platform", platform_name)
    monkeypatch.setattr(cli_setup.platform, "libc_ver", lambda: libc_ver)
    note = cli_setup._falkor_platform_note()
    if expect_supported:
        assert note is None
    else:
        assert note is not None


@pytest.mark.unit
def test_noninteractive_backend_switch_requires_explicit_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_checkout(tmp_path / "menhir")
    env_file = repo / ".env"
    original = "NEO4J_URI=bolt://localhost:7687\nNEO4J_USER=neo4j\n"
    env_file.write_text(original, encoding="utf-8")

    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._is_interactive_stdin", lambda: False)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_apply._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_runtime_status", lambda: (True, "0.11.0"))
    monkeypatch.setattr("menhir.cli.cli_setup_falkor._falkor_runtime_status", lambda: (True, "0.11.0"))
    monkeypatch.setattr(cli_up, "report_readiness", lambda _p: (None, False))
    monkeypatch.setattr(cli_up, "next_step_hint", lambda _b, **_kw: "")

    # Without --yes-switch-backend: refused with exit 1 and .env unchanged.
    refused = CliRunner().invoke(
        app, ["setup", "--repo", str(repo), "--no-git-hooks", "--backend", "falkor"]
    )
    assert refused.exit_code == 1
    assert "--yes-switch-backend" in refused.output
    assert env_file.read_text(encoding="utf-8") == original

    # With --yes-switch-backend: proceeds cleanly.
    allowed = CliRunner().invoke(
        app,
        ["setup", "--repo", str(repo), "--no-git-hooks", "--backend", "falkor", "--yes-switch-backend"],
    )
    assert allowed.exit_code == 0, allowed.output
    assert "MENHIR_GRAPH_BACKEND=falkor" in env_file.read_text(encoding="utf-8")


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [
        "path with spaces",
        "value#with=hash=and=equals",
        "single'quote",
        'double"quote',
        "both 'single' and \"double\"",
        r"C:\Users\x\menhir.rdb",
        "literal $HOME without braces",
        "line1\nline2",
        "line1\rline2",
    ],
)
def test_upsert_env_keys_round_trips_special_values_verbatim(
    tmp_path: Path, value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from dotenv import load_dotenv

    env_file = tmp_path / ".env"
    cli_setup.upsert_env_keys(env_file, {"TEST_VAL": value})
    monkeypatch.setenv("TEST_VAL", "")
    monkeypatch.delenv("TEST_VAL")
    load_dotenv(env_file, override=False)
    assert os.environ["TEST_VAL"] == value


@pytest.mark.unit
def test_upsert_env_keys_rejects_literal_interpolation_without_mutating_file(
    tmp_path: Path,
) -> None:
    """#1204: ${VAR} expands under runtime load_dotenv() even when quoted; reject before mutating."""
    env_file = tmp_path / ".env"
    original = "EXISTING_SECRET=keep-me\n"
    env_file.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match=r"\$\{\.\.\.\}"):
        cli_setup.upsert_env_keys(
            env_file,
            {"GOOD_KEY": "ok", "BAD_KEY": "literal ${VAR}"},
        )

    assert env_file.read_text(encoding="utf-8") == original


@pytest.mark.unit
def test_upsert_env_keys_preserves_multiline_values_interpolated_settings_and_env_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1204: multiline values (even with embedded KEY=val) and operator ${VAR} settings survive."""
    import os
    from dotenv import load_dotenv

    env_file = tmp_path / ".env"
    env_file.write_text(
        "# operator header comment\n"
        'CERT_PEM="-----BEGIN CERT-----\n'
        "MENHIR_GRAPH_BACKEND=neo4j\n"
        '# TARGET_KEY=comment-inside-multiline\n'
        '-----END CERT-----"\n'
        "BASE_DIR=/opt/menhir\n"
        "DERIVED_PATH=${BASE_DIR}/data\n"
        'OLD_MULTI="first\n'
        'second"\n'
        "EXISTING_SECRET=super-secret\n",
        encoding="utf-8",
    )

    changes = cli_setup.upsert_env_keys(
        env_file,
        {
            "MENHIR_GRAPH_BACKEND": "falkor",
            "OLD_MULTI": "single-line",
            "EXISTING_SECRET": None,
        },
    )
    assert changes == ["added MENHIR_GRAPH_BACKEND", "set OLD_MULTI"]

    for k in (
        "CERT_PEM",
        "MENHIR_GRAPH_BACKEND",
        "BASE_DIR",
        "DERIVED_PATH",
        "OLD_MULTI",
        "EXISTING_SECRET",
    ):
        monkeypatch.setenv(k, "")
        monkeypatch.delenv(k)
    # Process env takes precedence over .env under runtime override=False.
    monkeypatch.setenv("EXISTING_SECRET", "from-process-env")

    load_dotenv(env_file, override=False)
    assert os.environ["CERT_PEM"] == (
        "-----BEGIN CERT-----\nMENHIR_GRAPH_BACKEND=neo4j\n"
        "# TARGET_KEY=comment-inside-multiline\n-----END CERT-----"
    )
    assert os.environ["MENHIR_GRAPH_BACKEND"] == "falkor"
    assert os.environ["DERIVED_PATH"] == "/opt/menhir/data"
    assert os.environ["OLD_MULTI"] == "single-line"
    assert os.environ["EXISTING_SECRET"] == "from-process-env"
    assert "# operator header comment" in env_file.read_text(encoding="utf-8")


@pytest.mark.unit
def test_pip_install_failure_leaves_env_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_checkout(tmp_path / "menhir")
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._is_interactive_stdin", lambda: True)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_apply._falkor_platform_note", lambda: None)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_runtime_status", lambda: (False, None))
    monkeypatch.setattr("menhir.cli.cli_setup_falkor._falkor_runtime_status", lambda: (False, None))
    monkeypatch.setattr(
        "menhir.cli.cli_setup_interactive._install_falkor_runtime",
        lambda: (_ for _ in ()).throw(SetupError("pip failed: network unreachable")),
    )

    res = CliRunner().invoke(
        app,
        ["setup", "--repo", str(repo), "--no-git-hooks", "--backend", "falkor"],
        input="y\n",
    )
    assert res.exit_code != 0
    assert "pip failed" in res.output
    assert not (repo / ".env").exists()


@pytest.mark.unit
def test_cli_setup_macos_offers_falkor_with_untested_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1216 item 1: macOS still offers falkor, but prints a clear untested/unsupported warning."""
    repo = _make_checkout(tmp_path / "menhir")
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("ENV_FILE", raising=False)
    monkeypatch.delenv("MENHIR_GRAPH_BACKEND", raising=False)
    monkeypatch.setattr(cli_setup.sys, "platform", "darwin")
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._is_interactive_stdin", lambda: False)
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._falkor_runtime_status", lambda: (True, "0.11.0"))
    monkeypatch.setattr("menhir.cli.cli_setup_falkor._falkor_runtime_status", lambda: (True, "0.11.0"))
    monkeypatch.setattr(cli_up, "report_readiness", lambda _p: (None, False))
    monkeypatch.setattr(cli_up, "next_step_hint", lambda _b, **_kw: "")

    assert cli_setup._falkor_platform_note() is None

    res_falkor = CliRunner().invoke(
        app,
        ["setup", "--repo", str(repo), "--no-git-hooks", "--backend", "falkor"],
    )
    assert res_falkor.exit_code == 0, res_falkor.output
    assert "not tested or supported on macOS" in res_falkor.output
    assert "MENHIR_GRAPH_BACKEND=falkor" in (repo / ".env").read_text(encoding="utf-8")

    # Selecting neo4j on macOS does not emit the Falkor macOS warning.
    repo_neo4j = _make_checkout(tmp_path / "menhir-neo4j")
    res_neo4j = CliRunner().invoke(
        app,
        ["setup", "--repo", str(repo_neo4j), "--no-git-hooks", "--backend", "neo4j"],
    )
    assert res_neo4j.exit_code == 0, res_neo4j.output
    assert "not tested or supported on macOS" not in res_neo4j.output

    # Interactive fresh install on macOS warns before prompting, defaults to neo4j, and still accepts falkor.
    monkeypatch.setattr("menhir.cli.cli_setup_interactive._is_interactive_stdin", lambda: True)
    repo_interactive = _make_checkout(tmp_path / "menhir-interactive")
    res_interactive = CliRunner().invoke(
        app,
        ["setup", "--repo", str(repo_interactive), "--no-git-hooks"],
        input="falkor\n",
    )
    assert res_interactive.exit_code == 0, res_interactive.output
    assert res_interactive.output.count("not tested or supported on macOS") == 1
    assert "MENHIR_GRAPH_BACKEND=falkor" in (repo_interactive / ".env").read_text(encoding="utf-8")

    repo_default = _make_checkout(tmp_path / "menhir-default")
    res_default = CliRunner().invoke(
        app,
        ["setup", "--repo", str(repo_default), "--no-git-hooks"],
        input="\n",
    )
    assert res_default.exit_code == 0, res_default.output
    assert "not tested or supported on macOS" in res_default.output
    assert "MENHIR_GRAPH_BACKEND=neo4j" in (repo_default / ".env").read_text(encoding="utf-8")


@pytest.mark.unit
def test_up_compose_neo4j_process_env_neo4j_wins_over_dotenv_falkor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1216 item 2: explicit process-env MENHIR_GRAPH_BACKEND=neo4j beats .env falkor for --compose-neo4j."""
    import os

    from menhir import core as menhir_core

    repo = _make_checkout(tmp_path / "menhir")
    (repo / ".env").write_text(
        "MENHIR_GRAPH_BACKEND=falkor\nNEO4J_URI=bolt://localhost:7687\n",
        encoding="utf-8",
    )
    isolated_keys = ("ENV_FILE", "NEO4J_URI", "NEO4J_USER", "NEO4J_PASSWORD", "NEO4J_DATABASE")
    for key in isolated_keys:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(cli_up, "wait_for_neo4j", lambda **_kw: "ok")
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
        # Without process env override, .env falkor still rejects --compose-neo4j.
        monkeypatch.delenv("MENHIR_GRAPH_BACKEND", raising=False)
        rejected = CliRunner().invoke(app, ["up", "--repo", str(repo), "--compose-neo4j", "--check"])
        assert rejected.exit_code == 1
        assert "--compose-neo4j only applies to MENHIR_GRAPH_BACKEND=neo4j" in rejected.output

        # With explicit process env neo4j, --compose-neo4j is accepted.
        monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "neo4j")
        accepted = CliRunner().invoke(app, ["up", "--repo", str(repo), "--compose-neo4j", "--check"])
        assert accepted.exit_code == 0, accepted.output
        assert "docker compose up -d neo4j" in accepted.output
        assert "neo4j: reachable" in accepted.output
    finally:
        for key in isolated_keys:
            os.environ.pop(key, None)


@pytest.mark.unit
@pytest.mark.parametrize(("shell_backend", "expected"), [(None, "falkor"), ("neo4j", "neo4j")])
def test_backend_preflight_matches_runtime_dotenv_interpolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell_backend: str | None, expected: str
) -> None:
    from dotenv import load_dotenv

    from menhir.config.graph_backend_config import detect_prior_backend, resolve_effective_backend

    env_path = tmp_path / ".env"
    env_path.write_text("BACKEND=falkor\nMENHIR_GRAPH_BACKEND=${BACKEND}\n", encoding="utf-8")
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    # Register both keys for restoration before load_dotenv can add them.
    for key in ("BACKEND", "MENHIR_GRAPH_BACKEND"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    if shell_backend is not None:
        monkeypatch.setenv("BACKEND", shell_backend)

    selected = resolve_effective_backend(env_path=env_path)
    assert detect_prior_backend(env_path) == expected
    assert load_dotenv(env_path, override=False)
    assert selected == resolve_effective_backend() == expected


@pytest.mark.unit
def test_single_validated_backend_resolver_rejects_invalid_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1216 item 3: resolve_effective_backend and selected_graph_backend share one validated resolver."""
    from menhir.config.graph_backend_config import resolve_effective_backend
    from menhir.infrastructure.graph_backend import selected_graph_backend

    monkeypatch.delenv("MENHIR_GRAPH_BACKEND", raising=False)

    # Invalid value in .env is rejected by resolve_effective_backend and wrapped as SetupError in apply_setup.
    bad_env = tmp_path / ".env"
    bad_env.write_text("MENHIR_GRAPH_BACKEND=bogus\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported MENHIR_GRAPH_BACKEND='bogus'"):
        resolve_effective_backend(env_path=bad_env)

    repo = _make_checkout(tmp_path / "menhir")
    (repo / ".env").write_text("MENHIR_GRAPH_BACKEND=bogus\n", encoding="utf-8")
    monkeypatch.delenv("ENV_FILE", raising=False)
    with pytest.raises(SetupError, match="Unsupported MENHIR_GRAPH_BACKEND='bogus'"):
        apply_setup(repo, configure_git_hooks=False)

    # Invalid value in process env is rejected by resolve_effective_backend.
    monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "invalid_engine")
    with pytest.raises(ValueError, match="Unsupported MENHIR_GRAPH_BACKEND='invalid_engine'"):
        resolve_effective_backend()

    # selected_graph_backend validates settings without being hijacked by unrelated process env.
    assert selected_graph_backend(SimpleNamespace(graph_backend="falkor")) == "falkor"
    assert selected_graph_backend(SimpleNamespace(graph_backend="")) == "neo4j"
    with pytest.raises(ValueError, match="Unsupported MENHIR_GRAPH_BACKEND='sqlite'"):
        selected_graph_backend(SimpleNamespace(graph_backend="sqlite"))



def test_upsert_recovers_unterminated_quote_without_dropping_following_entries(tmp_path: Path) -> None:
    from dotenv import dotenv_values
    from menhir.cli.cli_setup_envwrite import upsert_env_keys

    env_file = tmp_path / ".env"
    env_file.write_text('BROKEN="unclosed\nKEEP=untouched\n', encoding="utf-8")
    assert upsert_env_keys(env_file, {"BROKEN": "restored"}) == ["set BROKEN"]
    assert dotenv_values(env_file) == {"BROKEN": "restored", "KEEP": "untouched"}


def test_upsert_treats_escaped_single_quote_and_quoted_key_as_one_binding(tmp_path: Path) -> None:
    from dotenv import dotenv_values
    from menhir.cli.cli_setup_envwrite import upsert_env_keys

    env_file = tmp_path / ".env"
    original = "\n  'SECTION'='it\\'s\nTARGET=inside\n# PLACEHOLDER=inside\nlast'\n"
    env_file.write_text(original, encoding="utf-8")
    assert upsert_env_keys(env_file, {"TARGET": "outside", "PLACEHOLDER": "outside"}) == [
        "added TARGET", "added PLACEHOLDER",
    ]
    assert env_file.read_text(encoding="utf-8").startswith(original)
    assert dotenv_values(env_file) == {
        "SECTION": "it's\nTARGET=inside\n# PLACEHOLDER=inside\nlast",
        "TARGET": "outside",
        "PLACEHOLDER": "outside",
    }


def test_upsert_uses_runtime_interpolation_grammar(tmp_path: Path) -> None:
    from dotenv import dotenv_values
    from menhir.cli.cli_setup_envwrite import upsert_env_keys

    env_file = tmp_path / ".env"
    literal = "https://example.test/${name:tag}"
    upsert_env_keys(env_file, {"KEY": literal})
    before = env_file.read_bytes()
    assert dotenv_values(env_file) == {"KEY": literal}
    with pytest.raises(ValueError, match="Cannot write literal"):
        upsert_env_keys(env_file, {"KEY": "https://example.test/${}"})
    assert env_file.read_bytes() == before


def test_setup_rejects_interpolating_falkor_path_before_creating_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("menhir.cli.cli_setup_apply._falkor_platform_note", lambda: None)
    with pytest.raises(SetupError, match="Cannot write literal"):
        apply_setup(
            tmp_path, configure_git_hooks=False, backend="falkor",
            falkor_path="data/${}.rdb",
        )
    assert not (tmp_path / ".env").exists()



def test_upsert_refuses_ambiguous_malformed_multiline_replacement(tmp_path: Path) -> None:
    from menhir.cli.cli_setup_envwrite import upsert_env_keys

    env_file = tmp_path / ".env"
    initial = 'MESSAGE="first\nOTHER=line\nlast" trailing\nKEEP=unchanged\n'
    env_file.write_text(initial, encoding="utf-8")
    with pytest.raises(ValueError, match="repair its malformed multiline"):
        upsert_env_keys(env_file, {"MESSAGE": "fixed"})
    assert env_file.read_text(encoding="utf-8") == initial


@pytest.mark.unit
def test_apply_setup_existing_malformed_falkor_path_failure_leaves_env_bytes_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_checkout(tmp_path / "menhir")
    env_file = repo / ".env"
    original = (
        b"MENHIR_GRAPH_BACKEND=neo4j\n"
        b'MENHIR_FALKOR_PATH="first\n'
        b'second" trailing\n'
        b"KEEP=untouched\n"
    )
    env_file.write_bytes(original)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ENV_FILE", raising=False)
    monkeypatch.delenv("MENHIR_GRAPH_BACKEND", raising=False)
    monkeypatch.delenv("MENHIR_FALKOR_PATH", raising=False)
    monkeypatch.setattr("menhir.cli.cli_setup_apply._falkor_platform_note", lambda: None)

    with pytest.raises(ValueError, match="repair its malformed multiline"):
        apply_setup(
            repo, configure_git_hooks=False, backend="falkor", falkor_path="test.rdb",
        )
    assert env_file.read_bytes() == original


@pytest.mark.unit
def test_upsert_refuses_append_that_would_drop_parsed_bindings(tmp_path: Path) -> None:
    from menhir.cli.cli_setup_envwrite import plan_env_text, upsert_env_keys

    env_file = tmp_path / ".env"
    original = b'BAD="unclosed\nKEEP=ok\n'
    env_file.write_bytes(original)
    with pytest.raises(ValueError, match="Cannot safely update NEW"):
        plan_env_text(original.decode(), {"NEW": "two words"})
    with pytest.raises(ValueError, match="Cannot safely update NEW"):
        upsert_env_keys(env_file, {"NEW": "two words"})
    assert env_file.read_bytes() == original


@pytest.mark.unit
def test_upsert_keeps_interpolated_duplicates_when_effective_value_already_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1378: `A=first`, `B=${A}`, `A=last` already reads as desired, so nothing is rewritten."""
    import os

    from dotenv import load_dotenv

    from menhir.cli.cli_setup_envwrite import plan_env_text, upsert_env_keys

    env_file = tmp_path / ".env"
    original = "ITEST_A=first\nITEST_B=${ITEST_A}\nITEST_A=last\n"
    env_file.write_text(original, encoding="utf-8")

    assert plan_env_text(original, {"ITEST_A": "last"}) == (original, [])
    assert upsert_env_keys(env_file, {"ITEST_A": "last"}) == []
    assert env_file.read_text(encoding="utf-8") == original

    for key in ("ITEST_A", "ITEST_B"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    assert load_dotenv(env_file, override=False)
    assert os.environ["ITEST_A"] == "last"
    assert os.environ["ITEST_B"] == "first"


@pytest.mark.unit
def test_upsert_updates_last_duplicate_and_keeps_first_for_intervening_interpolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1378: writing a new final value must not rewire `B=${A}` to that new value."""
    import os

    from dotenv import load_dotenv

    from menhir.cli.cli_setup_envwrite import upsert_env_keys

    env_file = tmp_path / ".env"
    env_file.write_text("ITEST_A=first\nITEST_B=${ITEST_A}\nITEST_A=last\n", encoding="utf-8")

    assert upsert_env_keys(env_file, {"ITEST_A": "updated"}) == ["set ITEST_A"]
    assert env_file.read_text(encoding="utf-8") == (
        "ITEST_A=first\nITEST_B=${ITEST_A}\nITEST_A=updated\n"
    )

    for key in ("ITEST_A", "ITEST_B"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    assert load_dotenv(env_file, override=False)
    assert os.environ["ITEST_A"] == "updated"
    assert os.environ["ITEST_B"] == "first"


@pytest.mark.unit
def test_upsert_distinguishes_bare_key_from_empty_value_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1378: a bare `KEY` reads as None, not `""`, so a desired empty value writes `KEY=`."""
    import os

    from dotenv import load_dotenv

    from menhir.cli.cli_setup_envwrite import plan_env_text, upsert_env_keys

    env_file = tmp_path / ".env"
    env_file.write_text("ITEST_BARE\n", encoding="utf-8")
    monkeypatch.setenv("ITEST_BARE", "")
    monkeypatch.delenv("ITEST_BARE")

    assert upsert_env_keys(env_file, {"ITEST_BARE": ""}) == ["set ITEST_BARE"]
    assert env_file.read_text(encoding="utf-8") == "ITEST_BARE=\n"
    assert plan_env_text("ITEST_BARE=\n", {"ITEST_BARE": ""}) == ("ITEST_BARE=\n", [])
    assert upsert_env_keys(env_file, {"ITEST_BARE": ""}) == []
    assert env_file.read_text(encoding="utf-8") == "ITEST_BARE=\n"

    assert load_dotenv(env_file, override=False)
    assert os.environ["ITEST_BARE"] == ""
