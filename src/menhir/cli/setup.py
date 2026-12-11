"""Idempotent post-install setup for a Menhir source checkout."""

from __future__ import annotations

import importlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer

from menhir.cli.hook import _entry_has_menhir_hook, install_hooks, installed_capture_state
from menhir.config.graph_backend_config import (
    FALKOR_EXTRA_SPEC,
    FALKOR_REQUIRED_VERSION,
    SETUP_BACKENDS,
    detect_prior_backend,
    falkor_runtime_status,
    resolve_effective_backend,
    resolve_env_file,
    resolve_falkor_db_path,
    validate_backend_options,
)
from menhir.config.settings_model import MemorySettings


class SetupError(RuntimeError):
    """Raised when setup cannot preserve an existing local configuration safely."""


@dataclass(frozen=True)
class SetupItem:
    name: str
    status: str
    detail: str
    required: bool = True


#: Providers `menhir setup --provider` can make fully consistent: the two that back
#: chat, Graphiti extraction, and embeddings end to end.
SETUP_PROVIDERS = ("local", "openai")

#: Keys written for each provider. A value of ``None`` means "ensure the key exists,
#: never overwrite a non-empty value" -- used for secrets the operator fills in.
_PROVIDER_KEYS: dict[str, dict[str, str | None]] = {
    "local": {
        "LLM_CHAT_PROVIDER": "local",
        "GRAPHITI_LLM_PROVIDER": "local",
        "GRAPHITI_EMBED_PROVIDER": "local",
        "LOCAL_LLM_BASE_URL": None,
        "LOCAL_LLM_CHAT_MODEL": None,
        "LOCAL_LLM_EMBED_MODEL": None,
    },
    "openai": {
        "LLM_CHAT_PROVIDER": "openai",
        "GRAPHITI_LLM_PROVIDER": "openai",
        "GRAPHITI_EMBED_PROVIDER": "openai",
        "OPENAI_API_KEY": None,
        "OPENAI_CHAT_MODEL": None,
        "OPENAI_EMBED_MODEL": None,
    },
}

# Fill absent/blank operational defaults, never replace an operator's model/URL.
_PROVIDER_DEFAULTS = {
    "local": {
        "LOCAL_LLM_BASE_URL": MemorySettings.local_llm_base_url,
        "LOCAL_LLM_CHAT_MODEL": MemorySettings.local_llm_chat_model,
    },
    "openai": {
        "OPENAI_CHAT_MODEL": MemorySettings.openai_chat_model,
        "OPENAI_EMBED_MODEL": MemorySettings.openai_embed_model,
    },
}

#: Credentials matching the root docker-compose.yml Neo4j service.
COMPOSE_NEO4J_KEYS: dict[str, str | None] = {
    "NEO4J_URI": "bolt://localhost:7687",
    "NEO4J_USER": "neo4j",
    "NEO4J_PASSWORD": "password",
    "NEO4J_DATABASE": "neo4j",
}


def _split_env_line(line: str) -> tuple[str, str, str] | None:
    """Return (prefix, key, value) for ``KEY=value``, ``export KEY=value``, or ``# KEY=value`` lines, else None."""

    stripped = line.lstrip()
    prefix = ""
    if stripped.startswith("#"):
        prefix = "#"
        stripped = stripped[1:].lstrip()
    if stripped.startswith("export ") and "=" in stripped[7:]:
        stripped = stripped[7:].lstrip()
    if "=" not in stripped:
        return None
    key, _, value = stripped.partition("=")
    key = key.strip()
    if not key or not all(ch.isalnum() or ch == "_" for ch in key):
        return None
    return prefix, key, value


def _format_env_value(value: str) -> str:
    """Format a dotenv value so python-dotenv (interpolate=False) round-trips it verbatim."""

    if not value:
        return ""
    needs_quotes = any(
        ch.isspace() or ch in {"#", '"', "'", "$", "`", "\\", "=", "\r", "\n"} for ch in value
    )
    if not needs_quotes:
        return value
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def _is_interactive_stdin() -> bool:
    """True when stdin is attached to an interactive terminal."""

    return sys.stdin.isatty()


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


def upsert_env_keys(
    env_path: Path, updates: dict[str, str | None], *, preserve_nonempty: bool = False,
) -> list[str]:
    """Set keys in a dotenv file, preserving every other line. Returns the changes made.

    - Active ``KEY=`` or ``export KEY=`` lines are rewritten in place (only when the effective
      parsed value differs); earlier duplicate active lines for the same key are removed so
      ``python-dotenv`` reads the written value unambiguously.
    - A commented ``# KEY=`` line is uncommented in place.
    - A missing key is appended.
    - Values with spaces, comments, quotes, or ``$`` are quoted so they round-trip verbatim
      through ``python-dotenv``.
    - ``None`` values mean *ensure present*: an existing active line with a non-empty
      value is left untouched, otherwise ``KEY=`` is written so the operator sees what
      to fill in. Secrets therefore never get overwritten by re-running setup.
    - ``preserve_nonempty`` fills missing or blank defaults while retaining operator values.
    """

    from dotenv import dotenv_values

    lines = env_path.read_text(encoding="utf-8").split("\n") if env_path.exists() else [""]
    parsed_effective = dotenv_values(env_path, interpolate=False) if env_path.is_file() else {}
    changes: list[str] = []
    active_indices: dict[str, list[int]] = {}
    commented_idx: dict[str, int] = {}
    for i, line in enumerate(lines):
        parsed = _split_env_line(line)
        if parsed is None:
            continue
        prefix, key, _ = parsed
        if prefix == "":
            active_indices.setdefault(key, []).append(i)
        elif prefix == "#" and key not in commented_idx:
            commented_idx[key] = i

    drop_indices: set[int] = set()
    for key, desired in updates.items():
        if key in active_indices:
            idxs = active_indices[key]
            last_i = idxs[-1]
            eff_raw = parsed_effective.get(key)
            if eff_raw is None:
                _, _, current_raw = _split_env_line(lines[last_i])  # type: ignore[misc]
                effective_current = current_raw.strip().strip("'\"")
            else:
                effective_current = str(eff_raw).strip()
            if desired is None or (preserve_nonempty and effective_current):
                continue  # Keep ensure-present entries and explicit operator choices.
            if effective_current != desired or len(idxs) > 1:
                lines[last_i] = f"{key}={_format_env_value(desired)}"
                for dup_i in idxs[:-1]:
                    drop_indices.add(dup_i)
                changes.append(f"set {key}")
            continue
        formatted = "" if desired is None else _format_env_value(desired)
        if key in commented_idx:
            lines[commented_idx[key]] = f"{key}={formatted}"
            changes.append(f"enabled {key}")
            continue
        if lines and lines[-1] == "":
            lines.insert(len(lines) - 1, f"{key}={formatted}")
        else:
            lines.append(f"{key}={formatted}")
        changes.append(f"added {key}")

    if changes:
        final_lines = [line for i, line in enumerate(lines) if i not in drop_indices]
        _atomic_write_text(env_path, "\n".join(final_lines))
    return changes


#: Written into a generated `.env` when there is no checkout to copy `.env.example` from.
#: Deliberately short: the annotated template lives in the repository, and `menhir check`
#: names any key that is actually missing, so duplicating 380 lines of commentary into the
#: wheel would only create a second copy to drift.
_GENERATED_ENV_HEADER = """# Menhir configuration, generated by `menhir setup` outside a source checkout.
# Full annotated template: https://github.com/Archolith/menhir/blob/main/.env.example
# `menhir check` names every key still needed.
"""

#: The bundled Neo4j `--compose-neo4j` starts when there is no repository compose file. Kept
#: byte-identical to the repository's docker-compose.yml; the credentials match
#: COMPOSE_NEO4J_KEYS, which setup writes into .env at the same time.
_GENERATED_COMPOSE = """services:
  neo4j:
    image: neo4j:5-community
    container_name: menhir-neo4j
    environment:
      NEO4J_AUTH: neo4j/password
      NEO4J_PLUGINS: '["apoc"]'
    ports:
      - "7474:7474"   # Browser UI
      - "7687:7687"   # Bolt protocol
    volumes:
      - neo4j_data:/data

volumes:
  neo4j_data:
"""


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


def inspect_setup(
    repo: Path,
    *,
    check_env: bool = True,
    check_git_hooks: bool = True,
    check_claude_hooks: bool = False,
    hook_location: str = "project",
) -> list[SetupItem]:
    """Return filesystem-only setup status without contacting Menhir dependencies."""
    items: list[SetupItem] = []

    if check_env:
        env_path = resolve_env_file(repo)
        items.append(
            SetupItem(
                "environment",
                "ok" if env_path.exists() else "missing",
                str(env_path),
            )
        )

    if check_git_hooks:
        pre_push = repo / ".githooks" / "pre-push"
        hooks_path = _git_hooks_path(repo)
        if not pre_push.is_file():
            items.append(SetupItem("git-hooks", "error", f"Missing managed hook: {pre_push}"))
        elif _is_managed_hooks_path(hooks_path):
            items.append(SetupItem("git-hooks", "ok", "core.hooksPath=.githooks"))
        elif hooks_path:
            items.append(SetupItem("git-hooks", "custom", f"core.hooksPath={hooks_path}"))
        else:
            items.append(SetupItem("git-hooks", "missing", "core.hooksPath is not configured"))

    if check_claude_hooks:
        installed = _claude_hooks_installed(repo, hook_location)
        items.append(
            SetupItem(
                "claude-hooks",
                "ok" if installed else "missing",
                str(_claude_settings_path(repo, hook_location)),
            )
        )

    return items


def apply_setup(
    repo: Path,
    *,
    create_env: bool = True,
    configure_git_hooks: bool = True,
    force_git_hooks: bool = False,
    install_claude: bool = False,
    capture_turns: bool | None = None,
    hook_location: str = "project",
    workspace: str = "",
    provider: str | None = None,
    compose_neo4j: bool = False,
    backend: str | None = None,
    falkor_path: str | None = None,
) -> list[str]:
    """Apply safe checkout setup and return a list of changes made."""
    changes: list[str] = []

    provider = provider.strip().lower() if provider else None
    if provider is not None and provider not in SETUP_PROVIDERS:
        raise SetupError(f"--provider must be one of {', '.join(SETUP_PROVIDERS)}.")
    env_path = resolve_env_file(repo)
    backend = backend.strip().lower() if backend else None
    try:
        effective_backend = resolve_effective_backend(explicit_backend=backend, env_path=env_path)
        validate_backend_options(
            effective_backend=effective_backend,
            explicit_backend=backend,
            compose_neo4j=compose_neo4j,
            falkor_path=falkor_path,
            create_env=create_env,
            provider=provider,
        )
    except ValueError as exc:
        raise SetupError(str(exc)) from exc

    if backend == "falkor":
        platform_note = _falkor_platform_note()
        if platform_note is not None:
            raise SetupError(platform_note)

    explicit_falkor_path = bool(falkor_path and falkor_path.strip())
    try:
        resolved_falkor_path = (
            resolve_falkor_db_path(falkor_path, env_path=env_path)
            if (backend == "falkor" or explicit_falkor_path)
            else None
        )
    except ValueError as exc:
        raise SetupError(str(exc)) from exc

    hook_location = hook_location.strip().lower()
    if hook_location not in ("project", "user"):
        raise SetupError("--hook-location must be 'project' or 'user'.")
    if install_claude and hook_location == "project" and not workspace.strip():
        raise SetupError("Project Claude hook installation requires --workspace.")
    if install_claude and hook_location == "user" and workspace.strip():
        raise SetupError("User Claude hooks are general-only; omit --workspace.")

    checkout = is_checkout(repo)

    if create_env:
        env_example = repo / ".env.example"
        if not env_path.exists():
            env_path.parent.mkdir(parents=True, exist_ok=True)
            if not env_example.is_file() and checkout:
                raise SetupError(f"Missing environment template: {env_example}")
            if env_example.is_file():
                shutil.copyfile(env_example, env_path)
            else:
                env_path.write_text(_GENERATED_ENV_HEADER, encoding="utf-8", newline="\n")
            # copyfile copies CONTENTS only, so the new file lands at the process
            # default mode (typically 0o644). This file holds the Neo4j password and
            # every API key, so restrict it before the operator is told to fill it in.
            env_path.chmod(0o600)
            changes.append(f"created {env_path}")
            changes.extend(_restrict_secret_file(env_path))
        env_updates: dict[str, str | None] = {}
        if compose_neo4j:
            env_updates.update(COMPOSE_NEO4J_KEYS)
        if provider is not None:
            env_updates.update(_PROVIDER_KEYS[provider])
        if backend is not None:
            env_updates["MENHIR_GRAPH_BACKEND"] = backend
        if env_updates:
            changes.extend(upsert_env_keys(env_path, env_updates))
        if resolved_falkor_path is not None:
            changes.extend(
                upsert_env_keys(
                    env_path,
                    {"MENHIR_FALKOR_PATH": str(resolved_falkor_path)},
                    preserve_nonempty=not explicit_falkor_path,
                )
            )
        if provider is not None:
            changes.extend(upsert_env_keys(env_path, _PROVIDER_DEFAULTS[provider], preserve_nonempty=True))

    if configure_git_hooks and not checkout:
        # Nothing to hook: a pip install has no working tree. Reported rather than skipped
        # silently, so the absence is visible in the change list.
        changes.append("skipped Git hooks (no source checkout)")
    elif configure_git_hooks:
        pre_push = repo / ".githooks" / "pre-push"
        if not pre_push.is_file():
            raise SetupError(f"Missing managed Git hook: {pre_push}")

        current = _git_hooks_path(repo)
        if current and not _is_managed_hooks_path(current) and not force_git_hooks:
            raise SetupError(
                f"Refusing to replace custom core.hooksPath={current!r}. "
                "Re-run with --force-git-hooks after merging any existing hooks."
            )
        if not _is_managed_hooks_path(current):
            result = _run_git(repo, "config", "--local", "core.hooksPath", ".githooks")
            if result.returncode != 0:
                raise SetupError(result.stderr.strip() or "Could not configure Git hooks.")
            changes.append("configured core.hooksPath=.githooks")

        if os.name != "nt":
            mode = pre_push.stat().st_mode
            executable_mode = mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
            if executable_mode != mode:
                pre_push.chmod(executable_mode)
                changes.append(f"made {pre_push} executable")

    if install_claude:
        settings_path, commands = install_hooks(
            location=hook_location,
            workspace=workspace,
            project_dir=repo,
            capture_turns=capture_turns,
        )
        changes.append(f"installed Claude-compatible hooks in {settings_path}")
        if "capture" in commands:
            changes.append("enabled turn capture (UserPromptSubmit) for counts and current values")

    return changes


def _install_windows_watchdog(repo: Path) -> None:
    if os.name != "nt":
        raise SetupError("--install-watchdog is available only on Windows.")
    powershell = shutil.which("pwsh") or shutil.which("powershell")
    if not powershell:
        raise SetupError("PowerShell was not found; cannot install the Windows watchdog task.")
    script = repo / "scripts" / "start-server.ps1"
    result = subprocess.run(
        [powershell, "-NonInteractive", "-File", str(script), "-Action", "install-task"],
        cwd=repo,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise SetupError(result.stderr.strip() or result.stdout.strip() or "Watchdog installation failed.")


def _print_items(items: list[SetupItem]) -> None:
    labels = {"ok": "OK", "missing": "MISSING", "custom": "CUSTOM", "error": "ERROR"}
    for item in items:
        typer.echo(f"[{labels.get(item.status, item.status.upper())}] {item.name}: {item.detail}")


def _prompt_fresh_backend() -> str:
    note = _falkor_platform_note()
    warning = _falkor_platform_warning() if note is None else None
    if note:
        typer.echo(note)
    elif warning:
        typer.echo(warning)
    default_backend = "neo4j" if (note or warning) else "falkor"
    while True:
        choice = typer.prompt(
            "Which graph backend do you want to use? [falkor/neo4j]", default=default_backend
        ).strip().lower()
        if choice in SETUP_BACKENDS:
            return choice
        typer.echo(f"Invalid choice {choice!r}; enter one of: {', '.join(SETUP_BACKENDS)}.")


def _confirm_backend_switch(
    prior_backend: str, selected_backend: str, *, yes_switch_backend: bool
) -> None:
    typer.echo(
        f"Warning: switching graph backend from '{prior_backend}' to '{selected_backend}' "
        "does NOT migrate existing memories."
    )
    if yes_switch_backend:
        return
    if not _is_interactive_stdin():
        raise SetupError(
            f"Refusing to switch graph backend from '{prior_backend}' to '{selected_backend}' "
            "without a TTY. Re-run with --yes-switch-backend to confirm."
        )
    if not typer.confirm(
        f"Switch configured backend from '{prior_backend}' to '{selected_backend}'?",
        default=False,
    ):
        raise SetupError("Backend switch cancelled; existing configuration preserved.")


def _ensure_falkor_runtime(target_backend: str) -> tuple[bool, bool]:
    if target_backend != "falkor":
        return False, False
    runtime_ok, installed_ver = _falkor_runtime_status()
    if runtime_ok:
        return False, False
    if installed_ver and installed_ver != FALKOR_REQUIRED_VERSION:
        typer.echo(f"Found falkordblite=={installed_ver}; Menhir requires {FALKOR_EXTRA_SPEC}.")
    if _is_interactive_stdin() and typer.confirm(
        f"Install optional embedded FalkorDBLite runtime ({FALKOR_EXTRA_SPEC}) now?",
        default=True,
    ):
        _install_falkor_runtime()
        return True, False
    return False, True


def _prepare_backend_selection(
    *,
    env_path: Path,
    create_env: bool,
    backend: str | None,
    compose_neo4j: bool,
    falkor_path: str | None,
    provider: str | None,
    yes_switch_backend: bool,
) -> tuple[str | None, str, bool, bool]:
    """Prompt (if needed), validate, confirm switches, and optionally install FalkorDBLite
    before `.env` is mutated. Returns `(selected_backend, target_backend, installed_runtime, needs_hint)`."""
    prior_backend = detect_prior_backend(env_path) if create_env else None
    selected_backend = backend.strip().lower() if backend else None
    prompted_fresh = False
    if (
        create_env
        and selected_backend is None
        and not compose_neo4j
        and _is_interactive_stdin()
        and prior_backend is None
    ):
        selected_backend = _prompt_fresh_backend()
        prompted_fresh = True

    try:
        target_backend = resolve_effective_backend(
            explicit_backend=selected_backend,
            env_path=env_path if env_path.is_file() else None,
        )
        validate_backend_options(
            effective_backend=target_backend,
            explicit_backend=selected_backend,
            compose_neo4j=compose_neo4j,
            falkor_path=falkor_path,
            create_env=create_env,
            provider=provider,
        )
    except ValueError as exc:
        raise SetupError(str(exc)) from exc
    if selected_backend == "falkor":
        platform_note = _falkor_platform_note()
        if platform_note is not None:
            raise SetupError(platform_note)
    if target_backend == "falkor" and not prompted_fresh:
        platform_warning = _falkor_platform_warning()
        if platform_warning is not None:
            typer.echo(platform_warning)

    if (
        create_env
        and selected_backend is not None
        and prior_backend is not None
        and selected_backend != prior_backend
    ):
        _confirm_backend_switch(
            prior_backend, selected_backend, yes_switch_backend=yes_switch_backend
        )

    installed_runtime, needs_runtime_hint = _ensure_falkor_runtime(target_backend)
    return selected_backend, target_backend, installed_runtime, needs_runtime_hint


def _resolve_capture_turns(
    capture_turns: bool | None, *, install_claude: bool, hook_location: str, checkout: Path
) -> bool | None:
    if capture_turns is not None and not install_claude:
        typer.echo("--capture-turns/--no-capture-turns needs --install-claude-hooks; ignored.")
    if not install_claude:
        return None
    if capture_turns is not None:
        return capture_turns
    if not sys.stdin.isatty():
        return None
    previous = installed_capture_state(hook_location, checkout)
    return typer.confirm(
        "Also record what you type to Menhir so counts and current values work?\n"
        "  Only prompts matching a keyword filter (about 1 in 5 in testing) are kept, scrubbed of\n"
        "  secrets, in your own Menhir. You can remove it any time with `menhir hook uninstall`.",
        default=previous is not False,
    )


def setup(
    repo: Annotated[
        Path | None,
        typer.Option(help="Menhir source checkout (default: search from cwd)."),
    ] = None,
    check: Annotated[
        bool,
        typer.Option("--check", help="Inspect only; do not change files or config."),
    ] = False,
    create_env: Annotated[
        bool,
        typer.Option("--env/--no-env", help="Create .env from .env.example if missing."),
    ] = True,
    git_hooks: Annotated[
        bool,
        typer.Option("--git-hooks/--no-git-hooks", help="Configure repository-managed Git hooks."),
    ] = True,
    force_git_hooks: Annotated[
        bool,
        typer.Option(help="Replace a different existing core.hooksPath."),
    ] = False,
    install_claude: Annotated[
        bool,
        typer.Option("--install-claude-hooks", help="Install opt-in Claude-compatible recall hooks."),
    ] = False,
    capture_turns: Annotated[
        bool | None,
        typer.Option(
            "--capture-turns/--no-capture-turns",
            help="With --install-claude-hooks: also record what you type (prompts that pass a keyword filter) "
            "as user statements in your own Menhir, so counts and current values work. Asked when omitted.",
        ),
    ] = None,
    hook_location: Annotated[str, typer.Option(help="Claude hook location: project or user.")] = "project",
    workspace: Annotated[str, typer.Option(help="Workspace key required for project Claude hooks.")] = "",
    install_watchdog: Annotated[
        bool,
        typer.Option(help="Install the opt-in Windows login watchdog task."),
    ] = False,
    provider: Annotated[
        str | None,
        typer.Option(help="Write a consistent LLM provider block into .env: local or openai."),
    ] = None,
    compose_neo4j: Annotated[
        bool,
        typer.Option("--compose-neo4j", help="Point .env at the root docker-compose.yml Neo4j (neo4j/password)."),
    ] = False,
    backend: Annotated[
        str | None,
        typer.Option(
            "--backend",
            help="Graph backend to configure in .env: falkor (embedded, Linux/WSL2; macOS untested) or neo4j (Bolt/Docker). "
            "Asked interactively when unset.",
        ),
    ] = None,
    falkor_path: Annotated[
        str | None,
        typer.Option("--falkor-path", help="Embedded FalkorDBLite .rdb path when --backend falkor is selected."),
    ] = None,
    yes_switch_backend: Annotated[
        bool,
        typer.Option(
            "--yes-switch-backend",
            help="Confirm switching an existing installation from one graph backend to another in non-interactive mode.",
        ),
    ] = False,
) -> None:
    """Finish safe post-install setup and report conditional next steps."""
    try:
        checkout = find_home(repo or Path.cwd(), explicit=repo is not None)
        hook_location = hook_location.strip().lower()
        if hook_location not in ("project", "user"):
            raise SetupError("--hook-location must be 'project' or 'user'.")

        if check:
            items = inspect_setup(
                checkout,
                check_env=create_env,
                check_git_hooks=git_hooks,
                check_claude_hooks=install_claude,
                hook_location=hook_location,
            )
            typer.echo(f"Menhir setup check: {checkout}")
            _print_items(items)
            if any(item.required and item.status != "ok" for item in items):
                raise typer.Exit(1)
            typer.echo("Next: run 'menhir setup' to apply, then 'menhir up' to start the server.")
        else:
            capture_enabled = _resolve_capture_turns(
                capture_turns,
                install_claude=install_claude,
                hook_location=hook_location,
                checkout=checkout,
            )
            env_path = resolve_env_file(checkout)
            (
                selected_backend,
                target_backend,
                installed_runtime,
                needs_runtime_hint,
            ) = _prepare_backend_selection(
                env_path=env_path,
                create_env=create_env,
                backend=backend,
                compose_neo4j=compose_neo4j,
                falkor_path=falkor_path,
                provider=provider,
                yes_switch_backend=yes_switch_backend,
            )

            changes = apply_setup(
                checkout,
                create_env=create_env,
                configure_git_hooks=git_hooks,
                force_git_hooks=force_git_hooks,
                install_claude=install_claude,
                capture_turns=capture_enabled,
                hook_location=hook_location,
                workspace=workspace,
                provider=provider,
                compose_neo4j=compose_neo4j,
                backend=selected_backend,
                falkor_path=falkor_path,
            )
            if installed_runtime:
                changes.append(f"installed {FALKOR_EXTRA_SPEC}")
            elif needs_runtime_hint:
                typer.echo(
                    'Install embedded FalkorDBLite runtime with: pip install "archolith-menhir[falkor]"'
                )
            if install_watchdog:
                _install_windows_watchdog(checkout)
                changes.append("installed the menhir-watchdog scheduled task")
            typer.echo(f"Menhir setup complete: {checkout}")
            if changes:
                for change in changes:
                    typer.echo(f"[CHANGED] {change}")
            else:
                typer.echo("[OK] already configured")
            if install_claude and not any("turn capture" in change for change in changes):
                typer.echo(
                    "Turn capture is off; rerun with --capture-turns to record user statements for counts."
                )
            # End where `menhir up --check` would: the same tier report, one next command.
            # Three cold-start evaluators read "Next: configure .env, check, serve" here and
            # never tried `up`; showing the report removes the choice.
            if create_env:
                from menhir.cli.up import next_step_hint, report_readiness

                typer.echo("")
                _capabilities, blocking = report_readiness(checkout)
                typer.echo(next_step_hint(blocking, backend=target_backend or "neo4j"))
            else:
                typer.echo("Next: run 'menhir up' to start the server.")
        typer.echo("Optional capture integrations: docs/post-install.md and scripts/hooks/README.md")
        if not check:
            typer.echo("What Menhir stores and how to remove it: docs/your-data.md")
    except typer.Exit:
        raise
    except (OSError, SetupError, ValueError, json.JSONDecodeError) as exc:
        typer.echo(f"Setup failed: {exc}", err=True)
        raise typer.Exit(1) from exc


__all__ = [
    "COMPOSE_NEO4J_KEYS",
    "FALKOR_EXTRA_SPEC",
    "SETUP_BACKENDS",
    "SETUP_PROVIDERS",
    "SetupError",
    "SetupItem",
    "apply_setup",
    "upsert_env_keys",
    "find_checkout",
    "find_home",
    "is_checkout",
    "inspect_setup",
    "setup",
]


def _restrict_secret_file(path: Path) -> list[str]:
    """Tighten a secret-bearing file's ACL on Windows, where ``chmod`` cannot (CF-43).

    ``os.chmod`` on win32 toggles ONE bit -- the read-only attribute -- and does nothing to the
    ACL. So ``env_path.chmod(0o600)`` above is correct and sufficient on POSIX and inert on the
    platform this project is primarily developed on: the file stays readable by every account on
    the machine. The finding was closed on the POSIX half alone.

    `icacls` is the supported way to do this without a pywin32 dependency: strip inheritance and
    grant only the current user. Best-effort by design -- a setup command must not fail because
    an ACL could not be tightened, and the caller is told either way rather than being left to
    assume it worked.
    """
    if sys.platform != "win32":
        return []

    user = os.environ.get("USERNAME") or ""
    if not user:
        return [f"WARNING: could not restrict {path}: USERNAME is unset"]
    domain = os.environ.get("USERDOMAIN") or ""
    # Joined rather than interpolated: a literal backslash inside an f-string is an escape
    # sequence waiting to be mangled, and DOMAIN\user is exactly the shape icacls expects.
    principal = "\\".join([domain, user]) if domain else user

    try:
        completed = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:F"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"WARNING: could not restrict {path} to {principal}: {exc}"]

    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        return [
            f"WARNING: could not restrict {path} to {principal}: "
            f"icacls exited {completed.returncode}: {detail[0] if detail else 'no output'}"
        ]
    return [f"restricted {path} to {principal} (ACL)"]
