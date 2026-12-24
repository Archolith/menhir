"""List the nodes a namespace erase would remove (ADR 0028 decision 6).

Kept apart from ``namespace_erase_members`` so that module stays a leaf the deletes import:
this one imports the deletes' selections, so it must not be imported by them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.namespace_erase_members import (
    NamespaceMembers,
    build_members,
    merge_members,
    split_member_rows,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import Any

    from menhir.infrastructure.erasure_fence_attempts import FenceStore


def list_namespace_members(
    store: FenceStore,
    group_id: str,
    logical_namespace: str,
    turn_purge_members: Callable[[FenceStore, str], NamespaceMembers],
    doomed_select: Callable[[bool], str],
) -> NamespaceMembers:
    """List every node the namespace delete AND the turn purge would remove for this erase.

    Reads only. The selection text is the deletes' own (see ``namespace_erase_members``). Adds the
    watermark identity of the erased namespace and of every dependent View's namespace, and the
    two read-marker identities of every id a listed row names (its ``uuid``, or the id of a
    ``TurnEvidence|<id>`` identity, which has no uuid), whether or not those nodes exist now.
    """
    # As passed (stripped): a blank value is resolved to ``group_id`` by the backends, exactly as the
    # delete resolves it, so listing and delete send the same parameters.
    logical = str(logical_namespace).strip()
    namespace_key = normalize_namespace(logical)
    native = dialect_for(store).native
    params = {"group_id": group_id, "namespace": logical, "namespace_key": namespace_key}
    rows, namespaces = split_member_rows(
        store.execute(doomed_select(native), params=params)
    )
    delete_part = build_members(
        rows,
        namespaces,
        _marker_turn_ids(rows),
        extra_namespaces=[namespace_key, group_id],
        flag_namespaces=[namespace_key, group_id],
    )
    purge_part = turn_purge_members(store, logical)
    return merge_members(delete_part, purge_part)


def _marker_turn_ids(rows: Iterable[dict[str, Any]]) -> list[str]:
    """Ids whose read markers the delete removes: each row's uuid and any ``TurnEvidence|<id>`` id."""
    out: list[str] = []
    for row in rows:
        uuid = row.get("uuid")
        if uuid:
            out.append(str(uuid))
        identity = row.get("identity")
        if identity is not None and str(identity).startswith("TurnEvidence|"):
            out.append(str(identity).split("|", 1)[1])
    return out
