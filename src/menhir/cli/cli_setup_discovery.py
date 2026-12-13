"""Checkout/home discovery and Claude hook detection.

Part of menhir.cli.setup; re-exported by that facade.
"""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path
from menhir.cli.hook import _entry_has_menhir_hook
from menhir.cli.cli_setup_core import SetupError

def is_checkout(path: Path) -> bool:
    """True when *path* is a Menhir source checkout rather than a state directory."""

    return (path / "pyproject.toml").is_file() and (path / ".env.example").is_file()


def find_home(start: Path, *, explicit: bool = False) -> Path:
    """Return the directory Menhir should configure itself in.

    A source checkout when one is found -- that is where `.env`, the compose file and the
    managed Git hooks belong. Otherwise the state directory (`MENHIR_STATE_DIR`, else
    `~/.menhir`), which is what a `pip install` has: no repository, but a home for `.env` all
    the same. Without this, every documented first command failed on a pip install with
    "requires a source checkout".

    ``explicit`` is set when the user named a path with ``--repo``: that is a statement about
    where the checkout is, so a wrong path should say so rather than silently configuring
    somewhere else.
    """

    try:
        return find_checkout(start)
    except SetupError:
        if explicit:
            raise
        from menhir.infrastructure.paths import state_dir

        home = state_dir()
        home.mkdir(parents=True, exist_ok=True)
        return home


def find_checkout(start: Path) -> Path:
    """Find the nearest checkout whose package metadata identifies Menhir."""
    candidate = start.expanduser().resolve()
    if candidate.is_file():
        candidate = candidate.parent

    for directory in (candidate, *candidate.parents):
        pyproject = directory / "pyproject.toml"
        if not pyproject.is_file():
            continue
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        if data.get("project", {}).get("name") == "archolith-menhir":
            return directory

    raise SetupError(
        "Menhir setup requires a source checkout. Run it from the cloned repository "
        "or pass --repo PATH."
    )


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        capture_output=True,
        check=False,
    )


def _git_hooks_path(repo: Path) -> str:
    result = _run_git(repo, "config", "--local", "--get", "core.hooksPath")
    if result.returncode not in (0, 1):
        raise SetupError(result.stderr.strip() or "Could not read local Git hook configuration.")
    return result.stdout.strip()


def _is_managed_hooks_path(value: str) -> bool:
    return value.replace("\\", "/").rstrip("/") == ".githooks"


def _claude_settings_path(repo: Path, location: str) -> Path:
    if location == "user":
        return Path.home() / ".claude" / "settings.json"
    return repo / ".claude" / "settings.local.json"


def _claude_hooks_installed(repo: Path, location: str) -> bool:
    path = _claude_settings_path(repo, location)
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    hooks = data.get("hooks", {}) if isinstance(data, dict) else {}
    for event in ("UserPromptSubmit", "Stop", "SessionStart"):
        entries = hooks.get(event, []) if isinstance(hooks, dict) else []
        if not any(_entry_has_menhir_hook(entry) for entry in entries):
            return False
    return True
