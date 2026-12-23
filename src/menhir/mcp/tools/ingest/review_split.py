"""MCP tool: review_split."""

from __future__ import annotations

from typing import Any

from menhir.core.backend_protocol import MemoryBackend
from menhir.mcp.contracts import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.base import BaseTextTool

_DECISIONS = ("same_person", "clear")


async def review_split(
    entity_uuid: str, conflict_key: str, decision: str, namespace: str = ""
) -> str:
    """Answer a split suggestion: record that the entity is one person, or clear that record.

    Menhir lists a person as a possible split when their evidence conflicts. ``entity_uuid`` is
    the person the suggestion is about and ``conflict_key`` names the conflict. Find suggestions
    with review_inbox. This tool cannot split an entity yet.

    Args:
        entity_uuid: The uuid of the person the suggestion is about.
        conflict_key: The conflict key of the suggestion.
        decision: "same_person" (the entity is one person, so the suggestion stops being listed)
            or "clear" (remove a stored same_person record so the suggestion is listed again).
        namespace: Optional silo; an entity outside it is refused.

    Returns:
        What happened. Nothing is split: same_person only records a decision.
    """
    return await ReviewSplitTool().execute(
        entity_uuid=entity_uuid,
        conflict_key=conflict_key,
        decision=decision,
        namespace=namespace,
    )


def _suggestion_label(entity_uuid: str, conflict_key: str) -> str:
    return f"entity={entity_uuid} conflict={conflict_key}"


def _recorded_message(entity_uuid: str, conflict_key: str) -> str:
    """The report for a recorded same_person, saying plainly that nothing was split."""
    return (
        f"Recorded that {entity_uuid} is one person for {conflict_key}; this suggestion will no "
        "longer be listed. Nothing was split."
    )


def _cleared_message(
    entity_uuid: str, conflict_key: str, status: dict[str, Any]
) -> str:
    """The report for a cleared record, distinguishing "nothing stored" from "removed"."""
    label = _suggestion_label(entity_uuid, conflict_key)
    if status.get("removed") is False:
        return (
            f"No stored same_person record for {label}; the suggestion will be listed again if "
            "the conflict is still present."
        )
    return f"Cleared the stored same_person record for {label}; the suggestion will be listed again."


def _refusal(decision: str, status: dict[str, Any]) -> McpToolRefusal:
    """Map a service refusal status onto its stable-coded refusal.

    The service returns ``{"status": "refused", "reason": ...}`` with uuids and codes only, so
    nothing here can echo stored text. Each reason keeps its own code so a caller can branch.
    """
    reason = str(status.get("reason") or "refused")
    entity_uuid = str(status.get("entity_uuid") or "")
    conflict_key = str(status.get("conflict_key") or "")
    label = _suggestion_label(entity_uuid, conflict_key)
    if reason == "invalid_decision":
        return McpToolRefusal(
            f"Invalid decision {decision!r}: use 'same_person' or 'clear'.",
            code="invalid_argument",
        )
    if reason == "no_suggestion":
        return McpToolRefusal(
            f"No current split suggestion for {label}; same_person answers a suggestion that "
            "exists right now. Use clear to remove a stored record, or review_inbox to list "
            "suggestions.",
            code="no_suggestion",
        )
    if reason == "not_found":
        return McpToolRefusal(
            f"No visible person entity for {label} in this namespace; the entity must be a "
            "visible person in one silo.",
            code="not_found",
        )
    detail = status.get("diagnostics")
    suffix = f" ({detail})" if detail else ""
    return McpToolRefusal(f"Refused {label}: {reason}{suffix}.", code=reason)


class ReviewSplitTool(BaseTextTool):
    name = "review_split"
    scope = ToolScope.NAMESPACED
    required_tier = "operator"
    title = "Review Split"
    oauth_scopes = ("menhir:admin",)
    read_only_hint = False
    destructive_hint = False
    open_world_hint = False
    description = (
        "Answer a suggestion that one person may really be two: same_person records that the "
        "entity is one person (the suggestion stops being listed); clear removes that record. "
        "It cannot split an entity yet. Operator tier."
    )

    async def endpoint(
        self, entity_uuid: str, conflict_key: str, decision: str, namespace: str = ""
    ) -> str:
        """Answer one split suggestion for ``(entity_uuid, conflict_key)``.

        Args:
            entity_uuid: The uuid of the person the suggestion is about.
            conflict_key: The conflict key of the suggestion.
            decision: "same_person" or "clear".
            namespace: Restrict the operation to a single silo. A pinned client has this forced;
                the parameter existing is what makes that possible.
        """
        choice = (decision or "").strip().lower()
        if choice not in _DECISIONS:
            raise McpToolRefusal(
                f"Invalid decision {decision!r}: use 'same_person' or 'clear'."
            )
        entity = (entity_uuid or "").strip()
        key = (conflict_key or "").strip()
        if not entity or not key:
            raise McpToolRefusal("Both entity_uuid and conflict_key are required.")
        backend = self.get_backend()
        ns = (namespace or "").strip() or None
        result = await self._decide(backend, entity, key, choice, ns)
        return _report(choice, entity, key, result)

    async def _decide(
        self,
        backend: MemoryBackend,
        entity_uuid: str,
        conflict_key: str,
        decision: str,
        namespace: str | None,
    ) -> dict[str, Any]:
        """Call the backend op with the namespace only when scoped, like the candidate ops."""
        kwargs: dict[str, Any] = {"decision": decision}
        if namespace:
            kwargs["namespace"] = namespace
        result = await backend.decide_split_suggestion(
            entity_uuid, conflict_key, **kwargs
        )
        return (
            result
            if isinstance(result, dict)
            else {"status": "refused", "reason": "refused"}
        )


def _report(
    decision: str, entity_uuid: str, conflict_key: str, status: dict[str, Any]
) -> str:
    kind = status.get("status")
    if kind == "recorded":
        return _recorded_message(entity_uuid, conflict_key)
    if kind == "cleared":
        return _cleared_message(entity_uuid, conflict_key, status)
    raise _refusal(decision, status)
