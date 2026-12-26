"""Pure, bounded description of one erase journal row's progress.

No I/O, no logging and no writes: the caller supplies the row and optionally the namespace it is
allowed to see. A row the reader cannot trust is not visible under a limit; without one its state
and times are still shown, because they never depend on ``request_json``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping

from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.graph_operations_erasure_result import read_erasure_result
from menhir.infrastructure.graph_operations_model import encodes_utf8
from menhir.infrastructure.graph_operations_namespace_block import NAMESPACE_KEY_PREFIX
from menhir.infrastructure.graph_operations_transitions import OPERATOR_TOKEN_PREFIX

_STATUS_BY_STATE = {
    "COMMITTED": "finished",
    "PREPARED": "unfinished",
    "NEEDS_REVIEW": "needs_operator",
    "FAILED": "not_started",
}
UNKNOWN_STATUS = "unknown"
#: COMMITTED by `menhir saga clear-review`, which never confirms the purge.
CLOSED_UNFINISHED_STATUS = "closed_unfinished"

#: Next-step sentences. ``{op_id}`` is substituted only in the ones that show it.
NEXT_STEP_FINISHED = "Nothing is left to do."
NEXT_STEP_FINISHED_INCOMPLETE = (
    "The erase finished but did not cover all of the content; "
    "see result.incomplete_reasons for what was not covered."
)
NEXT_STEP_FINISHED_UNRECORDED = (
    "The erase finished, but Menhir did not record how complete it was."
)
NEXT_STEP_CLOSED_UNFINISHED = (
    "An operator closed this erase before Menhir confirmed that its text was removed, so some "
    "text may remain and Menhir will not retry it; an operator can inspect it with "
    "`menhir saga show {op_id}`."
)
NEXT_STEP_UNFINISHED = (
    "Menhir normally retries the erase by itself and any writes it blocks stay blocked until "
    "it finishes, so ask again later; if it stays unfinished, an operator can inspect it "
    "with `menhir saga show {op_id}`."
)
NEXT_STEP_NEEDS_OPERATOR = (
    "An operator must finish it: run `menhir saga complete-erasure {op_id} --by NAME` for a "
    "dry run, then run it again with `--apply`."
)
NEXT_STEP_NOT_STARTED = "Nothing was erased, so send the erase again."
NEXT_STEP_UNKNOWN = (
    "Menhir cannot tell how this erase ended; an operator can inspect it with "
    "`menhir saga show {op_id}`."
)


def describe_erase_status(
    row: Mapping[str, object] | None, *, namespace: str | None
) -> dict[str, object] | None:
    """Describe one EXPLICIT_ERASURE row, or None when it is not visible to ``namespace``."""
    if row is None or row.get("operation_kind") != "EXPLICIT_ERASURE":
        return None
    target = _target(row)
    if namespace is not None and not _visible(row, target, normalize_namespace(namespace)):
        return None
    status = _status(row)
    op_id = row.get("op_id")
    result = read_erasure_result(row)
    return {
        "op_id": op_id,
        "target": target,
        "status": status,
        "result": result,
        "result_recorded": result is not None,
        "started_at": _time(row.get("created_at")),
        "finished_at": _time(row.get("committed_at")) if status == "finished" else None,
        "next_retry_at": _time(row.get("erasure_next_retry_at"))
        if status == "unfinished"
        else None,
        "next_step": _next_step(status, result, op_id),
    }


def _target(row: Mapping[str, object]) -> str:
    key = row.get("target_key")
    if isinstance(key, str) and key.startswith(NAMESPACE_KEY_PREFIX):
        return "namespace"
    return "memory"


def _status(row: Mapping[str, object]) -> str:
    state = row.get("state")
    if not isinstance(state, str):
        return UNKNOWN_STATUS
    if state == "COMMITTED" and _closed_by_operator(row):
        return CLOSED_UNFINISHED_STATUS
    return _STATUS_BY_STATE.get(state, UNKNOWN_STATUS)


def _closed_by_operator(row: Mapping[str, object]) -> bool:
    # The token holds the operator's name, so it decides the status and is never returned.
    token = row.get("resolved_by_token")
    return isinstance(token, str) and token.startswith(OPERATOR_TOKEN_PREFIX)


def _time(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _op_id_text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _next_step(status: str, result: Mapping[str, object] | None, op_id: object) -> str:
    if status == "finished":
        if result is None:
            return NEXT_STEP_FINISHED_UNRECORDED
        if result.get("incomplete_reasons"):
            return NEXT_STEP_FINISHED_INCOMPLETE
        return NEXT_STEP_FINISHED
    template = {
        CLOSED_UNFINISHED_STATUS: NEXT_STEP_CLOSED_UNFINISHED,
        "unfinished": NEXT_STEP_UNFINISHED,
        "needs_operator": NEXT_STEP_NEEDS_OPERATOR,
        "not_started": NEXT_STEP_NOT_STARTED,
        "unknown": NEXT_STEP_UNKNOWN,
    }[status]
    if "{op_id}" in template:
        return template.replace("{op_id}", _op_id_text(op_id))
    return template


def _visible(row: Mapping[str, object], target: str, limit: str) -> bool:
    raw = row.get("request_json")
    if not isinstance(raw, str) or not encodes_utf8(raw):
        return False
    try:
        request = json.loads(raw)
    except (ValueError, RecursionError):
        return False
    if not isinstance(request, dict):
        return False
    if target == "namespace":
        return _namespace_erase_visible(request, limit)
    return _memory_erase_visible(request, limit)


def _optional_text(request: Mapping[str, object], key: str) -> tuple[bool, str | None]:
    value = request.get(key)
    if value is None:
        return True, None
    if not isinstance(value, str) or not encodes_utf8(value):
        return False, None
    return True, value


def _non_empty(value: str | None) -> bool:
    return value is not None and bool(value.strip())


def _whitespace_only(value: str | None) -> bool:
    return value is not None and value != "" and not value.strip()


def _namespace_erase_visible(request: Mapping[str, object], limit: str) -> bool:
    """A namespace erase is visible to the namespace it deletes from, never its group alone."""
    ok, scoped = _optional_text(request, "scoped_namespace")
    if not ok:
        return False
    ok, group = _optional_text(request, "namespace")
    if not ok:
        return False
    if _whitespace_only(scoped):
        return False
    if _non_empty(scoped):
        value = scoped
    elif _non_empty(group):
        value = group
    else:
        return False
    return normalize_namespace(value) == limit


def _memory_erase_visible(request: Mapping[str, object], limit: str) -> bool:
    """A memory erase is visible to its caller's namespace, else to every key it names."""
    ok, caller = _optional_text(request, "caller_namespace")
    if not ok:
        return False
    if caller is not None and caller != "":
        if not caller.strip():
            return False
        return normalize_namespace(caller) == limit
    return _namespace_keys_match(request, limit)


def _namespace_keys_match(request: Mapping[str, object], limit: str) -> bool:
    keys = request.get("namespace_keys")
    if not isinstance(keys, list) or not keys:
        return False
    for key in keys:
        if not isinstance(key, str) or not encodes_utf8(key):
            return False
        if not key.strip():
            return False
        if normalize_namespace(key) != limit:
            return False
    return True
