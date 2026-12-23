"""Merge and merge undo journal rows are refused once an erase may have purged their text (ADR 0028).

A writer reads an :class:`ErasureWatermark` BEFORE it loads the text it will journal. PREPARE then
refuses the row when an erase of any item the row mentions is unfinished, or finished its purge
after that read: the purge would never see the new row.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass

from menhir.infrastructure.graph_operations_model import GraphOperationError
from menhir.infrastructure.telemetry.erasure_purge import NODE_SUBJECT_TYPES

#: Operation kinds whose PREPARE stores memory text read from the graph or the merge audit.
ERASURE_CHECKED_KINDS = frozenset({"ENTITY_MERGE", "ENTITY_UNMERGE", "LEGACY_ENTITY_UNMERGE"})

_LOOKUP_CHUNK = 500

#: Lists of uuids at the top of a legacy ``merge_audit`` entry.
_LEGACY_UUID_LISTS = (
    "mentioned_by_episodes",
    "survivor_episodes_before",
    "retention_sources",
    "survivor_retention_sources_before",
)


_EPISODE_EDGES = ("MENTIONS", "RETENTION_SOURCE")


@dataclass(frozen=True)
class ErasureWatermark:
    """What the erase inventory held when a writer started reading.

    ``max_id`` is the highest subject row id; ``unpurged_ops`` are the erases whose purge was then
    unfinished.
    """

    max_id: int
    unpurged_ops: frozenset[str]


class ErasedSubjectPrepareError(GraphOperationError):
    """PREPARE refused: an erase covers something this row mentions. The message is fixed."""

    def __init__(self) -> None:
        super().__init__("an erase covers this operation's items; PREPARE refused")


def read_erasure_watermark(conn: sqlite3.Connection) -> ErasureWatermark:
    """Read both halves in one statement. A missing table means no erase was ever recorded."""
    try:
        rows = conn.execute(
            "SELECT 'max', CAST(COALESCE(MAX(id), 0) AS TEXT) FROM erasure_subjects "
            "UNION ALL "
            "SELECT 'op', op_id FROM erasure_subjects WHERE purged_at IS NULL GROUP BY op_id"
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return ErasureWatermark(0, frozenset())
        raise
    max_id = max((int(value) for kind, value in rows if kind == "max"), default=0)
    return ErasureWatermark(max_id, frozenset(str(v) for kind, v in rows if kind == "op"))


def refuse_erased_subjects(
    conn: sqlite3.Connection, subject_uuids: Iterable[str], watermark: ErasureWatermark
) -> None:
    """Raise when an erase of one of ``subject_uuids`` is unfinished or ran after ``watermark``.

    Call inside the write transaction that inserts the journal row.
    """
    wanted = sorted(subject_uuids)
    types = ", ".join("?" for _ in NODE_SUBJECT_TYPES)
    for start in range(0, len(wanted), _LOOKUP_CHUNK):
        chunk = wanted[start : start + _LOOKUP_CHUNK]
        values = ", ".join("?" for _ in chunk)
        try:
            rows = conn.execute(
                "SELECT id, op_id, purged_at FROM erasure_subjects "
                f"WHERE subject_type IN ({types}) AND subject_value IN ({values})",
                (*NODE_SUBJECT_TYPES, *chunk),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return
            raise
        for row_id, op_id, purged_at in rows:
            if purged_at is None or row_id > watermark.max_id or op_id in watermark.unpurged_ops:
                raise ErasedSubjectPrepareError()


def _add(value: object, out: set[str]) -> None:
    if isinstance(value, str) and value:
        out.add(value)


def _add_all(values: object, out: set[str]) -> None:
    if isinstance(values, list):
        for value in values:
            _add(value, out)


def _add_relationships(rels: object, out: set[str]) -> None:
    """Every relationship's peer, plus the fact uuid and episodes in its properties."""
    if not isinstance(rels, list):
        return
    for rel in rels:
        if not isinstance(rel, dict):
            continue
        _add(rel.get("peer_uuid"), out)
        props = rel.get("properties")
        if isinstance(props, dict):
            _add(props.get("uuid"), out)
            _add_all(props.get("episodes"), out)


def _add_node_uuids(node: object, out: set[str]) -> None:
    """Collect a snapshot node's uuid and what its relationships mention."""
    if not isinstance(node, dict):
        return
    _add(node.get("uuid"), out)
    _add_relationships(node.get("relationships"), out)


def _add_evidence(evidence: object, out: set[str]) -> None:
    """Delete / TTL evidence: a list of uuids or of ``{"uuid": ...}``."""
    if isinstance(evidence, list):
        for item in evidence:
            _add(item.get("uuid") if isinstance(item, dict) else item, out)


def merge_episode_uuids(snapshot_json: str | None) -> set[str]:
    """The episodes a merge's snapshot names, in either snapshot shape. Never raises.

    A merge is checked against markers on these and not on entity peers: the self entity is
    recreated under its old uuid, and its permanent marker would refuse every merge beside it.
    """
    out: set[str] = set()
    try:
        snap = json.loads(snapshot_json or "{}")
    except (TypeError, ValueError, RecursionError):
        return out
    if not isinstance(snap, dict):
        return out
    for key in _LEGACY_UUID_LISTS:
        _add_all(snap.get(key), out)
    body = snap.get("body")
    for node in (body.get("survivor"), body.get("absorbed")) if isinstance(body, dict) else ():
        rels = node.get("relationships") if isinstance(node, dict) else None
        for rel in rels if isinstance(rels, list) else ():
            if isinstance(rel, dict) and rel.get("type") in _EPISODE_EDGES:
                _add(rel.get("peer_uuid"), out)
    return out


def snapshot_subject_uuids(request: dict, snapshot_json: str | None) -> set[str]:
    """Every uuid a journal row's request and snapshot mention. Never raises."""
    out: set[str] = set()
    if isinstance(request, dict):
        _add(request.get("survivor_uuid"), out)
        _add(request.get("absorbed_uuid"), out)
        _add_all(request.get("targets"), out)
    if not snapshot_json:
        return out
    try:
        snap = json.loads(snapshot_json)
    except (TypeError, ValueError, RecursionError):
        return out
    if not isinstance(snap, dict):
        return out
    # Delete / TTL shape: {"nodes": {uuid: node}, "newly_unreferenced_evidence": ...}.
    nodes = snap.get("nodes")
    if isinstance(nodes, dict):
        for key, node in nodes.items():
            _add(key, out)
            _add_node_uuids(node, out)
    _add_evidence(snap.get("newly_unreferenced_evidence"), out)
    # Merge / unmerge shape: {"body": {"survivor": node, "absorbed": node}}.
    body = snap.get("body")
    if isinstance(body, dict):
        _add_node_uuids(body.get("survivor"), out)
        _add_node_uuids(body.get("absorbed"), out)
    # Legacy merge_audit shape: a flat entry.
    _add(snap.get("survivor_uuid"), out)
    _add(snap.get("absorbed_uuid"), out)
    _add_relationships(snap.get("relationships"), out)
    for key in _LEGACY_UUID_LISTS:
        _add_all(snap.get(key), out)
    return out
