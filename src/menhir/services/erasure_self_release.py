from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from menhir.domain.namespace import normalize_namespace
from menhir.domain.self_identity import self_uuids_for_namespace
from menhir.infrastructure.erasure_subjects import (
    ErasureSubjectStore,
    release_self_subjects,
)
from menhir.infrastructure.own_thread import on_own_thread
from menhir.infrastructure.telemetry import connect_telemetry_db
from menhir.services.unmatched_history_clear import STOP_WAIT_S, wait_out

_REQUEST_TEXT_KEYS = ("namespace", "scoped_namespace", "caller_namespace")

logger = logging.getLogger(__name__)


class SelfReleaseGraph(Protocol):
    """The one graph read the startup self-release pass makes."""

    def namespace_erasure_epochs(self) -> list[tuple[str, int]]: ...


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _inventory_namespaces(conn: sqlite3.Connection, op_id: str) -> set[str]:
    if not _has_table(conn, "erasure_subjects"):
        return set()
    return {
        str(row[0])
        for row in conn.execute(
            "SELECT subject_value FROM erasure_subjects "
            "WHERE op_id = ? AND subject_type = 'NAMESPACE'",
            (op_id,),
        )
    }


def _stored_request(conn: sqlite3.Connection, op_id: str) -> dict[str, Any]:
    if not _has_table(conn, "graph_operations"):
        return {}
    row = conn.execute(
        "SELECT request_json FROM graph_operations WHERE op_id = ?", (op_id,)
    ).fetchone()
    if row is None or not isinstance(row[0], str):
        return {}
    try:
        request = json.loads(row[0])
    except (ValueError, RecursionError):
        return {}
    return request if isinstance(request, dict) else {}


def _encodable(name: str) -> bool:
    """False for a damaged name holding a lone surrogate: no self id can be derived from it."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _request_namespaces(request: dict[str, Any]) -> set[str]:
    namespaces: set[str] = set()
    for key in _REQUEST_TEXT_KEYS:
        value = request.get(key)
        if isinstance(value, str):
            namespaces.add(value)
    keys = request.get("namespace_keys")
    if isinstance(keys, list):
        namespaces.update(item for item in keys if isinstance(item, str))
    return {name for name in namespaces if _encodable(name)}


def sealed_key_epochs(
    graph_adapter: object, keys: set[str], *, default: int
) -> dict[str, int]:
    """Each sealed namespace key with its fence's current epoch, or *default* when unknown.

    One erase can seal several namespaces, and their epochs are unrelated: a shared maximum
    would keep refusing history in the namespaces that are behind it.
    """
    read = getattr(graph_adapter, "namespace_erasure_epochs", None)
    if not keys or not callable(read):
        return dict.fromkeys(keys, default)
    current = dict(read())
    return {key: int(current.get(key, default)) for key in keys}


def survivor_epochs(
    graph_adapter: object, uuids: set[str], key_epochs: Mapping[str, int]
) -> dict[str, int]:
    """The epoch each surviving item is released at, when the sealed namespaces differ.

    A sealed namespace's own self ids get that namespace's epoch without a graph read. Any other
    item without exactly one namespace, or in one this erase did not seal, is left out: the
    caller's default, the highest sealed epoch, then refuses more rather than less.
    """
    if len(set(key_epochs.values())) < 2:
        return {}
    epochs = {
        item: epoch
        for key, epoch in key_epochs.items()
        if _encodable(key)
        for item in self_uuids_for_namespace(key)
        if item in uuids
    }
    lookup = getattr(graph_adapter, "erase_target_namespace_keys", None)
    if not callable(lookup):
        return epochs
    for item in sorted(uuids - epochs.keys()):
        keys = set(lookup(item) or [])
        if len(keys) == 1 and keys <= key_epochs.keys():
            epochs[item] = key_epochs[keys.pop()]
    return epochs


def unsealed_survivor_epochs(
    graph_adapter: object,
    fence: object,
    uuids: set[str],
    *,
    caller_namespace: str | None,
) -> tuple[dict[str, int], dict[str, int]]:
    """New epochs for the survivors of an erase that sealed no namespace (its target was gone).

    Call it after the graph scrub: raising the fence epoch there makes text read before the scrub
    older than the release. Returns the raised namespaces and each survivor's epoch. An item
    whose namespace is unknown (an unscoped erase cannot place a fact) is left out, so its
    history stays blocked rather than being released at another namespace's epoch.
    """
    bump = getattr(fence, "bump_epochs", None)
    lookup = getattr(graph_adapter, "erase_target_namespace_keys", None)
    if not uuids or not callable(bump) or not callable(lookup):
        return {}, {}
    scope = None if caller_namespace is None else normalize_namespace(caller_namespace)
    homes: dict[str, str] = {}
    for item in sorted(uuids):
        keys = {str(key) for key in lookup(item) or []}
        if not keys and scope is not None:
            keys = {scope}
        if len(keys) == 1:
            homes[item] = keys.pop()
    raised = dict(bump(set(homes.values())))
    return raised, {item: raised[key] for item, key in homes.items()}


def release_self_subjects_for_op(
    conn: sqlite3.Connection,
    *,
    op_id: str,
    epoch: int,
    key_epochs: Mapping[str, int] | None = None,
) -> int:
    """Release the self ids of every namespace an erasure op covers.

    The namespaces come from the op's NAMESPACE inventory rows and from its stored
    ``graph_operations.request_json`` (``namespace``, ``scoped_namespace``,
    ``caller_namespace`` and ``namespace_keys``). Missing rows, unreadable JSON, missing keys
    and non-string or unencodable values are ignored; ``""`` is kept as the default silo.
    ``key_epochs`` names the namespaces a memory erase sealed, each released at its own epoch;
    the namespaces found only in the stored row use *epoch*.
    Caller owns the transaction: this never commits.
    """
    namespaces = _inventory_namespaces(conn, op_id) | _request_namespaces(
        _stored_request(conn, op_id)
    )
    released = 0
    covered: set[str] = set()
    for key, key_epoch in (key_epochs or {}).items():
        if _encodable(key):
            covered.update(self_uuids_for_namespace(key))
            released += release_self_subjects(conn, namespaces=[key], epoch=key_epoch)
    rest = [n for n in namespaces if covered.isdisjoint(self_uuids_for_namespace(n))]
    return released + release_self_subjects(conn, namespaces=rest, epoch=epoch)


def run_self_release_pass(
    graph_adapter: SelfReleaseGraph,
    db_path: Path,
    *,
    stop: threading.Event | None = None,
) -> int:
    """Release the self ids of every namespace an erase finished, from startup (#883).

    The graph is read once, before any SQLite write transaction, then each namespace whose
    erase epoch is at least 1 is released in its own short transaction. A graph-read failure
    or a failure for one namespace logs a warning by exception type only and does not raise.
    """
    path = Path(db_path)
    try:
        epochs = graph_adapter.namespace_erasure_epochs()
    except Exception as exc:
        logger.warning("self release pass graph read failed: %s", type(exc).__name__)
        return 0
    if stop is not None and stop.is_set():
        return 0
    try:
        ErasureSubjectStore(db_path=path).ensure_ready()
    except Exception as exc:
        logger.warning("self release pass schema setup failed: %s", type(exc).__name__)
        return 0
    released = 0
    for namespace_key, epoch in epochs:
        if epoch < 1:
            continue
        if stop is not None and stop.is_set():
            break
        released += _release_namespace(path, namespace_key, epoch)
    logger.info("self release pass completed: released %d", released)
    return released


def _release_namespace(path: Path, namespace_key: str, epoch: int) -> int:
    """Release one namespace's self ids in its own short transaction; 0 on failure."""
    conn: sqlite3.Connection | None = None
    try:
        conn = connect_telemetry_db(path)
        conn.execute("BEGIN IMMEDIATE")
        released = release_self_subjects(conn, namespaces=[namespace_key], epoch=epoch)
        conn.commit()
        return released
    except Exception as exc:
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.rollback()
        logger.warning("self release pass transaction failed: %s", type(exc).__name__)
        return 0
    finally:
        if conn is not None:
            conn.close()


async def run_self_release_pass_async(
    graph_adapter: SelfReleaseGraph,
    db_path: Path,
) -> int:
    """Run the blocking self-release pass off the event loop, stopping it on cancellation.

    On cancellation the stop flag is set and the worker is given ``STOP_WAIT_S`` before
    ``CancelledError`` is re-raised. The worker checks the flag before each namespace.
    """
    stop = threading.Event()
    future: asyncio.Future[int] = asyncio.wrap_future(
        on_own_thread(
            "menhir-self-release",
            run_self_release_pass,
            graph_adapter,
            Path(db_path),
            stop=stop,
        )
    )
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        stop.set()
        if not await wait_out(future, STOP_WAIT_S):
            logger.warning("self release pass is still in a graph call; not waiting for it")
        raise
