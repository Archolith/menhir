"""MCP tool: list_conflicts."""

from __future__ import annotations

from menhir.domain.utils import excerpt
from menhir.mcp.formatters import (
    _coerce_conflict_members,
    _coerce_iso,
    _resolve_conflict_status_filter,
)
from menhir.mcp.tools.base import BaseJsonTool
from menhir.mcp.contracts import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal


async def list_conflicts(
    status: str = "unresolved", limit: int = 25, namespace: str = ""
) -> str:
    """List conflict groups detected by contradiction checks.

    Each group's ``status`` is derived from its members' statuses; ``mixed`` means the
    members disagree.

    Args:
        status: Filter by status ("unresolved", "resolved", "auto-resolved", "all").
        limit: Max groups to return (default: 25, max: 200).
        namespace: Optional silo to scope this operation to. Empty = every silo
            (existing behavior). A pinned client has this forced to its own silo.

    Returns:
        Grouped conflict summary with member details and a suggested resolve command.
    """

    return await ListConflictsTool().execute(
        status=status, limit=limit, namespace=namespace
    )


def _group_status(members: list[dict[str, object]], status_filter: str | None) -> str:
    """Derive a group's status from its members' non-empty ``status`` values.

    Neither backend returns a group-level ``status``, so the members are the only
    source: one distinct value is the group's status, more than one is ``mixed``, and
    none falls back to the query filter (``unknown`` when the filter is ``all``/unset).
    """
    statuses = {
        str(member.get("status") or "").strip()
        for member in members
        if str(member.get("status") or "").strip()
    }
    if len(statuses) == 1:
        return statuses.pop()
    if len(statuses) > 1:
        return "mixed"
    return status_filter or "unknown"


def _origin_note(members: list[dict[str, object]]) -> dict[str, object]:
    """How this group likely reached its status, from durable fields only.

    ``llm_confirmed`` (``pending_llm_review`` -> ``unresolved`` after the contradiction judge
    agreed) and ``promoted_bypass`` (``set_conflict`` writes ``unresolved`` directly for a PROMOTED
    member, SSOT-08, with no judge) end in the same ``conflict_status`` and no other field records
    which happened: ``confirm_pending_conflicts`` writes ``conflict_status`` only. So the origin
    is NOT recorded. What is derivable is that a group with a PROMOTED member CAN have bypassed the
    judge; a group with none cannot have used that path. Read-only; nothing is written.
    """
    promoted = any(str(m.get("scope") or "") == "PROMOTED" for m in members)
    return {
        "recorded": False,
        "promoted_bypass_possible": promoted,
        "note": (
            "origin (llm_confirmed vs promoted_bypass) is not durably recorded; "
            + (
                "a member is PROMOTED, so this group may have skipped the LLM judge."
                if promoted
                else "no member is PROMOTED (the schema backfill of a null status is the only other direct write)."
            )
        ),
    }


class ListConflictsTool(BaseJsonTool):
    name = "list_conflicts"
    # NAMESPACED, not OBJECT: this reads member `content` at READONLY tier, and before the
    # namespace argument existed it did so across every silo with no tenancy predicate at
    # all -- the same shape as CF-216. A conflict group is not an object address, so OBJECT
    # was never the right declaration for it.
    scope = ToolScope.NAMESPACED
    required_tier = "readonly"
    title = "List Conflicts"
    oauth_scopes = ("menhir:read",)
    read_only_hint = True
    destructive_hint = False
    open_world_hint = False
    description = "List conflict groups detected by contradiction checks."

    async def endpoint(
        self, status: str = "unresolved", limit: int = 25, namespace: str = ""
    ) -> str:
        try:
            backend = self.get_backend()
            _, status_filter = _resolve_conflict_status_filter(status)
        # `namespace` is forwarded only when set. An unpinned caller therefore produces a
        # byte-identical backend call to the one made before this parameter existed --
        # not merely an equivalent query. That is the stronger property, and it is what
        # keeps every pre-existing backend stub and protocol implementation valid.
            scope = {"namespace": namespace} if namespace else {}
            rows = await backend.list_conflict_groups(
                status=status_filter, limit=limit, **scope
            )
            groups: list[dict[str, object]] = []
            for row in rows:
                group_id = str(row.get("group_id") or "")
                members = _coerce_conflict_members(row)
                group_payload: dict[str, object] = {
                    "status": _group_status(members, status_filter),
                    "group_id": group_id or None,
                    "detected_at": _coerce_iso(row.get("created_at")),
                    "member_count": len(members),
                    "origin": _origin_note(members),
                    "members": [
                        {
                            "uuid": member.get("uuid"),
                            "name": member.get("name") or member.get("uuid"),
                            "status": member.get("status") or "unknown",
                            "scope": member.get("scope") or "unknown",
                            "tag": "older" if index == 0 else "newer",
                            "summary": excerpt(member.get("content"), limit=120),
                        }
                        for index, member in enumerate(members)
                    ],
                }
                if len(members) >= 2:
                    promoted_members = [
                        m for m in members if str(m.get("scope") or "") == "PROMOTED"
                    ]
                    non_promoted = [
                        m for m in members if str(m.get("scope") or "") != "PROMOTED"
                    ]
                    if len(promoted_members) >= 2 or not non_promoted:
                        group_payload["suggested_resolution"] = {
                            "tool": "resolve_conflict",
                            "group_id": group_id or None,
                            "action": "keep_both",
                        }
                    else:
                        keep_member = promoted_members[0] if promoted_members else members[0]
                        removable = [
                            m for m in non_promoted if m.get("uuid") != keep_member.get("uuid")
                        ]
                        suggestion: dict[str, object] = {
                            "tool": "resolve_conflict",
                            "group_id": group_id or None,
                            "action": "replace",
                            "keep_uuid": keep_member.get("uuid"),
                        }
                        if len(removable) == 1:
                            suggestion["remove_uuid"] = removable[0].get("uuid")
                        group_payload["suggested_resolution"] = suggestion
                groups.append(group_payload)

            return self.render_json(
                {
                    "status": str(status_filter or "all"),
                    "count": len(groups),
                    "groups": groups,
                }
            )
        except McpToolRefusal:
            raise
        except ValueError as exc:
            raise McpToolRefusal(str(exc), code="invalid_argument") from exc
