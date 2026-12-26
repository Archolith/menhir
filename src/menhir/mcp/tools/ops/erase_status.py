"""MCP tool: erase_status -- read one erase's recorded progress by its op_id (operator)."""

from __future__ import annotations

from menhir.mcp.contracts import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.base import BaseJsonTool

_OP_ID_REQUIRED = (
    "op_id is required, so there is nothing to look up. Nothing was changed. "
    "The op_id is in the erase reply."
)
_NOT_FOUND = (
    "No erase with that op_id is visible to this client. Nothing was changed. "
    "Check the op_id in the erase reply."
)


async def erase_status(op_id: str, namespace: str = "") -> str:
    """Report one erase's recorded progress and outcome, read-only.

    Args:
        op_id: The erase id its reply gave. Required; blank is refused.
        namespace: Restrict visibility to this namespace. Empty means any namespace (not the
            default silo); a pinned client has this forced.

    Returns:
        JSON with ``found`` and ``erase``: {op_id, target, status
        (finished|closed_unfinished|unfinished|needs_operator|not_started|unknown), result,
        result_recorded, started_at, finished_at, next_retry_at, next_step}.
    """
    return await EraseStatusTool().execute(op_id=op_id, namespace=namespace)


class EraseStatusTool(BaseJsonTool):
    name = "erase_status"
    scope = ToolScope.NAMESPACED
    required_tier = "operator"
    title = "Erase Status"
    oauth_scopes = ("menhir:admin",)
    read_only_hint = True
    destructive_hint = False
    open_world_hint = False
    description = "Check what happened to an erase, using the op_id its reply gave."

    async def endpoint(self, op_id: str, namespace: str = "") -> str:
        """Read one erase's journaled progress and outcome.

        Read-only: reports what the journal records and changes nothing.

        Args:
            op_id: The erase id its reply gave. Required; blank is refused.
            namespace: Restrict visibility to this namespace. Empty means any namespace (it does
                NOT mean the default silo); a pinned client has this forced.

        Returns:
            JSON with ``found`` and ``erase``: {op_id, target, status
            (finished|closed_unfinished|unfinished|needs_operator|not_started|unknown), result,
            result_recorded, started_at, finished_at, next_retry_at, next_step}.
        """
        if not (op_id or "").strip():
            raise McpToolRefusal(_OP_ID_REQUIRED, code="invalid_argument")
        result = await self.get_backend().erase_status(op_id, namespace=namespace)
        if not result.get("found"):
            raise McpToolRefusal(_NOT_FOUND, code="not_found")
        return self.render_json(result)
