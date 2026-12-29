"""Packaged twin of ``scripts/hooks/menhir_turn_evidence.py`` (issue #1110).

Observes every Claude Code ``UserPromptSubmit`` prompt but stores only those that pass the
deterministic triage; no LLM runs here. Writes straight to the graph like the in-package recall
hook (not over HTTP), prints nothing to stdout, and never fails the user's turn. The triage
tables below are verbatim copies of ``scripts/hooks/menhir_turn_evidence_common.py``, pinned
equal by a parity test.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

SOURCE_KIND = "claude_code_hook"
SOURCE_CLIENT = "claude_code"
TRIAGE_VERSION = "menhir-cli-capture-v1"
HOOK_VERSION = "menhir-cli-capture-v1"

# --- deterministic triage (verbatim copy of menhir_turn_evidence_common.py) -------------------------


_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_MONEY_RE = re.compile(r"\$\s*\d+|\b\d+\s?(?:usd|dollars|bucks|cents)\b")
_DATE_RE = re.compile(
    r"\b(?:today|yesterday|tomorrow|last\s+week|next\s+week|last\s+month|this\s+year|"
    r"january|february|march|april|may|june|july|august|september|october|november|december|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
)

#: deterministic phrase signals -> reason label. Kept intentionally small and local; tune as needed.
_PHRASE_RULES: dict[str, tuple[str, ...]] = {
    "i_have": ("i have", "i've got", "i own", "i keep"),
    "i_bought": ("i bought", "i purchased", "i got ", "i acquired"),
    "i_use": ("i use", "i'm using", "i am using"),
    "preference": ("i prefer", "i like", "i don't like", "i do not like", "i hate", "i love", "i enjoy"),
    "cessation": ("i no longer", "i stopped", "i quit", "cancelled", "canceled", "closed",
                  "retired", "deprecated", "archived", "shut down"),
    "remember": ("remember", "save this", "note that", "keep in mind", "for the record"),
    "change": ("changed from", "changed to", "now it is", "now it's", "current is", "currently",
               "the current", "switched to", "moved to"),
    "decision": ("we decided", "we agreed", "i decided", "decision:", "let's go with", "going with"),
    "correction": ("actually", "correction", "not anymore", "no longer", "to be clear", "i meant"),
    # Repeated or notable happenings, so "the deploy failed again" reaches the counting lane (#1110).
    "occurrence": ("again", "failed", "broke", "crashed", "went down", "outage", "happened"),
    "possession_state": ("my ", "our "),
}


#: Wrapper tags the HOST injects into the `prompt` field. What is inside them is machine-generated --
#: background-task completions, slash-command envelopes, re-injected context -- and the user never
#: typed a character of it. It arrives on the same field as their words, so without this it is stored
#: `role='user', declarant='user'`: a claim about who said it that is simply false. ADR 0001 makes
#: declarant load-bearing precisely because downstream consumers may not second-guess it, so the lie
#: does not stay contained -- `create_evidence_projection` is fail-closed on `declarant='user'` and a
#: task notification walks straight through it into an `:Episodic` stamped `source='user'`.
_HARNESS_TAGS = (
    "task-notification",
    "system-reminder",
    "local-command-caveat",
    "local-command-stdout",
    "command-name",
    "command-message",
    "command-args",
)

#: Group 1 marks a close tag. Only openers accept attributes. A close must match the whole name.
#: Matched one tag at a time so nesting can be tracked with a stack: a lazy `.*?` pairing let an
#: inner `</task-notification>` close the outer block and release the rest of the notification as if
#: the user had typed it.
_HARNESS_TAG_RE = re.compile(
    r"<(/)?(" + "|".join(_HARNESS_TAGS) + r")(?(1)\s*|(?=[\s/>])[^<>]*)>",
    re.IGNORECASE,
)


def strip_harness_blocks(text: str) -> str:
    """Return only what the USER typed, with host-injected blocks removed.

    Runs BEFORE triage, which matters twice over. The obvious effect is that a prompt which was
    nothing but a notification now has no text left and is dropped instead of stored as a user
    statement. The less obvious one is that triage stops reading machine text: 468 of the 469
    notifications captured in production qualified on reason `number`, matching the hex digits in
    their own `task-id` and `tool-use-id`. Stripping after triage would fix neither.

    Substitutes a space rather than empty string so removing a mid-sentence block cannot fuse the
    words on either side of it into one.

    Single pass over the tags with a stack of open wrappers, so same-tag nesting closes innermost
    first and mixed nesting is tracked per tag. A close tag that does not match the wrapper on top
    of the stack is ignored rather than ending the block: releasing machine text as user text is the
    one failure this function exists to prevent. An opened-but-never-closed wrapper is observed in
    the wild (6 of 469 captured notifications arrived truncated mid-block), and its tail is dropped
    to end-of-prompt: dropping a turn is recoverable, wrong provenance is not.
    """
    if not text:
        return ""
    chunks: list[str] = []
    stack: list[str] = []
    cursor = 0
    for match in _HARNESS_TAG_RE.finditer(text):
        is_close = bool(match.group(1))
        name = match.group(2).lower()
        if match.group().endswith("/>"):
            if not stack:
                chunks.extend((text[cursor:match.start()], " "))
                cursor = match.end()
            continue
        if stack:
            if not is_close:
                stack.append(name)
            elif name == stack[-1]:
                stack.pop()
                if not stack:
                    chunks.append(" ")
                    cursor = match.end()
            continue  # a mismatched close inside a block must not release the block's text
        if is_close:
            continue  # a stray close tag with nothing open is the user's own text, left in place
        chunks.append(text[cursor:match.start()])
        stack.append(name)
        cursor = match.end()
    # An empty stack means every wrapper closed; a non-empty one is a truncated tail, dropped whole.
    chunks.append(" " if stack else text[cursor:])
    return "".join(chunks).strip()


def triage_user_prompt(text: str) -> tuple[bool, list[str]]:
    """Deterministic, LLM-free triage. Returns (is_candidate, sorted_reasons). A prompt is a candidate
    if it matches any evidence signal; a boring instruction to the agent matches nothing and is
    dropped. This is the SINGLE triage every producer shares."""
    t = (text or "").lower()
    reasons: list[str] = []
    if _NUMBER_RE.search(t):
        reasons.append("number")
    if _MONEY_RE.search(t):
        reasons.append("money")
    if _DATE_RE.search(t):
        reasons.append("date_time")
    for reason, phrases in _PHRASE_RULES.items():
        if any(p in t for p in phrases):
            reasons.append(reason)
    return (bool(reasons), sorted(set(reasons)))


# --- capture ----------------------------------------------------------------------------------------


def build_capture_record(hook_input: dict, namespace: str | None = None) -> dict[str, Any] | None:
    """Keyword arguments for ``record_turn_evidence``, or None when there is nothing to store.

    ``namespace`` is the hook's ``--workspace``. A client pin replaces it when the record is written
    (``_open_recorder``), as it does for the recall hook's reads."""
    prompt = hook_input.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return None
    # Strip BEFORE triage, and store the stripped text: the record is stamped `declarant='user'`,
    # so whatever survives here is what Menhir will assert the user said.
    text = strip_harness_blocks(prompt)
    if not text:
        return None
    is_candidate, reasons = triage_user_prompt(text)
    if not is_candidate:
        return None
    # Write where the recall hook reads: its --workspace, else MENHIR_TURN_NAMESPACE, else the default
    # silo; never the cwd folder name (the scripts in scripts/hooks do the same). A client pin overrides all
    # three in `_open_recorder`.
    namespace = (
        (namespace or "").strip()
        or (os.environ.get("MENHIR_TURN_NAMESPACE") or "").strip()
        or None
    )
    session_id = hook_input.get("session_id") or None
    return dict(
        text=text,
        role="user",
        declarant="user",
        session_id=session_id,
        namespace=namespace,
        source_kind=SOURCE_KIND,
        source_client=SOURCE_CLIENT,
        hook_version=HOOK_VERSION,
        source_id=session_id or hook_input.get("transcript_path"),
        cwd=hook_input.get("cwd"),
        transcript_path=hook_input.get("transcript_path"),
        prompt_id=(hook_input.get("prompt_id") or None),
        triage_reason=reasons,
        triage_version=TRIAGE_VERSION,
    )


def _open_remote_recorder(
    backend_url: str, api_key: str, client_name: str, pin: str | None
) -> tuple[Callable[..., Any], Callable[[], None]]:
    from menhir.cli._backend_context import BackendContextBuilder

    client = BackendContextBuilder(backend_url, api_key=api_key, client_name=client_name)

    def record_remote(**kwargs: object) -> object:
        if pin:
            kwargs["namespace"] = pin
        return client.record_turn_evidence(**kwargs)

    return record_remote, lambda: None


class _CaptureStoreBusy(RuntimeError):
    """The local embedded store is owned by another process."""


def _capture_failure_hint(err: BaseException) -> str:
    """Use fixed guidance only. Driver messages may contain prompts or credentials."""
    from menhir.domain.erased_write import ErasedWriteRefusedError, erased_write_refusal_from_code

    if isinstance(err, _CaptureStoreBusy):
        return "embedded store busy, set MENHIR_BACKEND_URL or stop the server"
    env_hint = "Set ENV_FILE to an absolute path for Menhir hooks."
    if type(err) is ValueError and len(err.args) == 1 and type(err.args[0]) is str and err.args[0] == env_hint:
        return env_hint
    if isinstance(err, ErasedWriteRefusedError) and type(err.code) is str:
        refusal = erased_write_refusal_from_code(err.code, None)
        if refusal is not None:
            return f"ErasedWriteRefusedError: {refusal}"
    return type(err).__name__


def _release_unowned_store(store: object) -> None:
    """Release a store whose owner was never built; no-op when there is none."""
    if store is None:
        return
    from menhir.infrastructure.graph_backend import release_graph_store

    try:
        release_graph_store(store)
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask capture outcome
        logger.debug("menhir capture: graph store release failed (%s)", type(exc).__name__)


def _open_recorder() -> tuple[Callable[..., Any], Callable[[], None]]:
    """Open only the graph fast path; return ``(record, close)``.

    ``record`` is ``record_turn_evidence`` with the namespace forced to this client's pin, if any.

    Mirrors the first lines of ``menhir.cli.bootstrap.build_hook_services``. Imports stay inside
    the function so a dropped prompt skips the settings and graph imports."""
    from menhir.cli.hook import _load_env, client_namespace_pin
    from menhir.config import MemorySettings
    from menhir.core.bootstrap import build_graph_adapter, resolve_graph_extensions
    from menhir.infrastructure.graph_backend import (
        acquire_graph_store_ownership,
        is_store_busy_error,
        open_graph_store,
        release_graph_store,
        selected_graph_backend,
    )

    _load_env()
    settings = MemorySettings.from_env()
    pin = client_namespace_pin(settings)
    backend_kind = selected_graph_backend(settings)
    backend_url = (settings.backend_url or "").strip().rstrip("/")

    if backend_kind == "falkor" and backend_url:
        return _open_remote_recorder(
            backend_url, settings.api_key, settings.mcp_client_name, pin
        )

    store: Any = None
    try:
        store = open_graph_store(settings)
        if backend_kind == "falkor":
            acquire_graph_store_ownership(store)
        adapter = build_graph_adapter(store, settings, extensions=resolve_graph_extensions(None))
    except Exception as exc:
        # An opened store without a built owner would leak the db (and its file lock).
        _release_unowned_store(store)
        if backend_kind == "falkor" and is_store_busy_error(exc):
            raise _CaptureStoreBusy(
                "Embedded FalkorDBLite store is exclusively owned by a running Menhir server. "
                "Set MENHIR_BACKEND_URL (e.g. http://127.0.0.1:8765) so CLI hooks route through "
                "the owning runtime, or stop the server for offline direct access."
            ) from exc
        raise

    def record(**kwargs: object) -> object:
        if pin:
            kwargs["namespace"] = pin
        return adapter.record_turn_evidence(**kwargs)

    def close() -> None:
        try:
            if callable(getattr(store, "close", None)):
                release_graph_store(store)
        except Exception as exc:  # noqa: BLE001 - cleanup must not mask capture outcome
            logger.warning("menhir capture: graph store close failed (%s)", type(exc).__name__)

    return record, close


Opener = Callable[[], tuple[Callable[..., Any], Callable[[], None]]]


# The driver has no connect deadline, and Claude Code waits for the hook before sending the prompt.
CAPTURE_DEADLINE_S = 5.0


def _record_with_deadline(opener: Opener, kwargs: dict[str, Any], deadline_s: float) -> bool:
    """Run open+record+close on a daemon thread; False (outcome unknown) past the deadline.

    A stuck connection is abandoned with the thread when the hook process exits."""
    outcome: dict[str, BaseException | None] = {}
    result: dict[str, object] = {}

    def work() -> None:
        try:
            record, close = opener()
            try:
                result["value"] = record(**kwargs)
            finally:
                close()
            outcome["error"] = None
        except BaseException as exc:  # reported by the caller, never raised into the turn
            outcome["error"] = exc

    worker = threading.Thread(target=work, name="menhir-capture", daemon=True)
    worker.start()
    worker.join(deadline_s)
    if "error" not in outcome:
        print(f"menhir capture: outcome unknown (no answer within {deadline_s:g}s)", file=sys.stderr)
        return False
    if outcome["error"] is not None:
        suffix = _capture_failure_hint(outcome["error"])
        print(f"menhir capture: not recorded ({suffix})", file=sys.stderr)
        return False
    value = result.get("value")
    turn_id = value.get("turn_id") if isinstance(value, dict) else None
    if not str(turn_id or "").strip():
        print(
            "menhir capture: not recorded (empty turn id: an erase is in progress "
            "or the turn was erased)",
            file=sys.stderr,
        )
        return False
    return True


def run_capture(
    stdin: Any = None,
    opener: Opener | None = None,
    *,
    namespace: str | None = None,
    deadline_s: float = CAPTURE_DEADLINE_S,
) -> bool:
    """Entry point for ``menhir hook run --event capture``; True when a turn was recorded.

    Never writes to stdout (a UserPromptSubmit hook's stdout is injected into the user's prompt),
    never raises, and gives up after ``deadline_s``."""
    stdin = stdin if stdin is not None else sys.stdin
    try:
        isatty = getattr(stdin, "isatty", None)
        if callable(isatty) and isatty():
            return False
        hook_input = json.load(stdin)
    except Exception as exc:
        print(f"menhir capture: stdin parse failed ({type(exc).__name__})", file=sys.stderr)
        return False
    if not isinstance(hook_input, dict):
        return False
    # Triage first: a dropped prompt never opens a DB connection.
    kwargs = build_capture_record(hook_input, namespace=namespace)
    if kwargs is None:
        return False
    return _record_with_deadline(opener or _open_recorder, kwargs, deadline_s)
