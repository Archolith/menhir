"""Unit tests for menhir hook CLI: output formatting, turn counter,
pattern detection, stop checkpoint, install/uninstall."""

from __future__ import annotations

import io
import json
import shlex
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from menhir.cli.output import (
    detect_write_signals,
    format_hook_output,
    format_save_checkpoint,
    format_write_nudge,
    should_run_this_turn,
    wrap_hook_response,
)


# ---------------------------------------------------------------------------
# wrap_hook_response
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_wrap_hook_response_empty() -> None:
    result = json.loads(wrap_hook_response())
    assert result == {"continue": True}


@pytest.mark.unit
def test_wrap_hook_response_with_context() -> None:
    result = json.loads(wrap_hook_response("hello"))
    assert result == {
        "continue": True,
        "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "hello"},
    }


def test_wrap_hook_response_nests_context_under_the_event_name() -> None:
    """Top-level additionalContext is accepted by the harness and silently ignored; only the
    nested form is read. Menhir emitted the top-level form until 2026-09-15 and delivered
    nothing at all."""
    for event in ("UserPromptSubmit", "Stop", "SessionStart"):
        payload = json.loads(wrap_hook_response("x", event=event))
        assert "additionalContext" not in payload
        assert payload["hookSpecificOutput"] == {
            "hookEventName": event,
            "additionalContext": "x",
        }


@pytest.mark.unit
def test_wrap_hook_response_none_context_omits_key() -> None:
    result = json.loads(wrap_hook_response(None))
    assert "additionalContext" not in result
    assert "hookSpecificOutput" not in result


# ---------------------------------------------------------------------------
# format_hook_output
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_format_hook_output_empty() -> None:
    assert format_hook_output([], None, None) == ""


@pytest.mark.unit
def test_format_hook_output_flagged_only() -> None:
    flagged = [
        {"name": "git", "content": "Always use conventional commits"},
        {"name": "testing", "content": "Run tests before committing"},
    ]
    output = format_hook_output(flagged, None, None)
    assert "## Recalled Memories" in output
    assert "### Pinned (2)" in output
    assert "- git: Always use conventional commits" in output
    assert "- testing: Run tests before committing" in output


@pytest.mark.unit
def test_format_hook_output_skips_episodic() -> None:
    flagged = [
        {"name": "fact", "content": "Keep this", "type": "SEMANTIC"},
        {"name": "ephemeral", "content": "Skip this", "type": "EPISODIC"},
    ]
    output = format_hook_output(flagged, None, None)
    assert "Keep this" in output
    assert "Skip this" not in output


@pytest.mark.unit
def test_format_hook_output_skips_session_scope() -> None:
    flagged = [
        {"name": "fact", "content": "Keep this"},
        {"name": "session", "content": "Skip this", "scope": "SESSION"},
    ]
    output = format_hook_output(flagged, None, None)
    assert "Keep this" in output
    assert "Skip this" not in output


@pytest.mark.unit
def test_format_hook_output_truncates_long_content() -> None:
    flagged = [{"name": "verbose", "content": "x" * 200}]
    output = format_hook_output(flagged, None, None)
    assert "x" * 120 + "..." in output
    assert "x" * 121 not in output


@pytest.mark.unit
def test_format_hook_output_context_section() -> None:
    context = "- [0.82] cth.mcp.memory: Graph-based memory system"
    output = format_hook_output([], context, "memory system")
    assert '### Context (query="memory system")' in output
    assert "Graph-based memory system" in output


@pytest.mark.unit
def test_format_hook_output_both_sections() -> None:
    flagged = [{"name": "rule", "content": "Important rule"}]
    context = "- [0.9] Some context"
    output = format_hook_output(flagged, context, "query")
    assert "### Pinned (1)" in output
    assert '### Context (query="query")' in output


@pytest.mark.unit
def test_format_hook_output_empty_content_skipped() -> None:
    flagged = [{"name": "empty", "content": ""}]
    output = format_hook_output(flagged, None, None)
    assert output == ""


@pytest.mark.unit
def test_format_hook_output_summary_fallback() -> None:
    flagged = [{"name": "note", "summary": "From summary field"}]
    output = format_hook_output(flagged, None, None)
    assert "From summary field" in output


@pytest.mark.unit
def test_format_hook_output_with_write_nudge() -> None:
    flagged = [{"name": "rule", "content": "Some rule"}]
    nudge = "## Memory Write Reminder\n- Store this feedback."
    output = format_hook_output(flagged, None, None, write_nudge=nudge)
    assert "### Pinned (1)" in output
    assert "Memory Write Reminder" in output
    assert "Store this feedback" in output


@pytest.mark.unit
def test_format_hook_output_write_nudge_only() -> None:
    nudge = "## Memory Write Reminder\n- Store this."
    output = format_hook_output([], None, None, write_nudge=nudge)
    assert "## Recalled Memories" in output
    assert "Memory Write Reminder" in output


# ---------------------------------------------------------------------------
# detect_write_signals
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_detect_write_signals_correction() -> None:
    assert "correction" in detect_write_signals("don't use that approach")
    assert "correction" in detect_write_signals("stop doing that")
    assert "correction" in detect_write_signals("no, not like that")
    assert "correction" in detect_write_signals("that's not right")
    assert "correction" in detect_write_signals("you shouldn't mock the database")


@pytest.mark.unit
def test_detect_write_signals_confirmation() -> None:
    assert "confirmation" in detect_write_signals("perfect, that's exactly what I wanted")
    assert "confirmation" in detect_write_signals("keep doing it that way")
    assert "confirmation" in detect_write_signals("good call on the bundled PR")
    assert "confirmation" in detect_write_signals("that's correct")


@pytest.mark.unit
def test_detect_write_signals_explicit() -> None:
    assert "explicit" in detect_write_signals("remember that we use pytest")
    assert "explicit" in detect_write_signals("note that the API changed")
    assert "explicit" in detect_write_signals("important: always run lint first")
    assert "explicit" in detect_write_signals("from now on use snake_case")


@pytest.mark.unit
def test_detect_write_signals_decision() -> None:
    assert "decision" in detect_write_signals("let's go with the Typer approach")
    assert "decision" in detect_write_signals("we decided to use Neo4j")
    assert "decision" in detect_write_signals("the plan is to ship by Friday")
    assert "decision" in detect_write_signals("we're going with option B")


@pytest.mark.unit
def test_detect_write_signals_multiple() -> None:
    signals = detect_write_signals("don't do that, remember to always use fixtures")
    assert "correction" in signals
    assert "explicit" in signals


@pytest.mark.unit
def test_detect_write_signals_empty() -> None:
    assert detect_write_signals("") == []
    assert detect_write_signals("hi") == []
    assert detect_write_signals("fix the bug in main.py") == []


@pytest.mark.unit
def test_detect_write_signals_case_insensitive() -> None:
    assert "correction" in detect_write_signals("DON'T do that")
    assert "explicit" in detect_write_signals("REMEMBER that we use pytest")


# ---------------------------------------------------------------------------
# format_write_nudge
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_format_write_nudge_correction() -> None:
    nudge = format_write_nudge(["correction"])
    assert "Memory Write Reminder" in nudge
    assert "corrected your approach" in nudge
    assert "mcp__memory__add_memory" in nudge


@pytest.mark.unit
def test_format_write_nudge_multiple() -> None:
    nudge = format_write_nudge(["correction", "explicit"])
    assert nudge.count("- ") == 2


@pytest.mark.unit
def test_format_write_nudge_empty() -> None:
    assert format_write_nudge([]) == ""


# ---------------------------------------------------------------------------
# format_save_checkpoint (Stop hook)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_format_save_checkpoint_content() -> None:
    checkpoint = format_save_checkpoint()
    assert "Memory Checkpoint" in checkpoint
    assert "Corrections/feedback" in checkpoint
    assert "Decisions made" in checkpoint
    assert "mcp__memory__add_memory" in checkpoint


# ---------------------------------------------------------------------------
# should_run_this_turn (turn counter)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_turn_counter_first_turn_always_runs(tmp_path: Path) -> None:
    counter = tmp_path / "counter.json"
    assert should_run_this_turn("sess1", 5, counter) is True


@pytest.mark.unit
def test_turn_counter_frequency_gate(tmp_path: Path) -> None:
    counter = tmp_path / "counter.json"
    results = []
    for _ in range(10):
        results.append(should_run_this_turn("sess1", 3, counter))
    # Should run on turns 0, 3, 6, 9
    assert results == [True, False, False, True, False, False, True, False, False, True]


@pytest.mark.unit
def test_turn_counter_independent_sessions(tmp_path: Path) -> None:
    counter = tmp_path / "counter.json"
    assert should_run_this_turn("sess_a", 5, counter) is True
    assert should_run_this_turn("sess_b", 5, counter) is True
    assert should_run_this_turn("sess_a", 5, counter) is False
    assert should_run_this_turn("sess_b", 5, counter) is False


@pytest.mark.unit
def test_turn_counter_frequency_zero_always_runs(tmp_path: Path) -> None:
    counter = tmp_path / "counter.json"
    for _ in range(5):
        assert should_run_this_turn("sess1", 0, counter) is True


@pytest.mark.unit
def test_turn_counter_prunes_stale_sessions(tmp_path: Path) -> None:
    counter = tmp_path / "counter.json"
    stale_data = {
        "stale_session": {"count": 50, "ts": time.time() - 100_000},
        "fresh_session": {"count": 3, "ts": time.time()},
    }
    counter.write_text(json.dumps(stale_data))
    should_run_this_turn("new_session", 5, counter)
    data = json.loads(counter.read_text())
    assert "stale_session" not in data
    assert "fresh_session" in data
    assert "new_session" in data


@pytest.mark.unit
def test_turn_counter_handles_corrupted_file(tmp_path: Path) -> None:
    """CF-44, DELIBERATE BEHAVIOUR CHANGE: a corrupt counter now SKIPS the turn.

    This assertion used to be `is True`, and it was pinning the defect. An unreadable file reset
    the counter to `{}`, which gives count 0, and the gate is `count % frequency == 0` -- so
    `0 % 5 == 0` fired recall on EVERY turn instead of every fifth. The gate degraded in the
    expensive direction, which is exactly what the finding is about.
    """
    counter = tmp_path / "counter.json"
    counter.write_text("not valid json!!!")
    assert should_run_this_turn("sess1", 5, counter) is False


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [
        '{"old": {"count": 3, "ts": 1787765966.9}}}',  # a longer write's tail after a shorter one
        "",
        "[1, 2]",
    ],
)
def test_turn_counter_recovers_after_damage(tmp_path: Path, content: str) -> None:
    """One damaged file must not turn recall off for good."""
    counter = tmp_path / "counter.json"
    counter.write_text(content)
    runs = [should_run_this_turn("sess1", 5, counter) for _ in range(11)]
    assert [turn for turn, ran in enumerate(runs) if ran] == [5, 10]


@pytest.mark.unit
def test_turn_counter_survives_sessions_writing_at_once(tmp_path: Path) -> None:
    counter = tmp_path / "counter.json"
    sessions = ["a" * 36, "b" * 60, "c" * 12, "d" * 48]
    barrier = threading.Barrier(len(sessions))

    def take_turns(session: str) -> None:
        for _ in range(25):
            barrier.wait()
            should_run_this_turn(session, 5, counter)

    with ThreadPoolExecutor(len(sessions)) as pool:
        list(pool.map(take_turns, sessions))

    assert set(json.loads(counter.read_text())) <= set(sessions)
    assert [p.name for p in tmp_path.iterdir()] == ["counter.json"]


@pytest.mark.unit
def test_turn_counter_keeps_the_old_file_when_a_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter = tmp_path / "counter.json"
    should_run_this_turn("sess1", 5, counter)
    before = counter.read_text()

    def refuse(*_args: object) -> None:
        raise PermissionError("in use")

    monkeypatch.setattr("os.replace", refuse)
    assert should_run_this_turn("sess1", 5, counter) is False
    assert counter.read_text() == before


@pytest.mark.unit
def test_turn_counter_creates_parent_dirs(tmp_path: Path) -> None:
    counter = tmp_path / "nested" / "dir" / "counter.json"
    assert should_run_this_turn("sess1", 5, counter) is True
    assert counter.exists()


@pytest.mark.unit
def test_turn_counter_stop_namespace_independent(tmp_path: Path) -> None:
    """Stop counter (session__stop) doesn't interfere with prompt counter."""
    counter = tmp_path / "counter.json"
    # Prompt counter: turn 0 → runs
    assert should_run_this_turn("sess1", 5, counter) is True
    # Stop counter: turn 0 → also runs (different key)
    assert should_run_this_turn("sess1__stop", 5, counter) is True
    # Prompt counter: turn 1 → gated
    assert should_run_this_turn("sess1", 5, counter) is False
    # Stop counter: turn 1 → also gated
    assert should_run_this_turn("sess1__stop", 5, counter) is False


# ---------------------------------------------------------------------------
# _parse_stdin
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_parse_stdin_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.cli.hook import _parse_stdin

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    assert _parse_stdin() == ("unknown", "")


@pytest.mark.unit
def test_parse_stdin_valid_json(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    from menhir.cli.hook import _parse_stdin

    mock_stdin = io.StringIO(json.dumps({"session_id": "sess-123", "prompt": "hello"}))
    monkeypatch.setattr("sys.stdin", mock_stdin)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    assert _parse_stdin() == ("sess-123", "hello")


@pytest.mark.unit
def test_parse_stdin_partial_json(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    from menhir.cli.hook import _parse_stdin

    mock_stdin = io.StringIO(json.dumps({"session_id": "sess-123"}))
    monkeypatch.setattr("sys.stdin", mock_stdin)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert _parse_stdin() == ("sess-123", "")

    mock_stdin = io.StringIO(json.dumps({"prompt": "recalled"}))
    monkeypatch.setattr("sys.stdin", mock_stdin)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert _parse_stdin() == ("unknown", "recalled")


@pytest.mark.unit
def test_parse_stdin_invalid_json(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    from menhir.cli.hook import _parse_stdin

    mock_stdin = io.StringIO("not valid json")
    monkeypatch.setattr("sys.stdin", mock_stdin)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    assert _parse_stdin() == ("unknown", "")


@pytest.mark.unit
def test_parse_stdin_empty_json(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    from menhir.cli.hook import _parse_stdin

    mock_stdin = io.StringIO("{}")
    monkeypatch.setattr("sys.stdin", mock_stdin)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    assert _parse_stdin() == ("unknown", "")


# ---------------------------------------------------------------------------
# hook install / uninstall config merging
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_install_creates_both_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.cli import hook as hook_module

    settings_file = tmp_path / "settings.local.json"
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    from typer.testing import CliRunner
    from menhir.cli.hook import hook_app

    runner = CliRunner()
    result = runner.invoke(hook_app, ["install", "--location", "user", "--frequency", "3", "--save-frequency", "7"])
    assert result.exit_code == 0

    config = json.loads(settings_file.read_text())

    # UserPromptSubmit hook
    prompt_hooks = config["hooks"]["UserPromptSubmit"]
    assert len(prompt_hooks) == 1
    assert "menhir.cli" in prompt_hooks[0]["hooks"][0]["command"]
    assert "--frequency 3" in prompt_hooks[0]["hooks"][0]["command"]

    # Stop hook
    stop_hooks = config["hooks"]["Stop"]
    assert len(stop_hooks) == 1
    assert "--event stop" in stop_hooks[0]["hooks"][0]["command"]
    assert "--frequency 7" in stop_hooks[0]["hooks"][0]["command"]


@pytest.mark.unit
def test_project_install_persists_explicit_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.cli import hook as hook_module
    from menhir.cli.hook import hook_app
    from typer.testing import CliRunner

    settings_file = tmp_path / "settings.local.json"
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    result = CliRunner().invoke(
        hook_app,
        ["install", "--location", "project", "--workspace", " Project Alpha "],
    )

    assert result.exit_code == 0
    config = json.loads(settings_file.read_text())
    prompt_command = config["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    compact_command = next(
        hook["command"]
        for entry in config["hooks"]["SessionStart"]
        for hook in entry["hooks"]
        if "--event postcompact" in hook["command"]
    )
    assert "PostCompact" not in config["hooks"]
    assert shlex.split(prompt_command)[-2:] == ["--workspace", "project alpha"]
    assert shlex.split(compact_command)[-2:] == ["--workspace", "project alpha"]


@pytest.mark.unit
def test_project_install_requires_explicit_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.cli import hook as hook_module
    from menhir.cli.hook import hook_app
    from typer.testing import CliRunner

    settings_file = tmp_path / "settings.local.json"
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    result = CliRunner().invoke(hook_app, ["install", "--location", "project"])

    assert result.exit_code == 1
    assert "requires --workspace" in result.output

    blank = CliRunner().invoke(
        hook_app, ["install", "--location", "project", "--workspace", "   "]
    )
    assert blank.exit_code == 1
    assert "non-empty --workspace" in blank.output


@pytest.mark.unit
def test_install_replaces_existing_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.cli import hook as hook_module

    settings_file = tmp_path / "settings.local.json"
    existing = {
        "hooks": {
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {"type": "command", "command": "python -m menhir.cli hook run --frequency 5"}
                    ]
                }
            ],
            "Stop": [
                {
                    "hooks": [
                        {"type": "command", "command": "python -m menhir.cli hook run --event stop --frequency 5"}
                    ]
                }
            ],
        }
    }
    settings_file.write_text(json.dumps(existing))
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    from typer.testing import CliRunner
    from menhir.cli.hook import hook_app

    runner = CliRunner()
    result = runner.invoke(hook_app, ["install", "--location", "user", "--frequency", "10"])
    assert result.exit_code == 0

    config = json.loads(settings_file.read_text())
    assert len(config["hooks"]["UserPromptSubmit"]) == 1
    assert "--frequency 10" in config["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert len(config["hooks"]["Stop"]) == 1


@pytest.mark.unit
def test_install_preserves_other_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.cli import hook as hook_module

    settings_file = tmp_path / "settings.local.json"
    existing = {
        "hooks": {
            "UserPromptSubmit": [
                {"hooks": [{"type": "command", "command": "some-other-hook"}]}
            ]
        }
    }
    settings_file.write_text(json.dumps(existing))
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    from typer.testing import CliRunner
    from menhir.cli.hook import hook_app

    runner = CliRunner()
    result = runner.invoke(hook_app, ["install", "--location", "user", "--frequency", "5"])
    assert result.exit_code == 0

    config = json.loads(settings_file.read_text())
    hooks = config["hooks"]["UserPromptSubmit"]
    assert len(hooks) == 2
    commands = [h["hooks"][0]["command"] for h in hooks]
    assert "some-other-hook" in commands


@pytest.mark.unit
def test_uninstall_removes_both_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.cli import hook as hook_module

    settings_file = tmp_path / "settings.local.json"
    existing = {
        "hooks": {
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {"type": "command", "command": "python -m menhir.cli hook run --frequency 5"}
                    ]
                }
            ],
            "Stop": [
                {
                    "hooks": [
                        {"type": "command", "command": "python -m menhir.cli hook run --event stop --frequency 10"}
                    ]
                }
            ],
        }
    }
    settings_file.write_text(json.dumps(existing))
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    from typer.testing import CliRunner
    from menhir.cli.hook import hook_app

    runner = CliRunner()
    result = runner.invoke(hook_app, ["uninstall", "--location", "user"])
    assert result.exit_code == 0
    assert "2 menhir hook(s)" in result.output

    config = json.loads(settings_file.read_text())
    assert "hooks" not in config


@pytest.mark.unit
def test_uninstall_preserves_other_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.cli import hook as hook_module

    settings_file = tmp_path / "settings.local.json"
    existing = {
        "hooks": {
            "UserPromptSubmit": [
                {"hooks": [{"type": "command", "command": "some-other-hook"}]},
                {
                    "hooks": [
                        {"type": "command", "command": "python -m menhir.cli hook run --frequency 5"}
                    ]
                },
            ]
        }
    }
    settings_file.write_text(json.dumps(existing))
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    from typer.testing import CliRunner
    from menhir.cli.hook import hook_app

    runner = CliRunner()
    result = runner.invoke(hook_app, ["uninstall", "--location", "user"])
    assert result.exit_code == 0

    config = json.loads(settings_file.read_text())
    hooks = config["hooks"]["UserPromptSubmit"]
    assert len(hooks) == 1
    assert hooks[0]["hooks"][0]["command"] == "some-other-hook"


@pytest.mark.unit
def test_uninstall_no_settings_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.cli import hook as hook_module

    settings_file = tmp_path / "settings.local.json"
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    from typer.testing import CliRunner
    from menhir.cli.hook import hook_app

    runner = CliRunner()
    result = runner.invoke(hook_app, ["uninstall", "--location", "user"])
    assert result.exit_code == 0
    assert "No settings file" in result.output


# ---------------------------------------------------------------------------
# _entry_has_menhir_hook predicate + malformed settings (CF-46)
# ---------------------------------------------------------------------------


def _write_settings(settings_file: Path, existing: dict) -> None:
    settings_file.write_text(json.dumps(existing))


@pytest.mark.unit
@pytest.mark.parametrize(
    "malformed_entry",
    [
        "just a string",
        {"hooks": {"not": "a list"}},
        {"hooks": ["a string member"]},
        {"hooks": [{"command": 123}]},
    ],
)
def test_uninstall_tolerates_malformed_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, malformed_entry: object
) -> None:
    from menhir.cli import hook as hook_module
    from menhir.cli.hook import hook_app
    from typer.testing import CliRunner

    settings_file = tmp_path / "settings.local.json"
    _write_settings(settings_file, {"hooks": {"UserPromptSubmit": [malformed_entry]}})
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    result = CliRunner().invoke(hook_app, ["uninstall", "--location", "user"])
    assert result.exit_code == 0
    assert "No menhir hooks found to remove." in result.output


@pytest.mark.unit
def test_uninstall_mixed_malformed_and_real_removes_only_real(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.cli import hook as hook_module
    from menhir.cli.hook import hook_app
    from typer.testing import CliRunner

    settings_file = tmp_path / "settings.local.json"
    existing = {
        "hooks": {
            "UserPromptSubmit": [
                "malformed string entry",
                {
                    "hooks": [
                        {"type": "command", "command": "python -m menhir.cli hook run --frequency 5"}
                    ]
                },
            ]
        }
    }
    _write_settings(settings_file, existing)
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    result = CliRunner().invoke(hook_app, ["uninstall", "--location", "user"])
    assert result.exit_code == 0
    assert "1 menhir hook(s)" in result.output

    config = json.loads(settings_file.read_text())
    remaining = config["hooks"]["UserPromptSubmit"]
    assert len(remaining) == 1
    assert remaining[0] == "malformed string entry"


@pytest.mark.unit
def test_uninstall_removes_wellformed_menhir_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.cli import hook as hook_module
    from menhir.cli.hook import hook_app
    from typer.testing import CliRunner

    settings_file = tmp_path / "settings.local.json"
    existing = {
        "hooks": {
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {"type": "command", "command": "python -m menhir.cli hook run --frequency 5"}
                    ]
                }
            ]
        }
    }
    _write_settings(settings_file, existing)
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    result = CliRunner().invoke(hook_app, ["uninstall", "--location", "user"])
    assert result.exit_code == 0
    assert "1 menhir hook(s)" in result.output
    config = json.loads(settings_file.read_text())
    assert "hooks" not in config


@pytest.mark.unit
def test_uninstall_keeps_wellformed_non_menhir_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.cli import hook as hook_module
    from menhir.cli.hook import hook_app
    from typer.testing import CliRunner

    settings_file = tmp_path / "settings.local.json"
    existing = {
        "hooks": {
            "UserPromptSubmit": [
                {"hooks": [{"type": "command", "command": "some-other-hook"}]}
            ]
        }
    }
    _write_settings(settings_file, existing)
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    result = CliRunner().invoke(hook_app, ["uninstall", "--location", "user"])
    assert result.exit_code == 0
    assert "No menhir hooks found to remove." in result.output
    config = json.loads(settings_file.read_text())
    assert config["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"] == "some-other-hook"


@pytest.mark.unit
def test_marker_change_followed_in_uninstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.cli import hook as hook_module
    from menhir.cli.hook import hook_app
    from typer.testing import CliRunner

    monkeypatch.setattr(hook_module, "_HOOK_MARKER", "custom.marker")
    settings_file = tmp_path / "settings.local.json"
    existing = {
        "hooks": {
            "UserPromptSubmit": [
                {"hooks": [{"type": "command", "command": "python -m custom.marker hook run"}]},
                {"hooks": [{"type": "command", "command": "python -m menhir.cli hook run"}]},
            ]
        }
    }
    _write_settings(settings_file, existing)
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    result = CliRunner().invoke(hook_app, ["uninstall", "--location", "user"])
    assert result.exit_code == 0
    config = json.loads(settings_file.read_text())
    remaining = config["hooks"]["UserPromptSubmit"]
    assert len(remaining) == 1
    assert "menhir.cli" in remaining[0]["hooks"][0]["command"]


@pytest.mark.unit
def test_marker_change_followed_in_upsert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.cli import hook as hook_module
    from menhir.cli.hook import hook_app
    from typer.testing import CliRunner

    monkeypatch.setattr(hook_module, "_HOOK_MARKER", "custom.marker")
    settings_file = tmp_path / "settings.local.json"
    existing = {
        "hooks": {
            "UserPromptSubmit": [
                {"hooks": [{"type": "command", "command": "python -m custom.marker hook run --frequency 5"}]}
            ]
        }
    }
    _write_settings(settings_file, existing)
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    result = CliRunner().invoke(hook_app, ["install", "--location", "user", "--frequency", "3"])
    assert result.exit_code == 0
    config = json.loads(settings_file.read_text())
    prompt_hooks = config["hooks"]["UserPromptSubmit"]
    assert len(prompt_hooks) == 1
    assert "--frequency 3" in prompt_hooks[0]["hooks"][0]["command"]


@pytest.mark.unit
def test_marker_change_followed_in_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.cli import hook as hook_module
    from menhir.cli.setup import _claude_hooks_installed

    repo = tmp_path
    settings = repo / ".claude" / "settings.local.json"
    settings.parent.mkdir(parents=True)
    _write_settings(
        settings,
        {
            "hooks": {
                event: [
                    {"hooks": [{"type": "command", "command": "python -m custom.marker hook run"}]}
                ]
                for event in ("UserPromptSubmit", "Stop", "SessionStart")
            }
        },
    )

    monkeypatch.setattr(hook_module, "_HOOK_MARKER", "custom.marker")
    assert _claude_hooks_installed(repo, "project") is True

    monkeypatch.setattr(hook_module, "_HOOK_MARKER", "menhir.cli")
    assert _claude_hooks_installed(repo, "project") is False


# ---------------------------------------------------------------------------
# context recall timeout (CF-23)
# ---------------------------------------------------------------------------
class _FakeStdin(io.StringIO):
    def isatty(self) -> bool:
        return False


def _fake_svc(context_builder) -> object:
    import types

    class _FakeGraphAdapter:
        def fetch_flagged_memories(self, limit=10, workspace=None):
            return [{"name": "flagged", "content": "flagged memory"}]

        def list_todos(self, status="open", limit=5):
            return []

        def list_temporal_in_window(self, window_days=30):
            return []

    return types.SimpleNamespace(
        graph_adapter=_FakeGraphAdapter(),
        context_builder=context_builder,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("event", "hook_event"), [("prompt", "UserPromptSubmit"), ("postcompact", "SessionStart")]
)
@pytest.mark.parametrize(
    ("config_source", "expected_backend", "expected_path"),
    [
        ("installed", "falkor", "state.rdb"),
        ("checkout", "falkor", "checkout.rdb"),
        ("explicit", "falkor", "explicit.rdb"),
        ("tilde_explicit", "falkor", "explicit.rdb"),
        ("missing_explicit", "neo4j", ""),
        ("untrusted_cwd", "neo4j", ""),
        ("relative_state", "neo4j", ""),
        ("relative_legacy_workspace", "neo4j", ""),
        ("cwd_state", "neo4j", ""),
        ("process_override", "neo4j", "state.rdb"),
    ],
)
@pytest.mark.usefixtures("restore_process_env")
def test_recall_hook_discovers_trusted_env_file(
    event: str,
    hook_event: str,
    config_source: str,
    expected_backend: str,
    expected_path: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    import sys
    from types import SimpleNamespace

    from menhir.cli import hook
    from menhir.config import MemorySettings
    from menhir.infrastructure.graph_backend import resolve_falkor_db_path, selected_graph_backend

    def write_env(path: Path, backend: str, db_name: str) -> None:
        db_path = (tmp_path / db_name).as_posix()
        path.write_text(f'MENHIR_GRAPH_BACKEND={backend}\nMENHIR_FALKOR_PATH="{db_path}"\n', encoding="utf-8")

    project = tmp_path / "client-project"
    project.mkdir()
    monkeypatch.chdir(project)
    write_env(project / ".env", "neo4j", "client.rdb")
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.delenv("WORKSPACE_ROOT", raising=False)
    monkeypatch.setenv("MENHIR_STATE_DIR", str(state))
    if config_source != "untrusted_cwd":
        write_env(state / ".env", "falkor", "state.rdb")

    if config_source in {"checkout", "explicit", "tilde_explicit", "missing_explicit"}:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        (checkout / "pyproject.toml").write_text('[project]\nname = "archolith-menhir"\n', encoding="utf-8")
        (checkout / ".env.example").touch()
        write_env(checkout / ".env", "falkor", "checkout.rdb")
        monkeypatch.setattr(hook, "__file__", str(checkout / "src" / "menhir" / "cli" / "hook.py"))
    else:
        venv = tmp_path / "venv"
        venv.mkdir()
        write_env(venv / ".env", "neo4j", "bystander.rdb")
        monkeypatch.setattr(hook, "__file__", str(venv / "site-packages" / "menhir" / "cli" / "hook.py"))

    for key in ("ENV_FILE", "MENHIR_GRAPH_BACKEND", "MENHIR_FALKOR_PATH", "PYTHON_DOTENV_DISABLED"):
        monkeypatch.delenv(key, raising=False)
    if config_source == "explicit":
        monkeypatch.setenv("ENV_FILE", str(tmp_path / "explicit.env"))
        write_env(tmp_path / "explicit.env", "falkor", "explicit.rdb")
    elif config_source == "tilde_explicit":
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setenv("ENV_FILE", "~/explicit.env")
        write_env(tmp_path / "explicit.env", "falkor", "explicit.rdb")
    elif config_source == "missing_explicit":
        monkeypatch.setenv("ENV_FILE", str(tmp_path / "missing.env"))
    elif config_source == "relative_state":
        (project / "relative-state").mkdir()
        write_env(project / "relative-state" / ".env", "falkor", "untrusted.rdb")
        monkeypatch.setenv("MENHIR_STATE_DIR", "relative-state")
    elif config_source == "relative_legacy_workspace":
        marker = project / "legacy" / ".agent"
        marker.mkdir(parents=True)
        write_env(marker / ".env", "falkor", "untrusted.rdb")
        monkeypatch.delenv("MENHIR_STATE_DIR")
        monkeypatch.setenv("WORKSPACE_ROOT", "legacy")
    elif config_source == "cwd_state":
        monkeypatch.setenv("MENHIR_STATE_DIR", ".")
    elif config_source == "process_override":
        monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "neo4j")

    observed: list[tuple[str, Path | None]] = []

    def build_services(settings: MemorySettings) -> SimpleNamespace:
        backend = selected_graph_backend(settings)
        db_path = Path(settings.falkor_db_path) if settings.falkor_db_path else None
        if backend == "falkor":
            db_path = resolve_falkor_db_path(settings)
        observed.append((backend, db_path))
        return SimpleNamespace(context_builder=None)

    monkeypatch.setattr("menhir.cli.bootstrap.build_hook_services", build_services)
    monkeypatch.setattr(hook, "_fetch_hook_fast_path", lambda *args, **kwargs: ([{"content": "remembered"}], [], []))
    monkeypatch.setattr(sys, "stdin", _FakeStdin('{"source": "compact"}'))
    hook.run(event=event, frequency=0)

    assert observed == [(expected_backend, (tmp_path / expected_path).resolve() if expected_path else None)]
    payload = json.loads(capsys.readouterr().out)
    assert payload["hookSpecificOutput"]["hookEventName"] == hook_event
    assert "remembered" in payload["hookSpecificOutput"]["additionalContext"]


@pytest.mark.unit
@pytest.mark.usefixtures("restore_process_env")
@pytest.mark.parametrize(
    ("event", "hook_event"),
    [("prompt", "UserPromptSubmit"), ("postcompact", "SessionStart"), ("capture", None)],
)
def test_graph_hook_rejects_relative_env_file(
    event: str,
    hook_event: str | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from unittest.mock import Mock

    from typer.testing import CliRunner

    from menhir.cli import app
    from menhir.config import MemorySettings
    from menhir.env_file import resolve_env_file

    server = tmp_path / "server"
    project = tmp_path / "client-project"
    server.mkdir()
    project.mkdir()
    (server / "selected.env").write_text("MENHIR_GRAPH_BACKEND=falkor\n", encoding="utf-8")
    (server / ".env").write_text("MENHIR_GRAPH_BACKEND=falkor\n", encoding="utf-8")
    (project / "selected.env").write_text("MENHIR_GRAPH_BACKEND=neo4j\n", encoding="utf-8")
    monkeypatch.setenv("ENV_FILE", "selected.env")
    monkeypatch.setenv("MENHIR_STATE_DIR", str(server))
    monkeypatch.chdir(server)
    assert resolve_env_file() == Path("selected.env")
    monkeypatch.chdir(project)

    load_settings = Mock(side_effect=AssertionError("hook reached graph settings"))
    monkeypatch.setattr(MemorySettings, "from_env", load_settings)
    result = CliRunner().invoke(
        app,
        ["hook", "run", "--event", event, "--frequency", "0"],
        input=json.dumps({"prompt": "The deploy failed again.", "source": "compact"}),
    )

    load_settings.assert_not_called()
    assert result.exit_code == 0
    assert "Set ENV_FILE to an absolute path" in result.stderr
    if hook_event is None:
        assert result.stdout == ""
    else:
        payload = json.loads(result.stdout)
        assert payload["continue"] is True
        assert payload["hookSpecificOutput"]["hookEventName"] == hook_event
        assert "Set ENV_FILE to an absolute path" in payload["hookSpecificOutput"]["additionalContext"]


@pytest.mark.unit
def test_context_recall_timeout_returns_flagged_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    import asyncio
    import types
    import sys

    from menhir.cli import hook as hook_module

    class _SlowBuilder:
        async def build_context(self, *args, **kwargs):
            await asyncio.sleep(10)
            return types.SimpleNamespace(context="must not appear")

    monkeypatch.setattr(hook_module, "CONTEXT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(
        "menhir.cli.bootstrap.build_hook_services",
        lambda settings=None: _fake_svc(_SlowBuilder()),
    )
    monkeypatch.setattr(sys, "stdin", _FakeStdin("{}"))

    hook_module._run_prompt_impl(
        query="a sufficiently long prompt that triggers recall",
        max_tokens=500,
        frequency=0,
        workspace=None,
    )

    captured = capsys.readouterr()
    assert "timed out" in captured.err
    assert "flagged memory" in captured.out
    assert "must not appear" not in captured.out


@pytest.mark.unit
def test_normal_context_recall_returns_context_unchanged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    import sys
    import types

    from menhir.cli import hook as hook_module

    class _FastBuilder:
        async def build_context(self, *args, **kwargs):
            return types.SimpleNamespace(context="- [0.9] recalled context block")

    monkeypatch.setattr(hook_module, "CONTEXT_TIMEOUT_S", 0.5)
    monkeypatch.setattr(
        "menhir.cli.bootstrap.build_hook_services",
        lambda settings=None: _fake_svc(_FastBuilder()),
    )
    monkeypatch.setattr(sys, "stdin", _FakeStdin("{}"))

    hook_module._run_prompt_impl(
        query="a sufficiently long prompt that triggers recall",
        max_tokens=500,
        frequency=0,
        workspace=None,
    )

    captured = capsys.readouterr()
    assert "recalled context block" in captured.out


@pytest.mark.unit
def test_backend_context_builder_sends_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from menhir.cli import _backend_context

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        return httpx.Response(200, json={"context": "backend context"})

    transport = httpx.MockTransport(handler)

    original_async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: original_async_client(*a, **k, transport=transport))

    builder = _backend_context.BackendContextBuilder("http://localhost:9000")
    import asyncio

    result = asyncio.run(builder.build_context("some query", namespace="some-ns"))
    assert result.context == "backend context"

    body = json.loads(captured["body"])
    assert body["namespace"] == "some-ns"


@pytest.mark.unit
def test_uninstall_strips_menhir_command_but_keeps_coregistered_third_party(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.cli import hook as hook_module
    from menhir.cli.hook import hook_app
    from typer.testing import CliRunner

    settings_file = tmp_path / "settings.local.json"
    existing = {
        "hooks": {
            "UserPromptSubmit": [
                {
                    "matcher": ".*",
                    "hooks": [
                        {"type": "command", "command": "python -m menhir.cli hook run --frequency 5"},
                        {"type": "command", "command": "third-party-linter --fix"},
                    ],
                }
            ]
        }
    }
    _write_settings(settings_file, existing)
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    result = CliRunner().invoke(hook_app, ["uninstall", "--location", "user"])
    assert result.exit_code == 0
    assert "1 menhir hook(s)" in result.output
    assert "1 third-party hook(s)" in result.output

    config = json.loads(settings_file.read_text())
    # The event key survives with the co-registered entry; only menhir's
    # command inside it is gone.
    entries = config["hooks"]["UserPromptSubmit"]
    assert len(entries) == 1
    assert entries[0]["matcher"] == ".*"
    assert [h["command"] for h in entries[0]["hooks"]] == ["third-party-linter --fix"]


@pytest.mark.unit
def test_remove_managed_hook_entries_keeps_coregistered_third_party() -> None:
    from menhir.cli import hook as hook_module

    hooks = {
        "PostCompact": [
            {
                "hooks": [
                    {"type": "command", "command": "python -m menhir.cli hook run --event postcompact"},
                    {"type": "command", "command": "some-other-tool"},
                ]
            }
        ]
    }
    hook_module._remove_managed_hook_entries(hooks, "PostCompact")

    # The event stays alive because a third-party command remains in the entry.
    assert [h["command"] for h in hooks["PostCompact"][0]["hooks"]] == ["some-other-tool"]


@pytest.mark.unit
def test_reinstall_over_coregistered_entry_keeps_third_party_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.cli import hook as hook_module
    from menhir.cli.hook import hook_app
    from typer.testing import CliRunner

    settings_file = tmp_path / "settings.local.json"
    existing = {
        "hooks": {
            "UserPromptSubmit": [
                {
                    "matcher": ".*",
                    "hooks": [
                        {"type": "command", "command": "python -m menhir.cli hook run --frequency 5"},
                        {"type": "command", "command": "third-party-linter --fix"},
                    ],
                }
            ]
        }
    }
    _write_settings(settings_file, existing)
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    result = CliRunner().invoke(hook_app, ["install", "--location", "user", "--frequency", "10"])
    assert result.exit_code == 0

    config = json.loads(settings_file.read_text())
    entries = config["hooks"]["UserPromptSubmit"]
    assert len(entries) == 1
    assert entries[0]["matcher"] == ".*"
    commands = [h["command"] for h in entries[0]["hooks"]]
    # The old menhir command was refreshed and the co-registered third-party
    # command survived the reinstall.
    assert "third-party-linter --fix" in commands
    menhir_commands = [c for c in commands if "menhir.cli" in c]
    assert len(menhir_commands) == 1
    assert "--frequency 10" in menhir_commands[0]


@pytest.mark.unit
def test_uninstall_kept_count_excludes_entries_that_were_never_at_risk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.cli import hook as hook_module
    from menhir.cli.hook import hook_app
    from typer.testing import CliRunner

    settings_file = tmp_path / "settings.local.json"
    existing = {
        "hooks": {
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {"type": "command", "command": "python -m menhir.cli hook run --frequency 5"},
                        {"type": "command", "command": "third-party-linter --fix"},
                    ]
                },
                {"hooks": [{"type": "command", "command": "always-was-third-party"}]},
            ]
        }
    }
    _write_settings(settings_file, existing)
    monkeypatch.setattr(hook_module, "_resolve_settings_path", lambda loc: settings_file)

    result = CliRunner().invoke(hook_app, ["uninstall", "--location", "user"])
    assert result.exit_code == 0
    # The standalone third-party entry was never co-registered; it must not
    # inflate the "kept" count.
    assert "1 third-party hook(s)" in result.output

    config = json.loads(settings_file.read_text())
    entries = config["hooks"]["UserPromptSubmit"]
    assert len(entries) == 2
    assert [h["command"] for h in entries[0]["hooks"]] == ["third-party-linter --fix"]
    assert entries[1]["hooks"][0]["command"] == "always-was-third-party"
@pytest.mark.parametrize("state,note", [
    ({"status": "completed"}, "not an outstanding obligation"),
    ({"artifact_status": "historical"}, "not current guidance"),
])
def test_pinned_lifecycle_note_survives_content_truncation(state, note):
    from menhir.cli.output import _format_item
    output = _format_item({"name": "Task", "content": "Submit report " * 80,
                           "scope": "PERSISTENT", "type": "TEMPORAL", **state})
    assert note in output
    assert "Submit report" in output
