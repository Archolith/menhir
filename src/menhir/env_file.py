"""One rule for which ``.env`` Menhir reads, and a guard against a dependency reading another.

``python-dotenv``'s ``load_dotenv()`` with no path calls ``find_dotenv()``, which -- whenever
``__main__`` has a ``__file__`` (``python -m menhir.cli``, the installed ``menhir`` script) --
walks up from the *calling file's directory*, not from the current directory. Called from
``site-packages``, that walk reaches the venv's parent and loads whatever ``.env`` lives there.
Called from ``menhir/cli/__init__.py``, it reaches the source checkout. Neither is "the
directory the operator ran the command in", and the two disagree with each other.

``graphiti_core.helpers`` performed exactly such a bare ``load_dotenv()`` at import time up to
0.32.x; 1.0.1 no longer does (no ``dotenv`` use in graphiti_core). The guard stays for any
dependency that still does, and for an older graphiti_core install. Any key
the operator's ``.env`` leaves unset is then silently filled from a bystander file -- observed
as ``GRAPHITI_EMBED_PROVIDER=openai`` appearing in a deployment whose ``.env`` said ``local``.

Menhir therefore (1) always passes an explicit path: ``ENV_FILE`` if set, else the local
``.env`` if present, else ``state_dir()/.env`` if present (where ``menhir setup`` writes on an
install without a checkout, and where ``menhir up`` points ``ENV_FILE``), else nothing;
and (2) turns a dependency's bare ``load_dotenv()`` into a no-op. Operator commands look for the
local ``.env`` in the current directory. Hooks require an absolute ``ENV_FILE`` after home
expansion and only look for a local ``.env`` in their Menhir source checkout.
"""

from __future__ import annotations

import inspect
import logging
import os
from pathlib import Path

import dotenv
import dotenv.main

logger = logging.getLogger(__name__)


def is_checkout(path: Path) -> bool:
    """Return whether a candidate Menhir home has source checkout markers."""
    return (path / "pyproject.toml").is_file() and (path / ".env.example").is_file()


def resolve_env_file(
    *,
    local_dir: Path | None = Path("."),
    allow_relative_state: bool = True,
    allow_relative_explicit: bool = True,
) -> Path | None:
    """Return the ``.env`` Menhir should read.

    ``ENV_FILE`` takes precedence even if its target is missing. Otherwise try ``local_dir/.env``
    (the current directory by default, skipped when ``local_dir`` is ``None``), then
    ``state_dir()/.env``. Hooks can exclude state directories relative to the client's current
    directory by setting ``allow_relative_state=False``. With ``allow_relative_explicit=False``,
    a relative ``ENV_FILE`` raises ``ValueError`` after home expansion. Return ``None`` if no
    candidate exists.
    """

    configured = os.getenv("ENV_FILE", "").strip()
    if configured:
        path = Path(configured).expanduser()
        if not allow_relative_explicit and not path.is_absolute():
            raise ValueError("Set ENV_FILE to an absolute path for Menhir hooks.")
        return path
    if local_dir is not None:
        candidate = local_dir.absolute() / ".env"
        if candidate.is_file():
            return candidate
    from menhir.infrastructure.paths import state_dir

    state_candidate = state_dir() / ".env"
    if not allow_relative_state and not state_candidate.is_absolute():
        return None
    return state_candidate if state_candidate.is_file() else None


def load_menhir_env(
    *,
    override: bool = False,
    local_dir: Path | None = Path("."),
    allow_relative_state: bool = True,
    allow_relative_explicit: bool = True,
) -> Path | None:
    """Load :func:`resolve_env_file` into the process environment. Returns the path used."""

    path = resolve_env_file(
        local_dir=local_dir,
        allow_relative_state=allow_relative_state,
        allow_relative_explicit=allow_relative_explicit,
    )
    if path is None:
        return None
    if not path.is_file():
        # resolve_env_file only returns a non-file for ENV_FILE: the operator pointed at it.
        logger.warning(
            "ENV_FILE target %s is missing or not a file; Menhir continues with the process "
            "environment and defaults.",
            path,
        )
        return None
    _original_load_dotenv(dotenv_path=str(path), override=override)
    return path


_original_load_dotenv = dotenv.main.load_dotenv
_GUARDED_PREFIXES = ("graphiti_core",)


def _caller_module_name() -> str:
    frame = inspect.currentframe()
    try:
        # this function -> guarded load_dotenv -> the caller we want
        caller = frame.f_back.f_back if frame and frame.f_back else None
        if caller is None:
            return ""
        return str(caller.f_globals.get("__name__", ""))
    finally:
        del frame


def _guarded_load_dotenv(dotenv_path=None, *args, **kwargs):  # type: ignore[no-untyped-def]
    if dotenv_path is None and not kwargs.get("stream"):
        module = _caller_module_name()
        if module.split(".")[0] in _GUARDED_PREFIXES:
            return False
    return _original_load_dotenv(dotenv_path, *args, **kwargs)


def install_dotenv_guard() -> None:
    """Make a dependency's path-less ``load_dotenv()`` a no-op. Idempotent."""

    if dotenv.main.load_dotenv is _guarded_load_dotenv:
        return
    dotenv.main.load_dotenv = _guarded_load_dotenv
    dotenv.load_dotenv = _guarded_load_dotenv


__all__ = ["install_dotenv_guard", "load_menhir_env", "resolve_env_file"]
