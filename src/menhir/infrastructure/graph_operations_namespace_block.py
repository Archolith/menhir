"""A single-memory erase waits while an erase of its namespace is unfinished (ADR 0028).

Unfinished means a PREPARED or NEEDS_REVIEW namespace erase with no valid graph-step record: its
graph delete may still have to run. Once the step is recorded the fence is open again. A namespace
erase never checks for memory erases, so the wait only goes one way and cannot deadlock.

Every function here runs inside the caller's write transaction (``BEGIN IMMEDIATE``).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any

from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.graph_operations_graph_step import (
    graph_step_record_is_invalid,
    lenient_text,
)
from menhir.infrastructure.graph_operations_model import GraphOperationError

_ERASURE_KIND = "EXPLICIT_ERASURE"
#: The ``target_key`` prefix of a namespace erase row.
NAMESPACE_KEY_PREFIX = "erasure:namespace:"
_NAMESPACE_TARGET_PREFIX = NAMESPACE_KEY_PREFIX


class NamespaceEraseUnfinishedError(GraphOperationError):
    """An unfinished namespace erase covers this memory erase. ``op_id`` names that erase."""

    def __init__(self, op_id: str) -> None:
        super().__init__(f"namespace erase {op_id} is unfinished")
        self.op_id = op_id


def refuse_memory_prepare(
    conn: sqlite3.Connection, operation_kind: str, target_key: str | None, request_json: str
) -> None:
    """Refuse the PREPARE of a memory erase whose namespace has an unfinished erase."""
    if operation_kind != _ERASURE_KIND or target_key is not None:
        return
    request = _request(request_json)
    keys = request.get("namespace_keys") if request is not None else None
    if not isinstance(keys, list):
        return
    blocking = _unfinished_namespace_erase(conn, keys)
    if blocking is not None:
        raise NamespaceEraseUnfinishedError(blocking)


def refuse_memory_claim(
    conn: sqlite3.Connection, op_id: str, looked_up: Iterable[str] | None
) -> None:
    """Refuse the claim of a memory erase row while its namespace has an unfinished erase.

    ``looked_up`` serves a row stored without ``namespace_keys``. With no key from either, and no
    ``caller_namespace``, the row waits for any unfinished namespace erase.
    """
    with lenient_text(conn):
        row = conn.execute(
            "SELECT operation_kind, target_key, request_json FROM graph_operations "
            "WHERE op_id = ?",
            (op_id,),
        ).fetchone()
    if row is None or row[0] != _ERASURE_KIND or row[1] is not None:
        return
    request = _request(row[2]) or {}
    stored = request.get("namespace_keys")
    keys: list[Any] | None = stored if isinstance(stored, list) else list(looked_up or []) or None
    if keys is None and request.get("caller_namespace") is not None:
        keys = [request["caller_namespace"]]
    blocking = _unfinished_namespace_erase(conn, keys)
    if blocking is not None:
        conn.rollback()
        raise NamespaceEraseUnfinishedError(blocking)


def _unfinished_namespace_erase(
    conn: sqlite3.Connection, keys: Iterable[object] | None
) -> str | None:
    """The op id of an unfinished namespace erase covering one of ``keys`` (None: covering any)."""
    wanted = None if keys is None else {normalize_namespace(key) for key in keys}
    if wanted is not None and not wanted:
        return None
    with lenient_text(conn):
        rows = conn.execute(
            "SELECT op_id, target_key, request_json, erasure_graph_step FROM graph_operations "
            "WHERE operation_kind = ? AND state IN ('PREPARED', 'NEEDS_REVIEW') "
            "AND target_key LIKE ?",
            (_ERASURE_KIND, _NAMESPACE_TARGET_PREFIX + "%"),
        ).fetchall()
    for row in rows:
        if row[3] is not None and not graph_step_record_is_invalid(row[3]):
            continue
        covered = _covered(conn, str(row[0]), row[1], row[2])
        if wanted is None or covered is None or wanted & covered:
            return str(row[0])
    return None


def _covered(
    conn: sqlite3.Connection, op_id: str, target_key: object, raw_request: object
) -> set[str] | None:
    """The namespaces a namespace erase deletes from: its group, and its scope when readable.

    A damaged stored request has lost its scope, so the NAMESPACE subjects the erase recorded
    stand in for it. With none recorded the scope is unknown, so None means the erase covers
    every namespace.
    """
    group = normalize_namespace(str(target_key)[len(_NAMESPACE_TARGET_PREFIX):])
    request = _request(raw_request)
    if request is None or _wrong_scope_type(request):
        recorded = _recorded_namespaces(conn, op_id)
        return {group} | recorded if recorded else None
    covered = {group}
    scoped = request.get("scoped_namespace")
    if isinstance(scoped, str):
        covered.add(normalize_namespace(scoped))
    return covered


def _wrong_scope_type(request: Mapping[str, Any]) -> bool:
    """True when ``scoped_namespace`` is absent or is neither a string nor null."""
    if "scoped_namespace" not in request:
        return True  # every release wrote it, so its absence is damage
    scoped = request["scoped_namespace"]
    return scoped is not None and not isinstance(scoped, str)


def _recorded_namespaces(conn: sqlite3.Connection, op_id: str) -> set[str]:
    """The normalized NAMESPACE subjects recorded for ``op_id``; empty when none are known."""
    try:
        with lenient_text(conn):
            rows = conn.execute(
                "SELECT subject_value FROM erasure_subjects "
                "WHERE op_id = ? AND subject_type = 'NAMESPACE'",
                (op_id,),
            ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise
        return set()
    return {normalize_namespace(value) for (value,) in rows if isinstance(value, str)}


def _request(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, (str, bytes)):
        return None
    try:
        request = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return request if isinstance(request, dict) else None
