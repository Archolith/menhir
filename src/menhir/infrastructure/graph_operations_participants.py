"""Participant re-fencing helpers shared by the graph-operations journal mixins.

Split out of ``graph_operations_ownership`` to break an import cycle: the ownership and the
transitions mixin both need the participants to re-fence on reopen, so those helpers live here and
import neither mixin.
"""

from __future__ import annotations

import json

from menhir.infrastructure.graph_operations_graph_step import lenient_text
from menhir.infrastructure.graph_operations_model import (
    _participants_from_request_json,
    encodes_utf8,
)
from menhir.infrastructure.graph_operations_namespace_block import NAMESPACE_KEY_PREFIX


def _is_namespace_target(target_key: object) -> bool:
    return isinstance(target_key, str) and target_key.startswith(NAMESPACE_KEY_PREFIX)


def _decode_request(request_json: object) -> dict[str, object] | None:
    """The stored request as a JSON object, or None for undecodable/invalid/non-object text."""
    if not isinstance(request_json, str):
        return None
    try:
        request = json.loads(request_json)
    except (ValueError, RecursionError):
        return None
    return request if isinstance(request, dict) else None


def _utf8_text_list(value: object) -> bool:
    """True for a list whose every item is a non-empty string that encodes to UTF-8."""
    return isinstance(value, list) and all(encodes_utf8(item) and item for item in value)


def _memory_request_is_damaged(request_json: object, target_uuid: object) -> bool:
    """True when a memory erase's request has no usable target list."""
    request = _decode_request(request_json)
    if request is None:
        return True
    targets = request.get("targets")
    if not targets or not _utf8_text_list(targets):
        return True
    # Present fence_uuids must be a list of storable uuids (an empty list is fine); anything else
    # is damaged, and so is a uuid SQLite cannot store as TEXT.
    if "fence_uuids" in request and not _utf8_text_list(request["fence_uuids"]):
        return True
    if target_uuid is not None and not encodes_utf8(target_uuid):
        return True
    return bool(target_uuid) and target_uuid not in targets


def _table_exists(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _damaged_memory_participants(conn, op_id: str) -> list[str]:
    """Participants of a damaged memory erase from its subject inventory and locks held."""
    seen: dict[str, None] = {}
    with lenient_text(conn):
        if _table_exists(conn, "erasure_subjects"):
            rows = conn.execute(
                "SELECT subject_value FROM erasure_subjects "
                "WHERE op_id = ? AND subject_type = 'NODE_UUID' ORDER BY id ASC",
                (op_id,),
            ).fetchall()
            for (value,) in rows:
                if isinstance(value, str) and value:
                    seen.setdefault(value, None)
        locks = conn.execute(
            "SELECT entity_uuid FROM graph_operation_locks WHERE op_id = ? ORDER BY entity_uuid",
            (op_id,),
        ).fetchall()
    for (value,) in locks:
        if isinstance(value, str) and value:
            seen.setdefault(value, None)
    return list(seen)


def _reopen_participants(conn, op_id: str, kind: str, request_json: object, target_key: object,
                         target_uuid: object) -> list[str]:
    """Participant uuids to re-fence on reopen; a damaged row falls back to its inventory."""
    if _is_namespace_target(target_key):
        if _decode_request(request_json) is None:
            return []
        return _participants_from_request_json(
            kind, request_json if isinstance(request_json, str) else None
        )
    if _memory_request_is_damaged(request_json, target_uuid):
        return _damaged_memory_participants(conn, op_id)
    return _participants_from_request_json(
        kind, request_json if isinstance(request_json, str) else None
    )
