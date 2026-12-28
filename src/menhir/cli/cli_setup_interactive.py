"""Windows watchdog install and backend-selection prompts.

Part of menhir.cli.setup; re-exported by that facade.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import typer
from pathlib import Path
from menhir.cli.hook import installed_capture_state
from menhir.config.graph_backend_config import (
    FALKOR_EXTRA_SPEC, FALKOR_REQUIRED_VERSION, SETUP_BACKENDS, detect_prior_backend, resolve_effective_backend, validate_backend_options,
)
from menhir.cli.cli_setup_core import SetupError, SetupItem
from menhir.cli.cli_setup_env import _is_interactive_stdin
from menhir.cli.cli_setup_falkor import (
    _falkor_runtime_status, _falkor_platform_note, _falkor_platform_warning, _install_falkor_runtime,
)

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
    while True:
        choice = typer.prompt(
            "Which graph backend do you want to use? [falkor/neo4j] "
            "(neo4j is the supported default; falkor is experimental)",
            default="neo4j",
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
