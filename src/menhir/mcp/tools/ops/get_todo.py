"""MCP tool: get_todo."""

from __future__ import annotations

from menhir.core.tenancy import SHARED_READ_ONLY_MARK, read_only_for_scope
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.base import BaseTextTool
from menhir.mcp.contracts import ToolScope
from menhir.mcp.withheld import withheld_fields


async def get_todo(uuid: str, namespace: str = "") -> str:
    """Read one TODO in full, including content list_todos truncates.

    Args:
        uuid: The UUID of the TODO (from add_todo or list_todos output).
        namespace: Optional silo to enforce. Empty looks up by uuid alone; the
                   TODO's namespace is reported either way.

    Returns:
        The complete TODO record with its linked file, episode, and entities.
    """
    return await GetTodoTool().execute(uuid=uuid, namespace=namespace)


class GetTodoTool(BaseTextTool):
    name = "get_todo"
    scope = ToolScope.NAMESPACED
    required_tier = "readonly"
    title = "Get TODO"
    oauth_scopes = ("menhir:read",)
    read_only_hint = True
    destructive_hint = False
    open_world_hint = False
    description = "Read one TODO in full, including content that list_todos truncates."

    async def endpoint(self, uuid: str, namespace: str = "") -> str:
        backend = self.get_backend()
        row = await backend.get_todo(uuid, namespace=namespace or None)
        if not row:
            scope = f" in namespace {namespace}" if namespace else ""
            raise McpToolRefusal(f"TODO {uuid} not found{scope}", code="not_found")

        tag = (row.get("priority") or "normal").upper()
        lines = [f"[{tag}] uuid={row.get('uuid', uuid)}  status={row.get('status', '?')}"]
        if row.get("namespace"):
            # #941: shown under a scoped read, but not this caller's to change.
            read_only = (
                f" {SHARED_READ_ONLY_MARK}" if read_only_for_scope(row["namespace"], namespace)
                else ""
            )
            lines.append(f"namespace: {row['namespace']}{read_only}")

        created = (row.get("created_at") or "")[:10]
        closed = (row.get("closed_at") or "")[:10] or "-"
        age = row.get("age_days")
        age_str = f" | age: {age}d" if age is not None else ""
        stale_marker = " | STALE" if row.get("stale") else ""
        lines.append(f"created: {created} | closed: {closed}{age_str}{stale_marker}")

        if row.get("withheld"):
            lines.append(withheld_fields(row["withheld"])["withheld_message"])
            return "\n".join(lines)

        if row.get("due_date"):
            lines.append(f"due: {row['due_date']}")
        if row.get("source"):
            lines.append(f"source: {row['source']}")
        if row.get("code_ref"):
            lines.append(f"code_ref: {row['code_ref']}")
        linked_files = row.get("linked_files") or []
        if not linked_files and row.get("linked_file_path"):
            linked_files = [{
                "structure_path": row["linked_file_path"],
                "structure_project": row.get("linked_file_project"),
            }]
        for linked in linked_files:
            project = linked.get("structure_project")
            suffix = f" ({project})" if project else ""
            lines.append(f"linked file: {linked.get('structure_path')}{suffix}")
        if row.get("episode_uuid"):
            lines.append(f"created from episode: {row['episode_uuid']}")
        locations = row.get("locations") or []
        for loc in locations:
            if loc.get("resolution_status") != "resolved":
                lines.append(f"location: (unresolved: {loc.get('unresolved_reason')})")
                continue
            where = f"{loc.get('project')}:{loc.get('path')}" if loc.get("project") else loc.get("path")
            span = ""
            if loc.get("line_start"):
                span = f":{loc['line_start']}"
                if loc.get("line_end"):
                    span += f"-{loc['line_end']}"
            sym = f" ({loc['symbol']})" if loc.get("symbol") else ""
            lines.append(f"location: {where}{span}{sym}")
            if loc.get("unresolved_reason") == "invalid_line_range":
                lines.append("  ^ NOTE: file reference kept; line numbers were invalid and ignored.")

        for link in row.get("inbound_links") or []:
            name = link.get("memory_name") or link.get("memory_uuid", "?")
            lines.append(f"{str(link.get('relation', '')).lower()}: {name}")

        # Refile lineage. Rendered here because this is the ONLY agent-facing reader of
        # the SUPERSEDED_BY edge: the repository attaches the block, and without these
        # lines every MCP client gets a todo with no successor and writes the lineage as
        # prose again -- which is the whole thing supersede_todo exists to stop.
        supersession = row.get("supersession") or {}
        successors = supersession.get("superseded_by") or []
        for successor in successors:
            lines.append(f"superseded by: {successor}")
        if len(successors) > 1:
            lines.append(
                "  ^ WARNING: more than one successor. Concurrent supersessions can "
                "produce this; the lineage is ambiguous until one edge is removed."
            )
        for predecessor in supersession.get("supersedes") or []:
            lines.append(f"supersedes: {predecessor}")

        lines.append("")
        lines.append(row.get("content") or "(no content)")
        return "\n".join(lines)
