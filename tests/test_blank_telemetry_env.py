"""A blank timeout env value falls back to the default instead of crashing at import."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SRC = Path(__file__).resolve().parents[1] / "src"

CASES = [
    ("MENHIR_MCP_TIMEOUT", "menhir.mcp.telemetry.tracker", "DEFAULT_MCP_TIMEOUT", 120, 7),
    (
        "MENHIR_TELEMETRY_BUSY_TIMEOUT_S",
        "menhir.infrastructure.telemetry.helpers",
        "_SQLITE_BUSY_TIMEOUT_S",
        5.0,
        7.0,
    ),
]


@pytest.mark.parametrize(("variable", "module", "attribute", "default", "set_value"), CASES)
@pytest.mark.parametrize("raw", ["", "   ", "7"])
def test_blank_timeout_env_uses_the_default(
    tmp_path: Path,
    variable: str,
    module: str,
    attribute: str,
    default: int | float,
    set_value: int | float,
    raw: str,
) -> None:
    env = dict(os.environ, PYTHONPATH=str(SRC))
    env[variable] = raw
    code = f"from {module} import {attribute}\nprint({attribute})\n"
    # A fresh process: import-time constants are read once.
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    expected = set_value if raw.strip() else default
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == repr(expected)
