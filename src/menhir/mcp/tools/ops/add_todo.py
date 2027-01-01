"""MCP tool: add_todo."""

from __future__ import annotations

from typing import Any

from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.reminder_date import normalize_due_date
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.base import BaseTextTool
from menhir.mcp.tools.ingest.add_memory import erase_write_refusal
from menhir.mcp.contracts import ToolScope

#: The priorities todo_repository stores; a test pins the two sets equal.
TODO_PRIORITIES = ("low", "normal", "high")


def _provenance_lines(todo: dict[str, Any]) -> list[str]:
    """Name the source memory, and say so when no link to it was made (#1519)."""
    episode_uuid = todo.get("episode_uuid")
    if not episode_uuid:
        return []
    if todo.get("episode_linked", True):
        return [f"  → provenance: episode {episode_uuid}"]
    return [f"  → provenance not linked: no episode {episode_uuid} in this todo's namespace"]


def _checked_due_date(due_date: str | None) -> str | None:
    """Refuse a due date that names no day: one "next friday" failed every client's reminders (#1979)."""
    try:
        return normalize_due_date(due_date)
    except ValueError as exc:
        raise McpToolRefusal(
            f"Cannot add todo: {exc}. Nothing was stored.",
            hint="Pass the day alone, like 2027-01-05, or omit due_date for a todo with no reminder.",
        ) from exc


async def add_todo(
    text: str,
    code_ref: str | None = None,
    priority: str = "normal",
    episode_uuid: str | None = None,
    structure_project: str | None = None,
    due_date: str | None = None,
    namespace: str = "",
) -> str:
    """Create a persistent TODO item that survives across sessions.

    TODOs are stored as :Todo nodes in Neo4j — they never decay, never go
    through enrichment, and appear at the top of every hook bootstrap.

    Graph edges are created automatically:
      - REFERENCES_FILE → one structural file for each unambiguous code_ref location
      - CREATED_FROM    → episodic memory node, if episode_uuid names one in the same namespace
      - HAS_REMINDER    → TEMPORAL :Entity node (created when due_date is set)

    Args:
        text: The TODO description. Be specific and actionable.
        code_ref: Optional file path(s) and line, e.g. "src/api/routes.py:42".
        priority: "low", "normal", or "high". Default: "normal".
        episode_uuid: UUID of an episodic memory that triggered this TODO.
        due_date: Optional ISO date (YYYY-MM-DD). Creates a linked TEMPORAL
                  reminder that surfaces in hook output ±30 days around this date.
        namespace: Optional silo to scope this TODO to. Empty = the shared
                   "default" silo. A stored TODO always carries a namespace.

    Returns:
        Confirmation with the UUID and any auto-linked graph nodes.
    """
    return await AddTodoTool().execute(
        text=text, code_ref=code_ref, priority=priority, episode_uuid=episode_uuid,
        structure_project=structure_project, due_date=due_date, namespace=namespace,
    )


class AddTodoTool(BaseTextTool):
    name = "add_todo"
    scope = ToolScope.NAMESPACED
    title = "Add TODO"
    oauth_scopes = ("menhir:write",)
    read_only_hint = False
    destructive_hint = False
    open_world_hint = False
    description = "Create a persistent TODO item that survives across sessions."

    async def endpoint(
        self,
        text: str,
        code_ref: str | None = None,
        priority: str = "normal",
        episode_uuid: str | None = None,
        structure_project: str | None = None,
        due_date: str | None = None,
        namespace: str = "",
    ) -> str:
        # #670: the repository stored an unknown priority as "normal" without saying so.
        if priority not in TODO_PRIORITIES:
            raise McpToolRefusal(
                f"Cannot add todo: invalid priority {priority!r}. "
                f"Use one of: {', '.join(TODO_PRIORITIES)}."
            )
        if not text.strip():
            raise McpToolRefusal("Cannot add todo: the text is empty.")
        due_date = _checked_due_date(due_date)
        backend = self.get_backend()
        try:
            todo = await backend.create_todo(
                content=text,
                code_ref=code_ref,
                priority=priority,
                episode_uuid=episode_uuid,
                structure_project=structure_project,
                due_date=due_date,
                namespace=namespace or None,
            )
        except ErasedWriteRefusedError as exc:
            raise erase_write_refusal("Cannot add todo", exc) from exc
        uuid = todo.get("uuid", "?")
        ref = f"  {todo['code_ref']}" if todo.get("code_ref") else ""
        tag = (todo.get("priority") or "normal").upper()
        from menhir.domain.secret_scrub import ensure_scrubbed

        display_text = str(todo.get("content") or ensure_scrubbed(text) or "")
        snippet = (display_text[:80] + "...") if len(display_text) > 80 else display_text

        parts = [f"Created TODO uuid={uuid} [{tag}]{ref} — {snippet}"]

        if todo.get("linked_file_path"):
            for linked in todo.get("linked_files") or [{"path": todo["linked_file_path"]}]:
                project = linked.get("project")
                label = f"{project}/{linked['path']}" if project else linked["path"]
                parts.append(f"  → linked file: {label}")
        for location in todo.get("locations") or []:
            status = location.get("resolution_status")
            reason = location.get("unresolved_reason") or "unknown"
            declared = location.get("raw_segment") or location.get("path") or "?"
            if status == "unresolved":
                parts.append(f"  → file link unresolved for {declared}: {reason}")
            elif status == "resolved" and reason == "invalid_line_range":
                parts.append(
                    f"  → file link kept for {declared}: line numbers were invalid and ignored"
                )
        parts.extend(_provenance_lines(todo))
        if todo.get("reminder_uuid"):
            parts.append(f"  → reminder: TEMPORAL {todo['reminder_uuid']} due {due_date}")

        return "\n".join(parts)
