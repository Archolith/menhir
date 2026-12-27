"""MCP tool: read_flagged_memories."""

from __future__ import annotations

from menhir.domain.structural_memory import is_structural_memory_row
from menhir.mcp.formatters import (
    _flagged_pin_counts,
    _flagged_pin_item,
    _normalize_reader_id,
    _workspace_pin_fields,
    session_start_warning_lines,
)
from menhir.mcp.lifecycle import _remember_flagged_bootstrap_read, bootstrap_selection_key
from menhir.mcp.tools.base import BaseJsonTool
from menhir.mcp.contracts import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal


async def read_flagged_memories(
    reader_id: str = "default", limit: int = 10, workspace: str = "", namespace: str = ""
) -> str:
    """Read flagged memories for startup bootstrap.

    Bots should call this first before requesting broader context.

    Args:
        reader_id: Stable bot/client identifier used for bootstrap gating.
        limit: Max flagged memories to return (default: 10, max: 50).
        workspace: Registered workspace key. Empty selects general pins only.
        namespace: Restrict the read to a single namespace. A pinned client has
            it forced.

    Returns:
        Flagged memory list and bootstrap state for the reader.
    """

    return await ReadFlaggedMemoriesTool().execute(
        reader_id=reader_id, limit=limit, workspace=workspace, namespace=namespace
    )


class ReadFlaggedMemoriesTool(BaseJsonTool):
    name = "read_flagged_memories"
    scope = ToolScope.NAMESPACED
    required_tier = "readonly"
    title = "Read Flagged Memories"
    oauth_scopes = ("menhir:read",)
    # Not purely read-only: this endpoint records a process-local bootstrap receipt
    # (_remember_flagged_bootstrap_read) that gates recall_context_memories.
    read_only_hint = False
    destructive_hint = False
    open_world_hint = False
    description = "Read flagged memories for startup bootstrap."

    async def endpoint(
        self,
        reader_id: str = "default",
        limit: int = 10,
        workspace: str = "",
        namespace: str = "",
    ) -> str:
        """Read flagged memories for startup bootstrap.

        Bots should call this first before requesting broader context.

        Args:
            limit: Max pins to return (default 10, max 50). flagged_total counts
                matching pins and truncated reports whether any were omitted.
            namespace: Restrict the read to a single namespace. A pinned client
                has it forced.

        Pin text is returned up to 1,000 characters. summary_truncated marks
        any shortened text. Pins are ordered by pin_priority (higher first),
        then this workspace's pins before general ones, then recency. Each item
        carries pin_scope and pin_priority. With a workspace, workspace_pin_count
        counts that workspace's own pins (null if it could not be counted), and
        workspace_notice explains a count of zero.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise McpToolRefusal("limit must be an integer from 1 to 50")
        normalized_reader_id = _normalize_reader_id(reader_id)
        # CF-238: normalized once here so the record side and `recall_context_memories`
        # derive the receipt key from byte-identical values.
        ws = workspace.strip() or None
        ns = namespace.strip() or None
        selection_key = bootstrap_selection_key(ws)
        backend = self.get_backend()
        rows = await backend.fetch_flagged_memories(
            limit=limit, workspace=ws, namespace=ns
        )
        rows = [row for row in rows if not is_structural_memory_row(row)]
        flagged_version = await backend.fetch_flagged_memory_bootstrap_version(
            workspace=ws, namespace=ns
        )
        # CF-238: the receipt is keyed on the RAW workspace and the namespace, separately.
        # `recall_context_memories` must build its key from the same two values.
        _remember_flagged_bootstrap_read(
            normalized_reader_id, flagged_version, workspace=ws, namespace=ns
        )
        workspace_fields = await _workspace_pin_fields(
            backend, selection_key, workspace=ws, namespace=ns
        )
        operator_warnings = await session_start_warning_lines(backend)
        return self.render_recall_json(
            {
                "reader_id": normalized_reader_id,
                "bootstrap_selection": selection_key,
                "bootstrap_ready": True,
                "flagged_version": flagged_version,
                **_flagged_pin_counts(flagged_version, selection_key, len(rows)),
                **workspace_fields,
                "items": [_flagged_pin_item(row) for row in rows],
                **({"operator_warnings": operator_warnings} if operator_warnings else {}),
            }
        )
