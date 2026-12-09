"""Setup and runtime must open the same embedded FalkorDBLite file (#1203).

`menhir setup` resolves the default path with `config.graph_backend_config`; the server, hooks and
preflight resolve it with `infrastructure.graph_backend.resolve_falkor_db_path`. Before #1203 the
runtime ignored MENHIR_STATE_DIR and WORKSPACE_ROOT and always used ~/.menhir/menhir.rdb, so a
manually configured install could open a different database than setup reported.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from dotenv import load_dotenv

from menhir.config import MemorySettings
from menhir.config.graph_backend_config import resolve_default_falkor_db_path
from menhir.infrastructure.graph_backend import resolve_falkor_db_path

_KEYS = ("MENHIR_FALKOR_PATH", "MENHIR_STATE_DIR", "WORKSPACE_ROOT", "MENHIR_GRAPH_BACKEND", "ENV_FILE")


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for key in _KEYS:
        monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def _runtime_path() -> Path:
    return resolve_falkor_db_path(MemorySettings.from_env())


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
    try:
        assert setup_path == (state / "menhir.rdb").resolve()
        assert _runtime_path() == setup_path
    finally:
        # load_dotenv wrote os.environ directly, outside monkeypatch's undo log.
        os.environ.pop("MENHIR_STATE_DIR", None)


def test_explicit_absolute_path_wins_over_state_dir(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    explicit = tmp_path / "elsewhere" / "custom.rdb"
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MENHIR_FALKOR_PATH", str(explicit))
    assert _runtime_path() == explicit.resolve()
