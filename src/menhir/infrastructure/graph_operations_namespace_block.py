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
_NAMESPACE_TARGET_PREFIX = "erasure:namespace:"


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
    keys = _request(request_json).get("namespace_keys")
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
    request = _request(row[2])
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
        if wanted is None or wanted & _covered(row[1], _request(row[2])):
            return str(row[0])
    return None


def _covered(target_key: object, request: Mapping[str, Any]) -> set[str]:
    """The namespaces a namespace erase deletes from: its group, and its scope when readable."""
    covered = {normalize_namespace(str(target_key)[len(_NAMESPACE_TARGET_PREFIX):])}
    scoped = request.get("scoped_namespace")
    if isinstance(scoped, str):
        covered.add(normalize_namespace(scoped))
    return covered


def _request(raw: object) -> dict[str, Any]:
    if not isinstance(raw, (str, bytes)):
        return {}
    try:
        request = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return request if isinstance(request, dict) else {}
