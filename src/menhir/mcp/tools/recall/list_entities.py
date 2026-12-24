"""MCP tool: list_entities."""

from __future__ import annotations

from typing import Any

from menhir.mcp.tools.base import BaseJsonTool
from menhir.mcp.contracts_core import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal


async def list_entities(
    namespace: str = "",
    kind: str = "",
    limit: int = 50,
    cursor: str = "",
) -> str:
    """List the entities Menhir knows about in one namespace (a person, place, or thing).

    Args:
        namespace: Optional silo to scope this operation to. Empty = default/global behavior.
        kind: Optional entity kind to filter on (e.g. "Person"); empty = all kinds.
        limit: Page size, 1..200 (default 50).
        cursor: Opaque cursor from a previous page's ``next_cursor``; empty = first page.
    """
    return await ListEntitiesTool().execute(
        namespace=namespace, kind=kind, limit=limit, cursor=cursor
    )


class ListEntitiesTool(BaseJsonTool):
    name = "list_entities"
    scope = ToolScope.NAMESPACED
    required_tier = "readonly"
    title = "List Entities"
    oauth_scopes = ("menhir:read",)
    read_only_hint = True
    destructive_hint = False
    open_world_hint = False
    description = (
        "List the ordinary entities Menhir knows about in one namespace, optionally of one kind, "
        "in name order. Returns each entity's uuid, name, entity_kind, is_self, mention_count and "
        "last_seen, plus next_cursor (pass it back as cursor for the next page; absent on the last "
        "page). Read-only; use get_entity_profile for one entity's full profile."
    )

    async def endpoint(
        self,
        namespace: str = "",
        kind: str = "",
        limit: int = 50,
        cursor: str = "",
    ) -> str:
        """Read-only listing; nothing is stored and no access is updated.

        ``kind`` names one ``entity_kinds`` kind (else a client error); an omitted ``kind``
        lists every kind, including untyped entities. ``next_cursor`` is the opaque token for
        the next page, or absent at the end.
        """
        backend = self.get_backend()
        try:
            result: dict[str, Any] = await backend.list_entities(
                namespace=namespace or None,
                kind=kind or None,
                limit=limit,
                cursor=cursor or None,
            )
        except McpToolRefusal:
            raise
        except ValueError as exc:
            raise McpToolRefusal(str(exc), code="invalid_argument") from exc
        return self.render_json(result)
