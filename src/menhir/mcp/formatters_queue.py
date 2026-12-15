"""Queue/conflict filter resolution helpers.

Part of menhir.mcp.formatters; re-exported by that facade.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID
from menhir.domain.models import ProcessingState
from menhir.mcp.formatters_core import _parse_graph_datetime

def _require_episode_uuid(episode_uuid: str) -> str:
    candidate = (episode_uuid or "").strip()
    try:
        return str(UUID(candidate))
    except ValueError as exc:
        raise ValueError(f"Invalid episode UUID: {episode_uuid}") from exc


def _resolve_queue_state_filter(state: str) -> tuple[str, list[str] | None]:
    normalized = (state or "active").strip().lower()

    def _state_name(value: object) -> str:
        raw = getattr(value, "value", value)
        if isinstance(raw, str):
            return raw
        return str(raw)

    if normalized in {"active", "queued"}:
        return "ACTIVE", [
            _state_name(ProcessingState.PENDING),
            _state_name(ProcessingState.ENRICHING),
        ]
    if normalized == "all":
        return "ALL", None

    single_state_map = {
        "pending": _state_name(ProcessingState.PENDING),
        "enriching": _state_name(ProcessingState.ENRICHING),
        "ready": _state_name(ProcessingState.READY),
        "failed": _state_name(ProcessingState.FAILED),
    }
    mapped = single_state_map.get(normalized)
    if mapped is None:
        raise ValueError("Invalid state. Use: active, all, pending, enriching, ready, failed.")
    return mapped, [mapped]


def _resolve_conflict_status_filter(status: str) -> tuple[str, str | None]:
    normalized = (status or "unresolved").strip().lower()
    if normalized == "all":
        return "ALL", None
    allowed = {"unresolved", "resolved", "auto-resolved"}
    if normalized not in allowed:
        raise ValueError("Invalid status. Use: unresolved, resolved, auto-resolved, all.")
    return normalized.upper(), normalized


def _node_sort_key(member: dict[str, object]) -> tuple[int, datetime | str]:
    node_created = _parse_graph_datetime(member.get("node_created_at"))
    if node_created is None:
        return (1, str(member.get("uuid") or ""))
    return (0, node_created)


def _coerce_conflict_members(row: dict[str, object]) -> list[dict[str, object]]:
    members_raw = row.get("members")
    members = [dict(member) for member in members_raw] if isinstance(members_raw, list) else []
    members.sort(key=_node_sort_key)
    return members


def _count_unresolved_members(row: dict[str, object] | None) -> int:
    if row is None:
        return 0
    members = _coerce_conflict_members(row)
    return sum(1 for member in members if str(member.get("status") or "") == "unresolved")
