"""One strict reader for the stored request of an EXPLICIT_ERASURE journal row.

The request JSON is written at PREPARE and read back on every claim and replay. Reading is
strict: a present key of the wrong type, a request that disagrees with the row's kind or its
NAMESPACE inventory, or JSON that cannot be read as an object is damage and raises
:class:`DamagedEraseRequestError` with fixed text only. A key an older version never wrote is
not damage.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.graph_operations_model import encodes_utf8
from menhir.infrastructure.graph_operations_namespace_block import NAMESPACE_KEY_PREFIX
from menhir.services.erasure_resend import stored_mode

#: Fixed message of :class:`DamagedEraseRequestError`; never includes stored text.
DAMAGED_REQUEST = "stored erase request is damaged"

_INVENTORY_MISMATCH = "namespace inventory does not match the row"
_TEXT_KEYS = ("namespace", "scoped_namespace", "caller_namespace")
_TEXT_LIST_KEYS = ("targets", "fence_uuids")


class DamagedEraseRequestError(Exception):
    """The stored request cannot be trusted. Carries fixed text only, never stored content."""

    def __init__(self) -> None:
        super().__init__(DAMAGED_REQUEST)


@dataclass(frozen=True)
class StoredRequest:
    """The trusted fields of an EXPLICIT_ERASURE row's stored request."""

    group: str | None
    scope: str | None
    mode: str | None
    caller_namespace: str | None
    fence_uuids: tuple[str, ...]
    twin_missing: bool


@dataclass(frozen=True)
class EraseName:
    """An operator-supplied name for one erasure target."""

    memory: str | None = None
    namespace: str | None = None


def name_matches(
    row: Mapping[str, Any],
    named: EraseName,
    namespaces: set[str],
    node_uuids: set[str],
) -> bool:
    """True when ``named`` names the row's erasure kind and target."""
    if not named.memory and not named.namespace:
        return False
    keyed = _has_namespace_prefix(row)
    if keyed != bool(namespaces):
        return False
    if keyed:
        return _namespace_name_matches(row, named, namespaces)
    return _memory_name_matches(row, named, node_uuids)


def _has_namespace_prefix(row: Mapping[str, Any]) -> bool:
    target = row.get("target_key")
    return isinstance(target, str) and target.startswith(NAMESPACE_KEY_PREFIX)


def _memory_name_matches(
    row: Mapping[str, Any], named: EraseName, node_uuids: set[str]
) -> bool:
    if named.namespace is not None or not named.memory:
        return False
    target = row.get("target_uuid")
    if target:
        return named.memory == str(target)
    return named.memory in node_uuids


def _namespace_name_matches(
    row: Mapping[str, Any], named: EraseName, namespaces: set[str]
) -> bool:
    if named.memory is not None or not named.namespace:
        return False
    try:
        group, _scope = inventory_scope(row, namespaces)
    except ValueError:
        return False
    return named.namespace == group


def inventory_scope(
    row: Mapping[str, Any], namespaces: set[str]
) -> tuple[str | None, str | None]:
    """The namespace erase's ``(group, scope)`` from ``row["target_key"]`` and its subjects.

    The request is never consulted. An empty inventory is a memory erase. A key with the exact
    prefix gives the group, colons included; with no usable key one subject is the group.
    """
    if not namespaces:
        return None, None
    group = _keyed_group(row)
    if group is None and len(namespaces) == 1:
        group = next(iter(namespaces))
    if not group or group not in namespaces:
        raise ValueError(_INVENTORY_MISMATCH)
    others = namespaces - {group}
    if len(others) > 1:
        raise ValueError(_INVENTORY_MISMATCH)
    return group, next(iter(others), None)


def read_request(row: Mapping[str, Any], namespaces: set[str]) -> StoredRequest:
    """The trusted fields of one EXPLICIT_ERASURE row's stored request.

    Raises :class:`DamagedEraseRequestError` when the request cannot be parsed, holds a present
    key of the wrong type, or disagrees with the row's kind or namespace inventory.
    """
    request = _parse_request(row)
    _check_key_types(request)
    group, scope = _matched_scope(row, request, namespaces)
    caller = request.get("caller_namespace")
    fence = request.get("fence_uuids")
    return StoredRequest(
        group=group,
        scope=scope,
        mode=stored_mode(request),
        caller_namespace=normalize_namespace(caller) if caller is not None else None,
        fence_uuids=tuple(fence) if fence else (),
        twin_missing=bool(request.get("twin_missing", False)),
    )


def _parse_request(row: Mapping[str, Any]) -> dict[str, Any]:
    """The row's request as a JSON object, or raise for anything else."""
    raw = row.get("request_json")
    if not isinstance(raw, str) or not raw.strip():
        raise DamagedEraseRequestError
    try:
        request = json.loads(raw)
    except (ValueError, RecursionError):
        raise DamagedEraseRequestError from None
    if not isinstance(request, dict):
        raise DamagedEraseRequestError
    return request


def _check_key_types(request: Mapping[str, Any]) -> None:
    """Raise when a present request key holds a value of the wrong type."""
    for key in _TEXT_KEYS:
        value = request.get(key)
        if (
            key in request
            and value is not None
            and not (isinstance(value, str) and encodes_utf8(value))
        ):
            raise DamagedEraseRequestError
    for key in _TEXT_LIST_KEYS:
        if key in request and not _is_text_list(request[key]):
            raise DamagedEraseRequestError
    if "namespace_keys" in request:
        keys = request["namespace_keys"]
        if keys is not None and not _is_text_list(keys):
            raise DamagedEraseRequestError
    if "twin_missing" in request and not isinstance(request["twin_missing"], bool):
        raise DamagedEraseRequestError


def _is_text_list(value: object) -> bool:
    """True for a list whose every item is a non-empty string that encodes to UTF-8."""
    return isinstance(value, list) and all(encodes_utf8(item) and item for item in value)


def _matched_scope(
    row: Mapping[str, Any], request: Mapping[str, Any], namespaces: set[str]
) -> tuple[str | None, str | None]:
    """Check the request against the row's kind and inventory; return its ``(group, scope)``."""
    keyed = _keyed_group(row) is not None
    if keyed != bool(namespaces):
        raise DamagedEraseRequestError
    if not keyed:
        _check_memory_request(row, request)
        return None, None
    return _matched_namespace_scope(row, request, namespaces)


def _matched_namespace_scope(
    row: Mapping[str, Any], request: Mapping[str, Any], namespaces: set[str]
) -> tuple[str, str | None]:
    """The namespace erase's requested ``(group, scope)``, checked against the inventory."""
    if stored_mode(request) is None:
        raise DamagedEraseRequestError
    group: str | None = request.get("namespace")
    scope: str | None = request.get("scoped_namespace")
    if not group and len(namespaces) == 1:
        group = next(iter(namespaces))
    if not group or {group, scope or group} != namespaces:
        raise DamagedEraseRequestError
    try:
        expected, _ = inventory_scope(row, namespaces)
    except ValueError:
        raise DamagedEraseRequestError from None
    if expected is None or group != expected:
        raise DamagedEraseRequestError
    return group, scope


def _check_memory_request(row: Mapping[str, Any], request: Mapping[str, Any]) -> None:
    """Raise when a memory erase request names a namespace or lacks its targets."""
    namespace = request.get("namespace")
    if isinstance(namespace, str) and namespace:
        raise DamagedEraseRequestError
    targets = request.get("targets")
    if not targets:
        raise DamagedEraseRequestError
    target_uuid = row.get("target_uuid")
    if target_uuid and target_uuid not in targets:
        raise DamagedEraseRequestError


def _keyed_group(row: Mapping[str, Any]) -> str | None:
    """The group named by ``row["target_key"]``, or None when the key has no usable prefix."""
    target = row.get("target_key")
    if not isinstance(target, str) or not target.startswith(NAMESPACE_KEY_PREFIX):
        return None
    rest = target[len(NAMESPACE_KEY_PREFIX):]
    return rest or None
