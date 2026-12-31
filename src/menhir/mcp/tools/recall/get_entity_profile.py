"""MCP tool: get_entity_profile."""

from __future__ import annotations

from typing import Any

from menhir.mcp.tools.base import BaseJsonTool
from menhir.mcp.contracts_core import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal


async def get_entity_profile(
    subject: str,
    namespace: str = "",
    changes: str = "latest",
) -> str:
    """Get what is currently known about one entity (a person, place, or thing).

    Args:
        subject: Entity name or uuid to profile.
        namespace: Optional silo to scope this operation to. Empty = default/global behavior.
        changes: "latest" (default) or "all" history per value.
    """
    return await GetEntityProfileTool().execute(
        subject=subject, namespace=namespace, changes=changes
    )


class GetEntityProfileTool(BaseJsonTool):
    name = "get_entity_profile"
    scope = ToolScope.NAMESPACED
    required_tier = "readonly"
    title = "Get Entity Profile"
    oauth_scopes = ("menhir:read",)
    read_only_hint = True
    destructive_hint = False
    open_world_hint = False
    description = (
        "Get what is currently known about one entity (a person, place, or thing): its "
        "current facts, upcoming facts (stated to start later), values with their change "
        "history, past facts, disputes and names. "
        "Computed on each call; read-only. since / changed_at / ended_at are dates a change "
        "is stated to have happened; *_said_at are only when it was mentioned; "
        "state_incomplete means retry later."
    )

    async def endpoint(
        self,
        subject: str,
        namespace: str = "",
        changes: str = "latest",
    ) -> str:
        """Computed live per call; nothing is stored and no access is updated.

        Dates: ``since`` / ``changed_at`` / ``ended_at`` are when a change is stated
        to have happened; ``*_said_at`` are only when it was mentioned. A ``subject``
        is a uuid or name; an unknown or ambiguous subject is a client error.
        ``state_incomplete`` means the entity changed under the read — retry later.
        """
        backend = self.get_backend()
        try:
            result: dict[str, Any] = await backend.get_entity_profile(
                subject=subject,
                namespace=namespace or None,
                changes=changes,
            )
        except McpToolRefusal:
            raise
        except ValueError as exc:
            raise McpToolRefusal(str(exc), code="invalid_argument") from exc
        return self.render_json(result)
