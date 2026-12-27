"""The stdio bridge applies .env before the telemetry store picks its file."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import menhir

pytestmark = pytest.mark.unit

SRC = Path(menhir.__file__).resolve().parents[1]
UNSET = {"ENV_FILE", "MENHIR_STATE_DIR", "MENHIR_MCP_TELEMETRY_DB", "WORKSPACE_ROOT"}


@pytest.mark.parametrize(
    ("setting", "file_name"),
    [("MENHIR_MCP_TELEMETRY_DB", "custom.db"), ("MENHIR_STATE_DIR", "mcp_telemetry.db")],
)
def test_bridge_telemetry_uses_the_path_set_only_in_dotenv(
    tmp_path: Path, setting: str, file_name: str
) -> None:
    home, cwd, data = tmp_path / "home", tmp_path / "cwd", tmp_path / "data"
    for folder in (home, cwd, data):
        folder.mkdir()
    expected = data / file_name
    value = expected if setting == "MENHIR_MCP_TELEMETRY_DB" else data
    (cwd / ".env").write_text(f"{setting}={value.as_posix()}\n", encoding="utf-8")

    env = {k: v for k, v in os.environ.items() if k.upper() not in UNSET}
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONPATH=str(SRC))
    code = (
        "import menhir.mcp.server\n"
        "from menhir.infrastructure.telemetry import telemetry_store\n"
        "print(telemetry_store.db_path)\n"
    )
    # A fresh process: in this one the store already exists.
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=cwd, env=env, capture_output=True, text=True, timeout=120, check=False
    )

    assert result.returncode == 0, result.stderr
    assert Path(result.stdout.strip().splitlines()[-1]) == expected
