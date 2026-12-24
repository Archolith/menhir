"""Operator entity-split requests over the journaled split coordinator.

The coordinator owns the graph saga; this service scrubs the requested name,
runs blocking coordinator and journal work through the injected ``off_loop``,
and requires a real embedding before a split executes.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from menhir.domain.entity_split import SplitRefused, normalize_split_name
from menhir.domain.namespace import normalize_namespace
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.services.name_embedding import embed_entity_name
from menhir.services.split_coordinator import SplitCoordinator

logger = logging.getLogger(__name__)

EMBEDDING_UNAVAILABLE = "embedding_unavailable"
INVALID_ARGUMENT = "invalid_argument"
OP_ID_REQUIRED = "op_id_required"
NOT_FOUND = "not_found"


def _refused(reason: str, details: dict[str, object] | None = None) -> dict[str, object]:
    """A refusal carrying only codes, uuids and counts."""
    return {"status": "refused", "reason": reason, "details": dict(details or {})}


def _scrub_name(new_name: object) -> object:
    """Strip and secret-scrub a string name before it leaves this boundary."""
    if not isinstance(new_name, str):
        return new_name
    return str(ensure_scrubbed(new_name.strip()) or "")


async def request_split(
    coordinator: SplitCoordinator,
    graphiti_client: object,
    *,
    entity_uuid: str,
    episode_uuids: object,
    new_name: object,
    namespace: str | None,
    execute: object,
    off_loop: Callable[..., Awaitable[Any]],
) -> dict[str, object]:
    """Preview or execute a split; only an exact ``execute=True`` may write."""
    scrubbed = _scrub_name(new_name)
    preview = await off_loop(
        coordinator.split_node,
        entity_uuid,
        episode_uuids=episode_uuids,
        new_name=scrubbed,
        namespace=namespace,
        execute=False,
    )
    if execute is not True or preview.get("status") != "preview":
        return preview
    # The coordinator stores the normalized name; embed exactly that text.
    try:
        embed_text = normalize_split_name(scrubbed)
    except SplitRefused as exc:
        return _refused(exc.code, exc.details)
    embedding = await embed_entity_name(graphiti_client, embed_text, label=str(entity_uuid))
    if embedding is None:
        return _refused(EMBEDDING_UNAVAILABLE)
    return await off_loop(
        coordinator.split_node,
        entity_uuid,
        episode_uuids=episode_uuids,
        new_name=scrubbed,
        name_embedding=embedding,
        namespace=namespace,
        execute=True,
    )


def _standing_splits(
    journal: GraphOperationsJournal, entity_uuid: str, namespace: str | None
) -> list[dict[str, str]]:
    """Safe descriptors of an entity's standing splits, optionally silo-filtered."""
    wanted = normalize_namespace(namespace) if namespace is not None else None
    splits: list[dict[str, str]] = []
    for row in journal.standing_split_rows([entity_uuid]):
        raw = row.get("request_json")
        try:
            request = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
        except (TypeError, ValueError):
            continue
        if not isinstance(request, dict):
            continue
        if wanted is not None and normalize_namespace(request.get("namespace")) != wanted:
            continue
        splits.append(
            {
                "op_id": str(row.get("op_id") or ""),
                "new_uuid": str(request.get("new_uuid") or ""),
                "state": str(row.get("state") or ""),
            }
        )
    return splits


def request_undo(
    coordinator: SplitCoordinator,
    journal: GraphOperationsJournal,
    *,
    split_op_id: str | None,
    entity_uuid: str | None,
    namespace: str | None,
    execute: object,
) -> dict[str, object]:
    """Undo by split op id, or name the entity's standing splits when it was lost."""
    op_id = split_op_id.strip() if isinstance(split_op_id, str) else ""
    if op_id:
        return coordinator.undo_split(op_id, namespace=namespace, execute=execute is True)
    entity = entity_uuid.strip() if isinstance(entity_uuid, str) else ""
    if not entity:
        return _refused(INVALID_ARGUMENT)
    splits = _standing_splits(journal, entity, namespace)
    if not splits:
        return _refused(NOT_FOUND)
    return _refused(OP_ID_REQUIRED, {"splits": splits})
