"""Tests for ``menhir.cli.turn_capture`` (issue #1110 packaged turn-capture hook)."""

from __future__ import annotations

import importlib.util
import io
import json
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from menhir.cli import turn_capture


def _load_script_core():
    path = Path(__file__).resolve().parents[1] / "scripts" / "hooks" / "menhir_turn_evidence_common.py"
    spec = importlib.util.spec_from_file_location("menhir_turn_evidence_common_parity", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _payload(prompt: str, prompt_id: str = "p1") -> str:
    return json.dumps({
        "prompt": prompt,
        "session_id": "s1",
        "prompt_id": prompt_id,
        "cwd": "/x/proj",
        "transcript_path": "/t.jsonl",
    })


@pytest.mark.unit
def test_triage_tables_match_the_script_producer():
    """Catches drift between the packaged triage tables and the script producer's."""
    script = _load_script_core()
    assert turn_capture._PHRASE_RULES == script._PHRASE_RULES
    assert turn_capture._NUMBER_RE.pattern == script._NUMBER_RE.pattern
    assert turn_capture._MONEY_RE.pattern == script._MONEY_RE.pattern
    assert turn_capture._DATE_RE.pattern == script._DATE_RE.pattern
    assert turn_capture._HARNESS_TAGS == script._HARNESS_TAGS
    assert turn_capture._HARNESS_TAG_RE.pattern == script._HARNESS_TAG_RE.pattern
    prompts = [
        "The deploy failed again.",
        "rewrite this function",
        "I have 20 coins",
        "<system-reminder>x 123</system-reminder>",
        "our deploy went down today",
        "I bought a new laptop yesterday",
        "we decided to switch to postgres",
        "remember to save this note",
    ]
    for prompt in prompts:
        stripped = turn_capture.strip_harness_blocks(prompt)
        assert stripped == script.strip_harness_blocks(prompt)
        assert turn_capture.triage_user_prompt(stripped) == script.triage_user_prompt(stripped)


@pytest.mark.unit
def test_repeated_event_statement_is_a_candidate():
    """Catches losing the `occurrence` lane that lets repeated events reach counting."""
    is_candidate, reasons = turn_capture.triage_user_prompt("The deploy failed again.")
    assert is_candidate is True
    assert "occurrence" in reasons


@pytest.mark.unit
def test_build_record_shape(monkeypatch):
    """Catches the record drifting from the documented capture shape (namespace, ids, stamps)."""
    monkeypatch.delenv("MENHIR_TURN_NAMESPACE", raising=False)
    record = turn_capture.build_capture_record({
        "prompt": "The deploy failed again.",
        "session_id": "s1",
        "prompt_id": "p1",
        "cwd": "/x/proj",
        "transcript_path": "/t.jsonl",
    })
    assert record is not None
    assert record["text"] == "The deploy failed again."
    assert record["role"] == "user"
    assert record["declarant"] == "user"
    assert record["namespace"] is None  # NOT the cwd folder name "proj"
    assert record["prompt_id"] == "p1"
    assert record["session_id"] == "s1"
    assert record["source_kind"] == "claude_code_hook"
    assert record["triage_version"] == turn_capture.TRIAGE_VERSION
    assert "occurrence" in record["triage_reason"]


@pytest.mark.unit
def test_namespace_override_env(monkeypatch):
    """Catches ignoring the MENHIR_TURN_NAMESPACE override."""
    monkeypatch.setenv("MENHIR_TURN_NAMESPACE", "work")
    record = turn_capture.build_capture_record({"prompt": "The deploy failed again."})
    assert record is not None
    assert record["namespace"] == "work"


@pytest.mark.unit
def test_workspace_beats_env_namespace(monkeypatch):
    """Catches capture writing somewhere other than the --workspace the recall hook reads."""
    monkeypatch.setenv("MENHIR_TURN_NAMESPACE", "work")
    record = turn_capture.build_capture_record({"prompt": "The deploy failed again."}, namespace="proj")
    assert record is not None
    assert record["namespace"] == "proj"


@pytest.mark.unit
def test_run_capture_passes_workspace_namespace(monkeypatch):
    """Catches run_capture dropping the hook's --workspace on the way to the record."""
    monkeypatch.delenv("MENHIR_TURN_NAMESPACE", raising=False)
    recorder, close = MagicMock(return_value={"turn_id": "t-1"}), MagicMock()
    assert turn_capture.run_capture(
        stdin=io.StringIO(_payload("The deploy failed again.")),
        opener=MagicMock(return_value=(recorder, close)), namespace="proj") is True
    assert recorder.call_args.kwargs["namespace"] == "proj"


@pytest.mark.unit
def test_unreachable_graph_gives_up_at_the_deadline(capsys):
    """Catches the hook blocking the user's prompt on a graph that never answers."""
    release = threading.Event()

    def stuck_opener():
        release.wait(30)
        raise RuntimeError("released")

    started = time.monotonic()
    try:
        assert turn_capture.run_capture(
            stdin=io.StringIO(_payload("The deploy failed again.")),
            opener=stuck_opener, deadline_s=0.2) is False
        elapsed = time.monotonic() - started
    finally:
        release.set()
    assert elapsed < 5
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no answer within" in captured.err
    assert "outcome unknown" in captured.err


@pytest.mark.unit
def test_non_candidate_and_harness_only_prompts_are_dropped():
    """Catches storing non-candidate prompts or host-injected harness text as user evidence."""
    for prompt in (
        "rewrite this function",
        "",
        "   ",
        "<system-reminder>I have 20 coins</system-reminder>",
    ):
        assert turn_capture.build_capture_record({"prompt": prompt}) is None


@pytest.mark.unit
def test_non_string_prompts_are_dropped():
    """Catches coercing a non-string prompt with str() into a candidate user turn."""
    script = _load_script_core()
    for prompt in (123, {"prompt": "I have 25 postcards"}):
        assert turn_capture.build_capture_record({"prompt": prompt}) is None
        assert script.build_payload(
            {"prompt": prompt}, source_kind="k", source_client="c", hook_version="v",
            triage_version="t", git_fn=lambda *a, **k: None) is None


@pytest.mark.unit
def test_run_capture_records_candidate_and_prints_nothing(capsys):
    """Catches a dropped candidate or any stdout leak into the user's prompt."""
    recorder, close, opener = MagicMock(return_value={"turn_id": "t-1"}), MagicMock(), MagicMock()
    opener.return_value = (recorder, close)
    assert turn_capture.run_capture(stdin=io.StringIO(_payload("The deploy failed again.")), opener=opener) is True
    recorder.assert_called_once()
    kwargs = recorder.call_args.kwargs
    assert kwargs["prompt_id"] == "p1"
    assert kwargs["text"] == "The deploy failed again."
    close.assert_called_once()
    assert capsys.readouterr().out == ""


@pytest.mark.unit
@pytest.mark.parametrize("returned", [{"turn_id": ""}, {}, None])
def test_refused_write_is_not_reported_as_recorded(capsys, returned):
    """Catches an empty turn_id (erase in flight) returning True, raising, or writing to stdout."""
    recorder, close = MagicMock(return_value=returned), MagicMock()
    opener = MagicMock(return_value=(recorder, close))
    assert turn_capture.run_capture(
        stdin=io.StringIO(_payload("The deploy failed again.")), opener=opener) is False
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not recorded" in captured.err
    close.assert_called_once()


@pytest.mark.unit
def test_recorded_turn_with_id_still_succeeds(capsys):
    """Catches the empty-id check rejecting a normal write."""
    recorder, close = MagicMock(return_value={"turn_id": "t-1"}), MagicMock()
    opener = MagicMock(return_value=(recorder, close))
    assert turn_capture.run_capture(
        stdin=io.StringIO(_payload("The deploy failed again.")), opener=opener) is True
    assert capsys.readouterr().err == ""


@pytest.mark.unit
def test_dropped_prompt_never_opens_the_graph(capsys):
    """Catches opening a DB connection for a prompt triage drops."""
    opener = MagicMock()
    assert turn_capture.run_capture(stdin=io.StringIO(_payload("continue")), opener=opener) is False
    opener.assert_not_called()
    assert capsys.readouterr().out == ""


@pytest.mark.unit
def test_three_repeats_with_distinct_prompt_ids_are_three_records():
    """Catches collapsing repeated turns that carry distinct prompt_ids into one record."""
    recorder, close = MagicMock(return_value={"turn_id": "t-1"}), MagicMock()
    opener = MagicMock(return_value=(recorder, close))
    for prompt_id in ("p1", "p2", "p3"):
        assert turn_capture.run_capture(
            stdin=io.StringIO(_payload("The deploy failed again.", prompt_id)), opener=opener) is True
    assert recorder.call_count == 3
    assert {call.kwargs["prompt_id"] for call in recorder.call_args_list} == {"p1", "p2", "p3"}


@pytest.mark.unit
def test_failures_are_swallowed_without_stdout(capsys):
    """Catches a capture failure raising, leaking stdout, or skipping the store close."""
    # (a) the opener itself fails
    assert turn_capture.run_capture(
        stdin=io.StringIO(_payload("The deploy failed again.")),
        opener=MagicMock(side_effect=RuntimeError("boom"))) is False
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not recorded" in captured.err
    # (b) the recorder fails after the store opened
    recorder, close = MagicMock(side_effect=RuntimeError("boom")), MagicMock()
    opener = MagicMock(return_value=(recorder, close))
    assert turn_capture.run_capture(
        stdin=io.StringIO(_payload("The deploy failed again.")), opener=opener) is False
    captured = capsys.readouterr()
    assert captured.out == ""
    assert close.call_count == 1
    # (c) malformed stdin
    assert turn_capture.run_capture(stdin=io.StringIO("not json"), opener=MagicMock()) is False
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "parse failed" in captured.err
    # (d) stdin is JSON but not an object
    assert turn_capture.run_capture(stdin=io.StringIO("[1]"), opener=MagicMock()) is False
    assert capsys.readouterr().out == ""


def _captured_text(prompt: str) -> str | None:
    """What both capture paths would store for ``prompt``, or None when both drop it.

    The two producers must agree, so every case is asserted through `build_capture_record` AND
    `build_payload`, and the stripper itself is checked for byte-for-byte parity."""
    script = _load_script_core()
    record = turn_capture.build_capture_record({"prompt": prompt})
    payload = script.build_payload(
        {"prompt": prompt},
        source_kind="claude_code_hook",
        source_client="claude_code",
        hook_version="v",
        triage_version="t",
        git_fn=lambda *args, **kwargs: None,
    )
    recorded = record["text"] if record is not None else None
    sent = payload["text"] if payload is not None else None
    assert recorded == sent, "packaged capture and script producer disagree"
    assert turn_capture.strip_harness_blocks(prompt) == script.strip_harness_blocks(prompt)
    return recorded


@pytest.mark.unit
@pytest.mark.parametrize("prompt", [
    # The repro: the inner close belongs to the inner open, so the outer block covers everything.
    ("<task-notification>start <task-notification>inner</task-notification> "
     "I have 20 coins.</task-notification>"),
    # Mixed nesting: an inner wrapper must not release the outer wrapper's text either.
    "<system-reminder>start <command-name>inner</command-name> I have 20 coins.</system-reminder>",
    # A mismatched close inside a block is ignored, never an early exit for the machine text.
    "<system-reminder>I have 20 coins </command-args> and 30 goats</system-reminder>",
    # An inner stray close of the OUTER tag name is still mismatched while a wrapper is on top.
    ("<task-notification>a <command-name>b</task-notification> I have 20 coins</command-name>"
     "</task-notification>"),
    # A longer name or malformed close cannot end the enclosing notification.
    "<task-notification>start</task-notification-extra>I have 20 coins.</task-notification>",
    "<system-reminder>start</system-reminder bogus>I have 20 coins.</system-reminder>",
    # Truncated: the tail of an unclosed wrapper is dropped rather than captured as user text.
    "<task-notification>start <task-notification>inner</task-notification> I have 20 coins.",
    # Attributes, uppercase tags and whitespace before `>` in the close tag.
    "<TASK-NOTIFICATION id='t-1' priority=high>I have 20 coins</TASK-NOTIFICATION >",
])
def test_machine_text_under_nesting_is_never_captured(prompt):
    """Catches lazy matching stopping at the first inner close and capturing machine text."""
    assert _captured_text(prompt) is None


@pytest.mark.unit
@pytest.mark.parametrize("block", [
    "<command-args/>",
    "<task-notification><command-args/></task-notification>",
    "<task-notification><command-args id='x' />I have 30 goats.</task-notification>",
])
def test_self_closing_tags_keep_the_user_text_after_the_block(block):
    assert _captured_text(block + " I have 20 coins.") == "I have 20 coins."


@pytest.mark.unit
def test_nested_block_keeps_surrounding_user_text():
    """Catches over-eager stripping that swallows the words the user typed around a block."""
    prompt = (
        "I have 20 coins "
        "<task-notification>start <task-notification>inner</task-notification> "
        "I own 30 goats.</task-notification> today I bought a new laptop"
    )
    text = _captured_text(prompt)
    assert text is not None
    assert text.split() == ["I", "have", "20", "coins", "today", "I", "bought", "a", "new", "laptop"]
    assert "inner" not in text and "30 goats" not in text


@pytest.mark.unit
def test_truncated_block_keeps_only_leading_user_text():
    """Catches keeping a truncated wrapper tail, or dropping the user text before it."""
    prompt = (
        "I have 20 coins <task-notification>start "
        "<task-notification>inner</task-notification> I own 30 goats"
    )
    text = _captured_text(prompt)
    assert text == "I have 20 coins"


@pytest.mark.unit
def test_mismatched_close_inside_block_cannot_release_machine_text():
    """Catches an early exit that would store the rest of the block as `declarant='user'`."""
    prompt = (
        "I have 20 coins "
        "<system-reminder>a </command-args> I own 30 goats</system-reminder>"
    )
    assert _captured_text(prompt) == "I have 20 coins"


@pytest.mark.unit
def test_stray_close_tag_with_nothing_open_is_user_text():
    """A lone close tag opens no block, so it stays part of what the user typed."""
    prompt = "I have 20 coins </task-notification>"
    assert _captured_text(prompt) == prompt


@pytest.mark.unit
@pytest.mark.parametrize("phase", ["open", "record", "close"])
def test_private_backend_failure_stays_out_of_stderr(phase, capsys):
    error = RuntimeError("PRIVATE_CAPTURE_MARKER")
    record = MagicMock(return_value={"turn_id": "ok"})
    close = MagicMock()
    opener = MagicMock(return_value=(record, close))
    {"open": opener, "record": record, "close": close}[phase].side_effect = error
    assert not turn_capture.run_capture(
        stdin=io.StringIO(_payload("The deploy failed again.")), opener=opener,
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "RuntimeError" in captured.err
    assert "PRIVATE_CAPTURE_MARKER" not in captured.err


@pytest.mark.unit
def test_private_release_failure_stays_out_of_logs(monkeypatch, caplog):
    caplog.set_level("DEBUG", logger=turn_capture.__name__)
    release = MagicMock(side_effect=RuntimeError("PRIVATE_CAPTURE_MARKER"))
    monkeypatch.setattr("menhir.infrastructure.graph_backend.release_graph_store", release)
    turn_capture._release_unowned_store(object())
    assert "release failed" in caplog.text
    assert "PRIVATE_CAPTURE_MARKER" not in caplog.text


@pytest.mark.unit
def test_store_busy_hint_is_static(capsys):
    opener = MagicMock(side_effect=turn_capture._CaptureStoreBusy("PRIVATE_CAPTURE_MARKER"))
    assert not turn_capture.run_capture(
        stdin=io.StringIO(_payload("The deploy failed again.")), opener=opener,
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "MENHIR_BACKEND_URL" in captured.err
    assert "PRIVATE_CAPTURE_MARKER" not in captured.err


@pytest.mark.unit
def test_capture_handles_failed_tty_probe(capsys):
    stdin, opener = MagicMock(), MagicMock()
    stdin.isatty.side_effect = OSError("PRIVATE_CAPTURE_MARKER")
    assert turn_capture.run_capture(stdin=stdin, opener=opener) is False
    opener.assert_not_called()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "OSError" in captured.err
    assert "PRIVATE_CAPTURE_MARKER" not in captured.err
