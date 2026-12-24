"""Setup inspection and application.

Part of menhir.cli.setup; re-exported by that facade.
"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path
from menhir.cli.hook import install_hooks
from menhir.config.graph_backend_config import (
    resolve_effective_backend, resolve_env_file, resolve_falkor_db_path, validate_backend_options,
)
from menhir.cli.cli_setup_core import (
    SETUP_PROVIDERS, _PROVIDER_KEYS, _PROVIDER_DEFAULTS, COMPOSE_NEO4J_KEYS, SetupError, SetupItem, _restrict_secret_file,
)
from menhir.cli.cli_setup_discovery import (
    is_checkout, _run_git, _git_hooks_path, _is_managed_hooks_path, _claude_settings_path, _claude_hooks_installed,
)
from menhir.cli.cli_setup_envwrite import upsert_env_keys, plan_env_text, _GENERATED_ENV_HEADER
from menhir.cli.cli_setup_falkor import _falkor_platform_note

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

    if check_git_hooks and not is_checkout(repo):
        # An installed package has no repository to hook; apply_setup skips this too.
        items.append(SetupItem("git-hooks", "skipped", "no source checkout", required=False))
    elif check_git_hooks:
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

    env_path = resolve_env_file(repo)
    _require_env_file_or_absent(env_path)
    provider, backend = _validated_env_options(
        env_path,
        provider=provider,
        backend=backend,
        compose_neo4j=compose_neo4j,
        falkor_path=falkor_path,
        create_env=create_env,
    )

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
        for updates, preserve_nonempty in _env_update_steps(
            provider,
            backend=backend,
            compose_neo4j=compose_neo4j,
            resolved_falkor_path=resolved_falkor_path,
            explicit_falkor_path=explicit_falkor_path,
        ):
            changes.extend(upsert_env_keys(env_path, updates, preserve_nonempty=preserve_nonempty))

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


def preview_env_setup(
    repo: Path, *, provider: str | None = None, compose_neo4j: bool = False,
) -> tuple[str, list[str]]:
    """Return the `.env` text and changes setup would apply, writing nothing to disk."""

    env_path = resolve_env_file(repo)
    _require_env_file_or_absent(env_path)
    provider, _ = _validated_env_options(
        env_path,
        provider=provider,
        backend=None,
        compose_neo4j=compose_neo4j,
        falkor_path=None,
        create_env=True,
    )
    text, changes = _planned_env_text(repo, env_path)
    for updates, preserve_nonempty in _env_update_steps(
        provider,
        backend=None,
        compose_neo4j=compose_neo4j,
        resolved_falkor_path=None,
        explicit_falkor_path=False,
    ):
        text, step_changes = plan_env_text(text, updates, preserve_nonempty=preserve_nonempty)
        changes.extend(step_changes)
    return text, changes


def _require_env_file_or_absent(env_path: Path) -> None:
    """Refuse a resolved `.env` path that exists but is not a regular file.

    Reading such a path fails with a platform-specific OSError (a directory gives
    "[Errno 13] Permission denied" on Windows, IsADirectoryError on POSIX), and the real
    `menhir up` path would silently skip it. Both setup paths refuse with one message.
    """

    if env_path.exists() and not env_path.is_file():
        raise SetupError(
            f"Cannot use {env_path} as the environment file: it exists and is not a regular file."
        )


def _planned_env_text(repo: Path, env_path: Path) -> tuple[str, list[str]]:
    """Return the `.env` text setup starts from and the `created` change when it is new."""

    if env_path.exists():
        return env_path.read_text(encoding="utf-8"), []
    env_example = repo / ".env.example"
    if not env_example.is_file() and is_checkout(repo):
        raise SetupError(f"Missing environment template: {env_example}")
    text = (
        env_example.read_text(encoding="utf-8")
        if env_example.is_file()
        else _GENERATED_ENV_HEADER
    )
    return text, [f"created {env_path}"]


def _validated_env_options(
    env_path: Path,
    *,
    provider: str | None,
    backend: str | None,
    compose_neo4j: bool,
    falkor_path: str | None,
    create_env: bool,
) -> tuple[str | None, str | None]:
    """Validate provider and backend options; return the normalized ``(provider, backend)``."""

    provider = provider.strip().lower() if provider else None
    if provider is not None and provider not in SETUP_PROVIDERS:
        raise SetupError(f"--provider must be one of {', '.join(SETUP_PROVIDERS)}.")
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
    return provider, backend


def _env_update_steps(
    provider: str | None,
    *,
    backend: str | None,
    compose_neo4j: bool,
    resolved_falkor_path: Path | None,
    explicit_falkor_path: bool,
) -> list[tuple[dict[str, str | None], bool]]:
    """Return the ordered ``(updates, preserve_nonempty)`` `.env` steps setup applies."""

    steps: list[tuple[dict[str, str | None], bool]] = []
    env_updates: dict[str, str | None] = {}
    if compose_neo4j:
        env_updates.update(COMPOSE_NEO4J_KEYS)
    if provider is not None:
        env_updates.update(_PROVIDER_KEYS[provider])
    if backend is not None:
        env_updates["MENHIR_GRAPH_BACKEND"] = backend
    if env_updates:
        steps.append((env_updates, False))
    if resolved_falkor_path is not None:
        steps.append(
            ({"MENHIR_FALKOR_PATH": str(resolved_falkor_path)}, not explicit_falkor_path)
        )
    if provider is not None:
        steps.append((_PROVIDER_DEFAULTS[provider], True))
    return steps
