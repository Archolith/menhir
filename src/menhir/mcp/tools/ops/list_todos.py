"""MCP tool: list_todos."""

from __future__ import annotations

from menhir.core.tenancy import SHARED_READ_ONLY_MARK, read_only_for_scope
from menhir.infrastructure.todo_repository import TODO_STALE_AFTER_DAYS
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.base import BaseTextTool
from menhir.mcp.contracts import ToolScope

#: The statuses todo_repository filters on; a test pins the two sets equal.
TODO_STATUSES = ("open", "closed")
TODO_LIST_MAX = 200


async def list_todos(status: str = "open", limit: int = 25, namespace: str = "") -> str:
    """List TODO items, optionally filtered by status.

    Args:
        status: "open" (default) or "closed".
        limit: Max rows to return (default 25, max 200).
        namespace: Optional silo to scope to. Empty lists every silo. Supplying
                   one narrows to that silo plus the shared "default" bucket;
                   shared todos are marked read-only, since a scoped close,
                   resolve, reopen or supersede refuses them.

    Returns:
        Formatted list of TODOs with uuid, priority, code ref, and content.
    """
    return await ListTodosTool().execute(status=status, limit=limit, namespace=namespace)


class ListTodosTool(BaseTextTool):
    name = "list_todos"
    scope = ToolScope.NAMESPACED
    required_tier = "readonly"
    description = "List persistent TODO items filtered by status."
    title = "List TODOs"
    oauth_scopes = ("menhir:read",)
    read_only_hint = True
    destructive_hint = False
    open_world_hint = False

    async def endpoint(self, status: str = "open", limit: int = 25, namespace: str = "") -> str:
        # #670: the repository read an unknown status as "open" and clamped limit silently.
        if status not in TODO_STATUSES:
            raise McpToolRefusal(
                f"Invalid status {status!r}. Use one of: {', '.join(TODO_STATUSES)}."
            )
        applied = max(1, min(int(limit), TODO_LIST_MAX))
        backend = self.get_backend()
        rows = await backend.list_todos(
            status=status, limit=applied, namespace=namespace or None
        )

        scope = f" in {namespace}+default" if namespace else ""
        clamp = f" (limit {applied} applied; allowed 1..{TODO_LIST_MAX})" if applied != limit else ""
        lines = [f"{status} ({len(rows)}){scope}{clamp}"]
        if not rows:
            lines.append("(none)")
            return "\n".join(lines)

        truncated_any = False
        supersedes_any = False
        shared_any = False
        stale_count = sum(1 for r in rows if r.get("stale"))
        if stale_count:
            lines.append(
                f"⚠ {stale_count} todo(s) older than {TODO_STALE_AFTER_DAYS} days"
                " — consider closing or splitting"
            )

        for row in rows:
            tag = (row.get("priority") or "normal").upper()
            uuid = row.get("uuid", "?")
            ref = f"  {row['code_ref']}" if row.get("code_ref") else ""
            content = row.get("content", "")
            truncated = len(content) > 100
            snippet = (content[:100] + "...") if truncated else content
            truncated_any = truncated_any or truncated
            created = (row.get("created_at") or "")[:10]
            closed = (row.get("closed_at") or "")[:10] or "-"
            due = f" | due: {row['due_date']}" if row.get("due_date") else ""
            age = row.get("age_days")
            stale_marker = " ⚠ STALE" if row.get("stale") else ""
            age_str = f" | age: {age}d" if age is not None else ""
            # A refile carries prior context under a uuid the agent would otherwise never
            # ask for. This listing is where a todo is met, so the marker belongs here;
            # the uuids themselves come from get_todo.
            n_prior = row.get("supersedes_count") or 0
            prior = (
                f" | refile of {n_prior} earlier todo(s)" if n_prior else ""
            )
            # #941: a scoped read includes the shared default silo, but a scoped write needs
            # the todo in exactly the caller's namespace, so mark what this caller cannot change.
            shared = read_only_for_scope(row.get("namespace"), namespace)
            shared_any = shared_any or shared
            shared_marker = f" {SHARED_READ_ONLY_MARK}" if shared else ""
            lines.append(f"[{tag}] uuid={uuid}{ref} — {snippet}{stale_marker}{shared_marker}")
            lines.append(f"        created: {created} | closed: {closed}{due}{age_str}{prior}")
            supersedes_any = supersedes_any or bool(n_prior)

        if truncated_any:
            lines.append("… content above is truncated at 100 chars — get_todo(uuid) returns the full text")
        if shared_any:
            lines.append(
                f"… a todo marked {SHARED_READ_ONLY_MARK} is in the shared default namespace: "
                "this client can read it but not close, resolve, reopen or supersede it"
            )
        if supersedes_any:
            lines.append(
                "… a todo marked 'refile of' replaced earlier ones — get_todo(uuid) lists them, "
                "and they carry the prior attempt's context"
            )

        return "\n".join(lines)
