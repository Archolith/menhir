"""The `setup` typer command.

Part of menhir.cli.setup; re-exported by that facade.
"""

from __future__ import annotations

import json
import typer
from pathlib import Path
from typing import Annotated
from menhir.config.graph_backend_config import FALKOR_EXTRA_SPEC, resolve_env_file
from menhir.cli.cli_setup_core import SetupError
from menhir.cli.cli_setup_apply import inspect_setup, apply_setup
from menhir.cli.cli_setup_discovery import find_home
from menhir.cli.cli_setup_interactive import (
    _install_windows_watchdog, _print_items, _prepare_backend_selection, _resolve_capture_turns,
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
            help="Graph backend to configure in .env: neo4j (Bolt/Docker, the supported default) or "
            "falkor (embedded, experimental; Linux/WSL2 only, macOS untested). Use neo4j for data you depend on. "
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
        checkout = find_home(repo or Path.cwd(), explicit=repo is not None, create=not check)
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
