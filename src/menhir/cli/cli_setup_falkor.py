"""FalkorDB runtime status, platform notes, and install.

Part of menhir.cli.setup; re-exported by that facade.
"""

from __future__ import annotations

import importlib
import os
import platform
import re
import stat
import subprocess
import sys
from pathlib import Path
from menhir.config.graph_backend_config import (
    FALKOR_EXTRA_SPEC, FALKOR_REQUIRED_VERSION, falkor_runtime_status,
)
from menhir.cli.cli_setup_core import SetupError

def _falkor_runtime_status() -> tuple[bool, str | None]:
    """Return ``(ok, installed_version)`` for the qualified FalkorDBLite runtime."""

    return falkor_runtime_status()


def _falkor_platform_note() -> str | None:
    """Return a blocking error when embedded FalkorDBLite cannot run on this platform, else None."""

    if sys.platform == "win32":
        return "Embedded FalkorDBLite requires Linux (glibc >= 2.39) or WSL2 (macOS is untested); use Neo4j on native Windows."
    if sys.platform.startswith("linux"):
        libc, version = platform.libc_ver()
        if libc != "glibc":
            detected = libc or "unknown/musl"
            return (
                f"falkordblite=={FALKOR_REQUIRED_VERSION} requires glibc >= 2.39; "
                f"this Linux system reports {detected!r}. Use Neo4j instead."
            )
        match = re.search(r"(\d+)\.(\d+)", version)
        parsed = (int(match.group(1)), int(match.group(2))) if match else (0, 0)
        if parsed < (2, 39):
            return (
                f"falkordblite=={FALKOR_REQUIRED_VERSION} requires glibc >= 2.39; "
                f"this system reports glibc {version or 'unknown'}. Use Neo4j instead."
            )
    return None


def _falkor_platform_warning() -> str | None:
    """Return a non-blocking warning for platforms where FalkorDBLite is offered but untested."""

    if sys.platform == "darwin":
        return (
            "Warning: embedded FalkorDBLite is not tested or supported on macOS "
            "(CI only tests Linux). Proceed at your own risk, or choose Neo4j."
        )
    return None


def _install_falkor_runtime() -> None:
    """Install the optional embedded FalkorDBLite runtime and verify the installed version."""

    result = subprocess.run(
        [sys.executable, "-m", "pip", "install", FALKOR_EXTRA_SPEC],
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise SetupError(
            result.stderr.strip() or result.stdout.strip() or f"Could not install {FALKOR_EXTRA_SPEC}."
        )
    importlib.invalidate_caches()
    ok, installed_ver = _falkor_runtime_status()
    if not ok:
        raise SetupError(
            f"pip install {FALKOR_EXTRA_SPEC} exited 0, but runtime verification failed "
            f"(installed falkordblite={installed_ver!r}, expected {FALKOR_REQUIRED_VERSION!r})."
        )


def _atomic_write_text(path: Path, payload: str) -> None:
    """Write *payload* to *path* atomically via a same-directory temp file + os.replace."""
    import tempfile

    existing_mode = path.stat().st_mode if path.exists() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
        if existing_mode is not None:
            tmp_path.chmod(stat.S_IMODE(existing_mode))
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
