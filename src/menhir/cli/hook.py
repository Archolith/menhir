"""Hook subcommand group: run, install, uninstall."""

from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

if TYPE_CHECKING:
    from menhir.cli.bootstrap import HookServices
    from menhir.config import MemorySettings

from menhir.cli.output import (
    HOOK_EVENT_NAMES,
    DEFAULT_HOOK_TOKEN_BUDGET,
    REMINDER_LIMIT,
    HookListLayout,
    compute_list_layout,
    detect_write_signals,
    format_hook_output,
    format_save_checkpoint,
    hook_context_max_tokens,
    rendered_todo_uuids,
    format_temporal_line,
    format_write_nudge,
    should_run_this_turn,
    wrap_hook_response,
)

hook_app = typer.Typer(name="hook", help="Claude Code hook integration.")

MIN_PROMPT_LEN = 15
_HOOK_MARKER = "menhir.cli"
CONTEXT_TIMEOUT_S: float = 8.0


def _entry_has_menhir_hook(entry: object) -> bool:
    """True when `entry` is a settings hook-entry containing a menhir hook command.

    Total on arbitrary JSON: `~/.claude/settings.json` is hand-edited, so a malformed
    entry is expected input, not an exceptional one. Returns False rather than raising
    so a bad entry cannot abort an uninstall part-way through.
    """
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    for hook in hooks:
        if not isinstance(hook, dict):
            continue
        command = hook.get("command")
        if isinstance(command, str) and _HOOK_MARKER in command:
            return True
    return False


def _strip_menhir_hook_commands(entry: object) -> tuple[int, int]:
    """Remove menhir hook commands from one entry in place, keeping the rest.

    A settings entry can co-register third-party commands alongside menhir's, so
    removal is per command, not per entry: the entry survives while any non-menhir
    command remains, and its caller drops it only once empty. Total on arbitrary
    JSON (same contract as `_entry_has_menhir_hook`): malformed entries return
    (0, 0) untouched so a bad entry cannot abort an uninstall part-way through.
    """
    if not isinstance(entry, dict):
        return 0, 0
    hook_list = entry.get("hooks")
    if not isinstance(hook_list, list):
        return 0, 0
    kept = [
        hook
        for hook in hook_list
        if not (
            isinstance(hook, dict)
            and isinstance(hook.get("command"), str)
            and _HOOK_MARKER in hook["command"]
        )
    ]
    removed = len(hook_list) - len(kept)
    if removed:
        entry["hooks"] = kept
    return removed, len(kept)


# ---------------------------------------------------------------------------
# hook run
# ---------------------------------------------------------------------------

def _safe_exc_detail(exc: Exception) -> str:
    """Collapsed, redacted, truncated ``str(exc)`` for hook failure reporting; "" on any failure.

    Redact the full collapsed message before truncating: truncating first could cut a
    credential so the detector no longer recognises it. ``redact`` (unlike
    ``prepare_memory_text`` under policy ``refuse``) does not raise on a hit, but the
    whole body is still guarded so a scrub failure can never crash the hook -- the
    caller then falls back to the exception class name only.
    """
    try:
        from menhir.domain.secret_scrub import redact

        collapsed = " ".join(str(exc).split())
        if not collapsed:
            return ""
        redacted, _hits = redact(collapsed)
        return redacted[:240]
    except Exception:
        return ""


@hook_app.command()
def run(
    query: Annotated[str, typer.Option(help="Override recall query.")] = "",
    max_tokens: Annotated[
        int,
        typer.Option(help="Token budget for the whole injected block, context recall included."),
    ] = DEFAULT_HOOK_TOKEN_BUDGET,
    frequency: Annotated[int, typer.Option(help="Run every N turns (0 = every turn).")] = 5,
    event: Annotated[str, typer.Option(help="Hook event type: 'prompt' (UserPromptSubmit), 'stop' (Stop), 'postcompact', or 'capture' (record the user's prompt as evidence).")] = "prompt",
    workspace: Annotated[str, typer.Option(help="Explicit workspace key for scoped bootstrap recall.")] = "",
) -> None:
    """Execute memory recall or save checkpoint for Claude Code hook injection."""
    if event == "capture":
        # Records evidence only; it must print nothing, since UserPromptSubmit stdout is injected
        # into the user's prompt, so it bypasses the empty-response fallback below.
        from menhir.cli.turn_capture import run_capture

        run_capture(namespace=workspace or None)
        return

    try:
        if event == "stop":
            _run_stop_impl(frequency=frequency)
        elif event == "postcompact":
            _run_postcompact_impl(max_tokens=max_tokens, workspace=workspace or None)
        else:
            _run_prompt_impl(
                query=query,
                max_tokens=max_tokens,
                frequency=frequency,
                workspace=workspace or None,
            )
    except Exception as exc:
        # Never crash in hook mode -- let Claude Code proceed. But a failure must not be
        # indistinguishable from an empty graph (CF-40), so it is reported in the payload too.
        # The message is surfaced (collapsed, redacted, truncated by _safe_exc_detail) because
        # actionable hints live there (e.g. MENHIR_BACKEND_URL); on any scrub failure the
        # helper returns "" and only the class name is reported.
        detail = _safe_exc_detail(exc)
        reason = f"unexpected {type(exc).__name__}: {detail}" if detail else f"unexpected {type(exc).__name__}"
        print(f"menhir hook: {reason}, emitting empty response", file=sys.stderr)
        print(
            wrap_hook_response(
                degraded=reason,
                event=HOOK_EVENT_NAMES.get(event, "UserPromptSubmit"),
            ),
            flush=True,
        )


def _scrub_hook_lists(
    flagged: list[dict],
    todos: list[dict],
    temporal_memories: list[dict],
    max_tokens: int,
) -> tuple[list[dict], list[dict], list[dict], bool, HookListLayout]:
    """Redact credentials from the list inputs and lay them out once (#577).

    Fails closed: if the detector fails, no memory section is emitted and the log line
    carries no text. Returns (flagged, todos, temporal_memories, withheld, layout).
    """
    from menhir.domain.payload_scrub import PayloadScrubFailed, scrub_payload

    try:
        flagged, todos, temporal_memories = (
            scrub_payload(flagged),
            scrub_payload(todos),
            scrub_payload(temporal_memories),
        )
        withheld = False
    except PayloadScrubFailed:
        print("menhir hook: credential scan failed, memory sections withheld", file=sys.stderr)
        flagged, todos, temporal_memories, withheld = [], [], [], True
    return (
        flagged, todos, temporal_memories, withheld,
        compute_list_layout(flagged, todos, temporal_memories, max_tokens),
    )


def _scrub_hook_context(context_text: str | None, withheld: bool) -> tuple[str | None, bool]:
    """Redact the recalled context; returns (text, withheld) with the same fail-closed contract."""
    from menhir.domain.payload_scrub import PayloadScrubFailed, scrub_payload

    if withheld:
        return None, True
    try:
        return scrub_payload(context_text), False
    except PayloadScrubFailed:
        print("menhir hook: credential scan failed, memory sections withheld", file=sys.stderr)
        return None, True


def _render_hook_output(
    flagged: list[dict],
    todos: list[dict],
    temporal_memories: list[dict],
    layout: HookListLayout,
    context_text: str | None,
    withheld: bool,
    query: str | None,
    write_nudge: str | None,
    temporal_line: str | None,
    max_tokens: int,
) -> str:
    """Scrub the context, then render with the layout the recall was budgeted against."""
    context_text, now_withheld = _scrub_hook_context(context_text, withheld)
    if now_withheld and not withheld:
        # The context scan failed after the lists passed: every memory section is withheld.
        flagged, todos, temporal_memories = [], [], []
        layout = compute_list_layout(flagged, todos, temporal_memories, max_tokens)
    return format_hook_output(
        flagged, context_text, query, write_nudge, temporal_line,
        todos=todos, temporal_memories=temporal_memories, max_tokens=max_tokens, layout=layout,
    )


def _parse_stdin() -> tuple[str, str]:
    """Parse session_id and prompt from stdin JSON. Returns (session_id, prompt)."""
    session_id = "unknown"
    prompt = ""
    if not sys.stdin.isatty():
        try:
            hook_input = json.load(sys.stdin)
            session_id = hook_input.get("session_id", session_id)
            prompt = hook_input.get("prompt", "")
        except Exception as exc:
            print(f"menhir hook: stdin parse failed ({type(exc).__name__})", file=sys.stderr)
    return session_id, prompt


def client_namespace_pin(settings: MemorySettings) -> str:
    """This client's `MENHIR_CLIENT_NAMESPACES` pin, or "" when unpinned (#1187).

    Hooks have no MCP request session, so the pin is looked up by `MENHIR_CLIENT_NAME`, the name
    the stdio proxy sends. A pinned client's hooks read and capture only in the pinned namespace;
    `--workspace` still selects the bootstrap scope of the flagged pins."""
    from menhir.core.tenancy import pinned_namespace_for

    return pinned_namespace_for(settings.mcp_client_name, settings)


def _load_env() -> None:
    """Load the explicit, source checkout, or installed state dotenv for a hook."""
    from menhir.env_file import is_checkout, load_menhir_env

    # The client controls cwd. Only the Menhir source checkout supplies a local .env.
    source_dir = Path(__file__).resolve().parents[2]
    checkout = source_dir.parent
    load_menhir_env(
        local_dir=checkout if source_dir.name == "src" and is_checkout(checkout) else None,
        allow_relative_state=False,
        allow_relative_explicit=False,
    )


# ---------------------------------------------------------------------------
# UserPromptSubmit event (reading + write nudges)
# ---------------------------------------------------------------------------

def _fetch_hook_fast_path(
    svc: HookServices,
    *,
    workspace: str | None,
    pin: str | None,
    read_namespace: str | None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Fetch flagged memories, open TODOs, and temporal reminders via the shared hook adapter."""
    flagged = svc.graph_adapter.fetch_flagged_memories(
        limit=10, workspace=workspace, **({"namespace": pin} if pin else {})
    )
    todos: list[dict] = []
    try:
        todos = svc.graph_adapter.list_todos(status="open", limit=5, namespace=read_namespace)
    except Exception as exc:
        print(f"menhir hook: todo recall failed ({type(exc).__name__})", file=sys.stderr)
    from menhir.core.tenancy import read_only_for_scope

    # #941: a pinned client's tools refuse to change a shared default-silo todo, though its read
    # lists one. Mark those so the bootstrap does not present them as this agent's work. Keyed
    # on the pin, not the workspace: an unpinned agent's tools can still change them.
    todos = [
        {**todo, "shared_read_only": True} if read_only_for_scope(todo.get("namespace"), pin)
        else todo
        for todo in todos
    ]

    temporal_memories: list[dict] = []
    try:
        temporal_memories = svc.graph_adapter.list_temporal_in_window(
            window_days=30, namespace=read_namespace, limit=REMINDER_LIMIT
        )
    except Exception as exc:
        print(f"menhir hook: temporal recall failed ({type(exc).__name__})", file=sys.stderr)
    return flagged, todos, temporal_memories


def _close_hook_services(svc: HookServices) -> None:
    close = getattr(svc, "close", None)
    if callable(close):
        close()


def _run_prompt_impl(
    *, query: str, max_tokens: int, frequency: int, workspace: str | None = None
) -> None:
    session_id, stdin_prompt = _parse_stdin()
    prompt = query or stdin_prompt

    # Detect write signals BEFORE frequency gate (always check for corrections)
    signals = detect_write_signals(prompt)
    write_nudge = format_write_nudge(signals) if signals else None

    # Load env + settings once — needed for both temporal tracking and hook services
    _load_env()
    from menhir.config import MemorySettings
    settings = MemorySettings.from_env()
    pin = client_namespace_pin(settings)
    read_namespace = pin or workspace

    # Gate check first so we know whether to compute temporal_line
    recall_gated = frequency > 0 and not should_run_this_turn(session_id, frequency)

    # Always touch session for tracking; only build temporal_line on recall turns
    temporal_line: str | None = None
    try:
        from menhir.infrastructure.telemetry.store import telemetry_store
        client_id = settings.mcp_client_id
        if not client_id and settings.api_key:
            import hashlib
            client_id = hashlib.sha256(settings.api_key.encode()).hexdigest()[:16]
        client_name = settings.mcp_client_name or settings.mcp_client_user_id
        last_accessed = telemetry_store.get_session_last_accessed(session_id)
        telemetry_store.touch_session(session_id, client_id, client_name)
        if client_id:
            telemetry_store.touch_client(client_id, client_name)
        if not recall_gated:
            temporal_line = format_temporal_line(last_accessed)
    except Exception as exc:
        print(f"menhir hook: temporal telemetry failed ({type(exc).__name__})", file=sys.stderr)

    if recall_gated:
        print(wrap_hook_response(write_nudge, event="Stop"), flush=True)
        return

    from menhir.cli.bootstrap import build_hook_services
    svc = build_hook_services(settings)
    try:
        flagged, todos, temporal_memories = _fetch_hook_fast_path(
            svc, workspace=workspace, pin=pin, read_namespace=read_namespace
        )

        flagged, todos, temporal_memories, withheld, layout = _scrub_hook_lists(
            flagged, todos, temporal_memories, max_tokens
        )

        # Full path: context recall (if prompt is long enough and services available)
        context_text: str | None = None
        effective_query = prompt.strip() if len(prompt.strip()) >= MIN_PROMPT_LEN else None
        if effective_query and svc.context_builder is not None:
            try:
                from menhir.domain.recall import QueryPreset
                from menhir.infrastructure.openai_rate_limit import await_with_backoff_aware_timeout

                result = asyncio.run(
                    await_with_backoff_aware_timeout(
                        svc.context_builder.build_context(
                            effective_query,
                            # The Context allowance left after the list sections, so what comes
                            # back already fits and is never cut mid-memory by the formatter.
                            max_tokens=hook_context_max_tokens(
                                flagged, todos, temporal_memories, max_tokens, layout=layout
                            ),
                            preset=QueryPreset.KNOWLEDGE,
                            namespace=read_namespace,
                            exclude_todo_uuids=rendered_todo_uuids(
                                flagged, todos, temporal_memories, max_tokens, layout=layout
                            ),
                        ),
                        timeout_s=CONTEXT_TIMEOUT_S,
                        max_extension=0.0,  # latency budget: a throttled recall is skipped, not awaited
                    )
                )
                context_text = result.context
            except TimeoutError:
                print(
                    f"menhir hook: context recall timed out after {CONTEXT_TIMEOUT_S}s, using flagged only",
                    file=sys.stderr,
                )
            except Exception as exc:
                print(
                    f"menhir hook: context recall failed ({type(exc).__name__}), using flagged only",
                    file=sys.stderr,
                )
    finally:
        _close_hook_services(svc)

    output = _render_hook_output(
        flagged=flagged,
        todos=todos,
        temporal_memories=temporal_memories,
        layout=layout,
        context_text=context_text,
        withheld=withheld,
        query=effective_query,
        write_nudge=write_nudge,
        temporal_line=temporal_line,
        max_tokens=max_tokens,
    )
    print(wrap_hook_response(output or None, event="UserPromptSubmit"), flush=True)


# ---------------------------------------------------------------------------
# PostCompact event (forced recall into fresh context — no frequency gate)
# ---------------------------------------------------------------------------

def _run_postcompact_impl(*, max_tokens: int, workspace: str | None = None) -> None:
    """Post-compaction recall, delivered on SessionStart.

    Registered on SessionStart rather than PostCompact: the harness has no context channel on
    the compaction event, but SessionStart fires immediately afterwards with source="compact".
    SessionStart also fires on startup/resume/clear, so the source is checked to keep the
    behaviour exactly what it was -- recall after compaction only.
    """
    session_id = "unknown"
    compact_summary = ""
    source = "compact"
    if not sys.stdin.isatty():
        try:
            hook_input = json.load(sys.stdin)
            session_id = hook_input.get("session_id", session_id)
            compact_summary = hook_input.get("compact_summary", "")
            source = str(hook_input.get("source") or "compact")
        except Exception as exc:
            print(f"menhir hook: stdin parse failed ({type(exc).__name__})", file=sys.stderr)

    if source != "compact":
        print(wrap_hook_response(event="SessionStart"), flush=True)
        return

    _load_env()

    from menhir.cli.bootstrap import build_hook_services
    from menhir.config import MemorySettings

    settings = MemorySettings.from_env()
    pin = client_namespace_pin(settings)
    read_namespace = pin or workspace
    svc = build_hook_services(settings)

    # Use the compact summary as query — it's the most targeted signal available
    effective_query = compact_summary.strip() if len(compact_summary.strip()) >= MIN_PROMPT_LEN else "recent session context and active work"

    # Temporal tracking — touch session so elapsed time resets at compaction boundary
    temporal_line: str | None = None
    try:
        from menhir.infrastructure.telemetry.store import telemetry_store
        last_accessed = telemetry_store.get_session_last_accessed(session_id)
        telemetry_store.touch_session(session_id, None, None)
        temporal_line = format_temporal_line(last_accessed)
    except Exception as exc:
        print(f"menhir hook: temporal telemetry failed ({type(exc).__name__})", file=sys.stderr)

    try:
        flagged, todos, temporal_memories = _fetch_hook_fast_path(
            svc, workspace=workspace, pin=pin, read_namespace=read_namespace
        )

        flagged, todos, temporal_memories, withheld, layout = _scrub_hook_lists(
            flagged, todos, temporal_memories, max_tokens
        )

        # Context recall — always, no frequency gate
        context_text: str | None = None
        if svc.context_builder is not None:
            try:
                from menhir.domain.recall import QueryPreset
                from menhir.infrastructure.openai_rate_limit import await_with_backoff_aware_timeout

                result = asyncio.run(
                    await_with_backoff_aware_timeout(
                        svc.context_builder.build_context(
                            effective_query,
                            # The Context allowance left after the list sections, so what comes
                            # back already fits and is never cut mid-memory by the formatter.
                            max_tokens=hook_context_max_tokens(
                                flagged, todos, temporal_memories, max_tokens, layout=layout
                            ),
                            preset=QueryPreset.KNOWLEDGE,
                            namespace=read_namespace,
                            exclude_todo_uuids=rendered_todo_uuids(
                                flagged, todos, temporal_memories, max_tokens, layout=layout
                            ),
                        ),
                        timeout_s=CONTEXT_TIMEOUT_S,
                        max_extension=0.0,  # latency budget: a throttled recall is skipped, not awaited
                    )
                )
                context_text = result.context
            except TimeoutError:
                print(
                    f"menhir hook: postcompact recall timed out after {CONTEXT_TIMEOUT_S}s, using flagged only",
                    file=sys.stderr,
                )
            except Exception as exc:
                print(
                    f"menhir hook: postcompact recall failed ({type(exc).__name__})",
                    file=sys.stderr,
                )
    finally:
        _close_hook_services(svc)

    output = _render_hook_output(
        flagged=flagged,
        todos=todos,
        temporal_memories=temporal_memories,
        layout=layout,
        context_text=context_text,
        withheld=withheld,
        query=effective_query,
        write_nudge=None,
        temporal_line=temporal_line,
        max_tokens=max_tokens,
    )
    print(wrap_hook_response(output or None, event="SessionStart"), flush=True)


# ---------------------------------------------------------------------------
# Stop event (memory save checkpoint)
# ---------------------------------------------------------------------------

def _run_stop_impl(*, frequency: int) -> None:
    session_id, _ = _parse_stdin()

    # Use a separate counter namespace so stop doesn't interfere with prompt
    counter_key = f"{session_id}__stop"
    if frequency > 0 and not should_run_this_turn(counter_key, frequency):
        print(wrap_hook_response(event="Stop"), flush=True)
        return

    checkpoint = format_save_checkpoint()
    print(wrap_hook_response(checkpoint, event="Stop"), flush=True)


# ---------------------------------------------------------------------------
# hook install
# ---------------------------------------------------------------------------

@hook_app.command()
def install(
    location: Annotated[
        str,
        typer.Option(help="Install location: 'user' (~/.claude/) or 'project' (.claude/).")
    ] = "",
    frequency: Annotated[int, typer.Option(help="Recall every N turns.")] = 10,
    save_frequency: Annotated[int, typer.Option(help="Save checkpoint every N turns.")] = 10,
    workspace: Annotated[
        str,
        typer.Option(help="Required explicit workspace key for project hooks; user hooks remain general-only."),
    ] = "",
    capture_turns: Annotated[
        bool | None,
        typer.Option(
            "--capture-turns/--no-capture-turns",
            help="Also record what you type (prompts that pass a keyword filter) as user statements, so counts and current values work. Omitted: keep the current choice.",
        ),
    ] = None,
) -> None:
    """Write menhir hook config to Claude Code settings."""
    if not location:
        location = typer.prompt(
            "Install to [user] ~/.claude/ (all projects) or [project] .claude/ (this project)?",
            default="user",
        )

    try:
        settings_path, commands = install_hooks(
            location=location,
            frequency=frequency,
            save_frequency=save_frequency,
            workspace=workspace,
            capture_turns=capture_turns,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc

    typer.echo(f"Installed menhir hooks to {settings_path}")
    typer.echo(f"  Recall:      {commands['recall']}")
    typer.echo(f"  Save check:  {commands['save']}")
    typer.echo(f"  SessionStart (post-compaction): {commands['postcompact']}")
    if "capture" in commands:
        typer.echo(f"  Turn capture: {commands['capture']}")


# ---------------------------------------------------------------------------
# hook uninstall
# ---------------------------------------------------------------------------

@hook_app.command()
def uninstall(
    location: Annotated[
        str,
        typer.Option(help="Uninstall location: 'user' or 'project'.")
    ] = "",
) -> None:
    """Remove menhir hook config from Claude Code settings."""
    if not location:
        location = typer.prompt(
            "Uninstall from [user] ~/.claude/ or [project] .claude/?",
            default="user",
        )

    location = location.strip().lower()
    if location not in ("user", "project"):
        typer.echo(f"Invalid location: {location!r}. Use 'user' or 'project'.", err=True)
        raise typer.Exit(1)

    settings_path = _resolve_settings_path(location)

    if not settings_path.exists():
        typer.echo(f"No settings file found at {settings_path}")
        raise typer.Exit(0)

    try:
        existing = json.loads(settings_path.read_text())
    except Exception:
        typer.echo(f"Could not parse {settings_path}", err=True)
        raise typer.Exit(1)

    hooks = existing.get("hooks", {})
    removed = 0
    kept_third_party = 0

    # Remove from all event types that might contain menhir entries
    if not isinstance(hooks, dict):
        hooks = {}
    # PostCompact stays in this sweep: installs predating the SessionStart move left an
    # entry there, and an uninstall that skips it would strand a hook that still runs.
    for event_key in ("UserPromptSubmit", "Stop", "SessionStart", "PostCompact"):
        event_hooks: list = hooks.get(event_key, [])
        if not isinstance(event_hooks, list):
            continue
        surviving: list = []
        for entry in event_hooks:
            entry_removed, entry_kept = _strip_menhir_hook_commands(entry)
            removed += entry_removed
            # Only commands preserved OUT of a menhir entry count as co-registered;
            # entries that never held a menhir command were never at risk (#113 P3).
            if entry_removed:
                kept_third_party += entry_kept
            # Drop the entry only when menhir commands were removed and nothing
            # else remains. Entries that never held a menhir command (including
            # malformed ones) pass through untouched.
            if entry_kept or not entry_removed:
                surviving.append(entry)
        event_hooks[:] = surviving
        if not event_hooks:
            hooks.pop(event_key, None)

    if removed == 0:
        typer.echo("No menhir hooks found to remove.")
        raise typer.Exit(0)

    if not hooks:
        existing.pop("hooks", None)

    settings_path.write_text(json.dumps(existing, indent=2) + "\n")
    typer.echo(f"Removed {removed} menhir hook(s) from {settings_path}")
    if kept_third_party:
        typer.echo(f"Kept {kept_third_party} third-party hook(s) co-registered in menhir entries")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _upsert_hook_entry(hooks: dict, event_key: str, entry: dict) -> None:
    """Insert or refresh the menhir hook entry in the given event key."""
    event_hooks: list = hooks.setdefault(event_key, [])
    if not isinstance(event_hooks, list):
        raise ValueError(f"Expected hooks.{event_key} to be a JSON array")
    new_commands = entry.get("hooks")
    for i, existing_entry in enumerate(event_hooks):
        if not isinstance(existing_entry, dict):
            continue
        if not _entry_has_menhir_hook(existing_entry):
            continue
        if not isinstance(new_commands, list):
            # Malformed installer input: fall back to the old whole-entry replace.
            event_hooks[i] = entry
            return
        # Same granularity rule as uninstall (#113): a reinstall refreshes only
        # menhir's commands; third-party commands co-registered in the same entry
        # survive it.
        _strip_menhir_hook_commands(existing_entry)
        refreshed = existing_entry.get("hooks")
        if not isinstance(refreshed, list):
            refreshed = []
            existing_entry["hooks"] = refreshed
        refreshed.extend(new_commands)
        return
    event_hooks.append(entry)


def install_hooks(
    *,
    location: str,
    frequency: int = 10,
    save_frequency: int = 10,
    workspace: str = "",
    project_dir: Path | None = None,
    capture_turns: bool | None = None,
) -> tuple[Path, dict[str, str]]:
    """Install the package-native recall hooks (and, with capture_turns, the turn-capture hook) and preserve unrelated client config.

    ``capture_turns=None`` keeps the capture hook if it is already installed, so a plain reinstall
    does not switch it off."""
    from menhir.domain.bootstrap_scope import normalize_workspace_key

    location = location.strip().lower()
    if location not in ("user", "project"):
        raise ValueError(f"Invalid location: {location!r}. Use 'user' or 'project'.")
    if location == "project" and not workspace:
        raise ValueError("Project hook installation requires --workspace.")
    if location == "user" and workspace:
        raise ValueError("User hooks are general-only; omit --workspace.")

    workspace = normalize_workspace_key(workspace) if workspace else ""
    if location == "project" and not workspace:
        raise ValueError("Project hook installation requires a non-empty --workspace.")

    if project_dir is None:
        settings_path = _resolve_settings_path(location)
    else:
        settings_path = _resolve_settings_path(location, project_dir)

    python_exe = sys.executable
    venv_python = (
        Path(sys.prefix)
        / ("Scripts" if sys.platform == "win32" else "bin")
        / Path(sys.executable).name
    )
    if venv_python.exists():
        python_exe = str(venv_python)

    recall_args = [python_exe, "-m", "menhir.cli", "hook", "run", "--frequency", str(frequency)]
    if workspace:
        recall_args.extend(("--workspace", workspace))
    postcompact_args = [python_exe, "-m", "menhir.cli", "hook", "run", "--event", "postcompact"]
    if workspace:
        postcompact_args.extend(("--workspace", workspace))
    commands = {
        "recall": _format_hook_command(recall_args),
        "save": _format_hook_command(
            [python_exe, "-m", "menhir.cli", "hook", "run", "--event", "stop", "--frequency", str(save_frequency)]
        ),
        "postcompact": _format_hook_command(postcompact_args),
    }

    existing: dict = {}
    if settings_path.exists():
        try:
            existing = json.loads(settings_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Could not parse {settings_path}: {exc}") from exc
        if not isinstance(existing, dict):
            raise ValueError(f"Expected a JSON object in {settings_path}")

    hooks = existing.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"Expected 'hooks' to be a JSON object in {settings_path}")

    if capture_turns is None:
        capture_turns = _capture_installed(hooks)
    if capture_turns:
        # Same --workspace as recall, so captured statements land where recall reads.
        capture_args = [python_exe, "-m", "menhir.cli", "hook", "run", "--event", "capture"]
        if workspace:
            capture_args.extend(("--workspace", workspace))
        commands["capture"] = _format_hook_command(capture_args)

    prompt_hooks = [{"type": "command", "command": commands["recall"]}]
    if capture_turns:
        prompt_hooks.append({"type": "command", "command": commands["capture"]})
    _upsert_hook_entry(hooks, "UserPromptSubmit", {"hooks": prompt_hooks})
    _upsert_hook_entry(
        hooks,
        "Stop",
        {"hooks": [{"type": "command", "command": commands["save"]}]},
    )
    _upsert_hook_entry(
        hooks,
        "SessionStart",
        {"hooks": [{"type": "command", "command": commands["postcompact"]}]},
    )
    _remove_managed_hook_entries(hooks, "PostCompact")

    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    return settings_path, commands


def _capture_installed(hooks: dict) -> bool:
    """True when a Menhir turn-capture command is registered on UserPromptSubmit."""
    entries = hooks.get("UserPromptSubmit")
    for entry in entries if isinstance(entries, list) else ():
        inner = entry.get("hooks") if isinstance(entry, dict) else None
        for hook in inner if isinstance(inner, list) else ():
            command = hook.get("command") if isinstance(hook, dict) else None
            if isinstance(command, str) and "menhir.cli" in command and "--event capture" in command:
                return True
    return False


def installed_capture_state(location: str, project_dir: Path | None = None) -> bool | None:
    """Whether the Menhir hooks at *location* include capture; None when no Menhir hook is there
    (first install) or the settings cannot be read."""
    path = _resolve_settings_path(location.strip().lower(), project_dir)
    try:
        hooks = json.loads(path.read_text(encoding="utf-8")).get("hooks")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(hooks, dict) or "menhir.cli" not in json.dumps(hooks):
        return None
    return _capture_installed(hooks)


def _remove_managed_hook_entries(hooks: dict, event: str) -> None:
    """Drop Menhir-owned hook commands for *event*, and the event itself once empty.

    Needed when a registration moves: without it the old PostCompact entry survives every
    reinstall, and an installer that only ever adds leaves the dead one running forever.
    Third-party commands co-registered in a menhir entry survive the move.
    """
    entries = hooks.get(event)
    if not isinstance(entries, list):
        return
    remaining: list = []
    for entry in entries:
        removed, kept = _strip_menhir_hook_commands(entry)
        if kept or not removed:
            remaining.append(entry)
    if remaining:
        hooks[event] = remaining
    else:
        hooks.pop(event, None)


def _format_hook_command(args: list[str]) -> str:
    if sys.platform == "win32":
        return subprocess.list2cmdline(args)
    return shlex.join(args)


def _resolve_settings_path(location: str, project_dir: Path | None = None) -> Path:
    if location == "user":
        return Path.home() / ".claude" / "settings.json"
    return (project_dir or Path.cwd()) / ".claude" / "settings.local.json"
