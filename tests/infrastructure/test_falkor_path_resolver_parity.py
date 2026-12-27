"""Setup and runtime must open the same embedded FalkorDBLite file (#1203).

`menhir setup` resolves the default path with `config.graph_backend_config`; the server, hooks and
preflight resolve it with `infrastructure.graph_backend.resolve_falkor_db_path`. Before #1203 the
runtime ignored MENHIR_STATE_DIR and WORKSPACE_ROOT and always used ~/.menhir/menhir.rdb, so a
manually configured install could open a different database than setup reported.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest
from dotenv import load_dotenv
from typer.testing import CliRunner

from menhir.config import MemorySettings
from menhir.config.graph_backend_config import resolve_default_falkor_db_path
from menhir.infrastructure.graph_backend import resolve_falkor_db_path

_KEYS = (
    "MENHIR_FALKOR_PATH",
    "MENHIR_FALKOR_DATABASE",
    "MENHIR_STATE_DIR",
    "WORKSPACE_ROOT",
    "MENHIR_GRAPH_BACKEND",
    "MENHIR_BACKEND_URL",
    "ENV_FILE",
)


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for key in _KEYS:
        # Record originally absent keys so dotenv's direct writes are undone as well.
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def _runtime_path() -> Path:
    return resolve_falkor_db_path(MemorySettings.from_env())


@pytest.mark.parametrize("key", ["MENHIR_GRAPH_BACKEND", "MENHIR_FALKOR_PATH"])
@pytest.mark.parametrize("value", ["", "   "])
def test_setup_rejects_masked_falkor_options_before_mutation(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    from menhir.cli import cli_setup_apply as setup

    env = isolated_env / ".env"
    original = b"MENHIR_GRAPH_BACKEND=falkor\n# keep me\n"
    env.write_bytes(original)
    monkeypatch.setenv(key, value)
    monkeypatch.setattr(setup, "_falkor_platform_note", lambda: None)
    with pytest.raises(setup.SetupError, match=key):
        setup.apply_setup(
            isolated_env, configure_git_hooks=False, backend="falkor",
            falkor_path=str(isolated_env / "chosen.rdb"),
        )
    assert env.read_bytes() == original


def test_setup_rejects_relative_shell_path_even_when_cli_matches_cwd(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.cli import cli_setup_apply as setup

    monkeypatch.chdir(isolated_env)
    monkeypatch.setenv("MENHIR_FALKOR_PATH", "chosen.rdb")
    monkeypatch.setattr(setup, "_falkor_platform_note", lambda: None)
    with pytest.raises(setup.SetupError, match="absolute"):
        setup.apply_setup(
            isolated_env, configure_git_hooks=False, backend="falkor",
            falkor_path=str(isolated_env / "chosen.rdb"),
        )
    assert not (isolated_env / ".env").exists()


@pytest.mark.parametrize("mode", ["default", "existing", "explicit"])
def test_setup_keeps_shell_path_temporary_until_explicitly_selected(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from menhir.cli import cli_setup_apply as setup

    env = isolated_env / ".env"
    temporary = isolated_env / "temporary.rdb"
    existing = isolated_env / "existing.rdb"
    state = isolated_env / "state"
    if mode == "existing":
        env.write_text(f"MENHIR_FALKOR_PATH={existing.as_posix()}\n", encoding="utf-8")
    monkeypatch.setenv("MENHIR_STATE_DIR", str(state))
    monkeypatch.setenv("MENHIR_FALKOR_PATH", str(temporary))
    monkeypatch.setattr(setup, "_falkor_platform_note", lambda: None)
    setup.apply_setup(
        isolated_env, configure_git_hooks=False, backend="falkor",
        falkor_path=str(temporary) if mode == "explicit" else None,
    )
    load_dotenv(env, override=False)
    assert _runtime_path() == temporary.resolve()
    monkeypatch.delenv("MENHIR_FALKOR_PATH")
    load_dotenv(env, override=False)
    expected = {"existing": existing, "explicit": temporary, "default": state / "menhir.rdb"}
    assert _runtime_path() == expected[mode].resolve()


def test_runtime_delegates_default_only(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.infrastructure import graph_backend

    shared = Mock(return_value=isolated_env / "shared.rdb")
    monkeypatch.setattr(graph_backend, "resolve_default_falkor_db_path", shared)
    assert _runtime_path() == shared.return_value
    explicit = isolated_env / "chosen.rdb"
    monkeypatch.setenv("MENHIR_FALKOR_PATH", str(explicit))
    assert _runtime_path() == explicit.resolve()
    shared.assert_called_once_with()


@pytest.mark.parametrize("key", ["MENHIR_STATE_DIR", "WORKSPACE_ROOT"])
@pytest.mark.parametrize("blank", [False, True])
def test_setup_persists_runtime_default(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str, blank: bool
) -> None:
    from dotenv import dotenv_values
    from menhir.cli import cli_setup_apply

    env_file = tmp_path / "selected.env"
    monkeypatch.setenv("ENV_FILE", str(env_file))
    monkeypatch.setenv("PARITY_ROOT", tmp_path.as_posix())
    monkeypatch.setattr(cli_setup_apply, "_falkor_platform_note", lambda: None)
    if blank:
        monkeypatch.setenv(key, "")
    env_file.write_text(
        "PARITY_ROOT=ignored\n" + key + "=${PARITY_ROOT}/data\n", encoding="utf-8"
    )
    state = isolated_env / ".menhir" if blank else tmp_path / "data"
    if key == "WORKSPACE_ROOT" and not blank:
        state /= ".agent"
    expected = (state / "menhir.rdb").resolve()
    assert resolve_default_falkor_db_path(env_file) == expected
    cli_setup_apply.apply_setup(tmp_path, configure_git_hooks=False, backend="falkor")
    assert dotenv_values(env_file, interpolate=False)["MENHIR_FALKOR_PATH"] == str(expected)
    load_dotenv(env_file, override=False)
    assert _runtime_path() == expected


@pytest.mark.parametrize("key", ["MENHIR_STATE_DIR", "WORKSPACE_ROOT"])
def test_relative_defaults_fail_before_setup_writes_or_runtime_opens(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    from menhir.cli import cli_setup_apply

    env_file = tmp_path / "relative.env"
    original = f"{key}=./data\n"
    env_file.write_text(original, encoding="utf-8")
    monkeypatch.setenv("ENV_FILE", str(env_file))
    monkeypatch.setattr(cli_setup_apply, "_falkor_platform_note", lambda: None)
    with pytest.raises(cli_setup_apply.SetupError, match="absolute"):
        cli_setup_apply.apply_setup(tmp_path, configure_git_hooks=False, backend="falkor")
    assert env_file.read_text(encoding="utf-8") == original
    load_dotenv(env_file, override=False)
    for cwd in (tmp_path, isolated_env):
        monkeypatch.chdir(cwd)
        with pytest.raises(ValueError, match="absolute"):
            _runtime_path()
    existing = tmp_path / "existing.rdb"
    env_file.write_text(original + f"MENHIR_FALKOR_PATH={existing.as_posix()}\n", encoding="utf-8")
    cli_setup_apply.apply_setup(tmp_path, configure_git_hooks=False, backend="falkor")
    load_dotenv(env_file, override=False)
    assert _runtime_path() == existing.resolve()


def test_default_is_home_state_dir(isolated_env: Path) -> None:
    expected = (isolated_env / ".menhir" / "menhir.rdb").resolve()
    assert resolve_default_falkor_db_path(None) == expected
    assert _runtime_path() == expected


def test_menhir_state_dir_is_honoured_by_both(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MENHIR_STATE_DIR", str(state))
    expected = (state / "menhir.rdb").resolve()
    assert resolve_default_falkor_db_path(None) == expected
    assert _runtime_path() == expected


def test_legacy_workspace_root_is_honoured_by_both(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = tmp_path / "ws"
    monkeypatch.setenv("WORKSPACE_ROOT", str(workspace))
    expected = (workspace / ".agent" / "menhir.rdb").resolve()
    assert resolve_default_falkor_db_path(None) == expected
    assert _runtime_path() == expected


def test_state_dir_beats_workspace_root_in_both(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path / "ws"))
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    expected = (tmp_path / "state" / "menhir.rdb").resolve()
    assert resolve_default_falkor_db_path(None) == expected
    assert _runtime_path() == expected


def test_state_dir_from_active_dotenv_matches_after_runtime_load(
    isolated_env: Path, tmp_path: Path
) -> None:
    """Setup reads the .env file; the runtime sees it after load_dotenv, as `menhir up` does."""

    state = tmp_path / "dotenv-state"
    env_file = tmp_path / ".env"
    env_file.write_text(f"MENHIR_STATE_DIR={state}\n", encoding="utf-8")
    setup_path = resolve_default_falkor_db_path(env_file)
    load_dotenv(env_file, override=False)
    assert setup_path == (state / "menhir.rdb").resolve()
    assert _runtime_path() == setup_path


def test_explicit_absolute_path_wins_over_state_dir(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    explicit = tmp_path / "elsewhere" / "custom.rdb"
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MENHIR_FALKOR_PATH", str(explicit))
    assert _runtime_path() == explicit.resolve()


def test_runtime_rejects_default_path_when_it_is_a_directory(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path))
    (tmp_path / "menhir.rdb").mkdir()
    with pytest.raises(ValueError, match="must point to a file, not a directory"):
        _runtime_path()
    from menhir.config import graph_backend_config

    with pytest.raises(ValueError, match="not a directory"):
        graph_backend_config.resolve_falkor_db_path()


@pytest.mark.parametrize("override_state_dir", [False, True])
def test_local_hook_opens_setup_default_with_active_env_file(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    override_state_dir: bool,
) -> None:
    from menhir.cli import hook
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.graphiti_client import GraphitiClient
    from menhir.infrastructure.telemetry.store import telemetry_store

    env_file = tmp_path / "active.env"
    dotenv_state = tmp_path / "dotenv-state"
    chosen_state = tmp_path / "shell-state" if override_state_dir else dotenv_state
    env_file.write_text(
        f"MENHIR_GRAPH_BACKEND=falkor\nMENHIR_STATE_DIR={dotenv_state.as_posix()}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ENV_FILE", str(env_file))
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path / "legacy-workspace"))
    if override_state_dir:
        monkeypatch.setenv("MENHIR_STATE_DIR", str(chosen_state))
    expected = (chosen_state / "menhir.rdb").resolve()
    assert resolve_default_falkor_db_path(env_file) == expected

    other_cwd = tmp_path / "other-cwd"
    other_cwd.mkdir()
    (other_cwd / ".env").write_text("MENHIR_GRAPH_BACKEND=neo4j\n", encoding="utf-8")
    monkeypatch.chdir(other_cwd)
    monkeypatch.setattr(telemetry_store, "db_path", tmp_path / "telemetry.db")
    monkeypatch.setattr(hook, "_fetch_hook_fast_path", lambda *_args, **_kwargs: ([], [], []))
    monkeypatch.setattr(
        GraphitiClient, "from_settings_with_capabilities", Mock(side_effect=RuntimeError("no Graphiti"))
    )

    # Exercise the real hook wiring, repository constructor and eager ownership check,
    # replacing the native import and graph I/O so the test also runs on Windows.
    redislite = ModuleType("redislite")
    client = ModuleType("redislite.falkordb_client")
    monkeypatch.setattr(redislite, "falkordb_client", client, raising=False)
    monkeypatch.setitem(sys.modules, "redislite", redislite)
    monkeypatch.setitem(sys.modules, "redislite.falkordb_client", client)
    opened: list[tuple[Path, str]] = []

    def record_open(repo: FalkorLiteRepository, query: str) -> list[dict[str, int]]:
        assert query == "RETURN 1 AS ok"
        opened.append((repo.path, repo.database))
        return [{"ok": 1}]

    monkeypatch.setattr(FalkorLiteRepository, "execute", record_open)
    result = CliRunner().invoke(
        hook.hook_app, ["run", "--frequency", "0"], input='{"session_id": "path-parity", "prompt": "test"}'
    )
    assert result.exit_code == 0, result.output
    assert "unexpected" not in result.output
    assert opened == [(expected, "menhir")]
