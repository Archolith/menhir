"""MCP tool: review_merge."""

from __future__ import annotations

from typing import Any

from menhir.core.backend_protocol import MemoryBackend
from menhir.mcp.contracts import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.base import BaseTextTool

_DECISIONS = ("approve", "keep_separate", "clear")
_UNMERGE_HINT = (
    "A merge can be undone with scripts/unmerge.py (list reversible merges, then reverse one "
    "by op id)."
)


async def review_merge(
    keep_uuid: str, merge_uuid: str, decision: str, namespace: str = ""
) -> str:
    """Answer an identity proposal: approve a merge, keep the pair apart, or clear a decision.

    Menhir records when two people may be the same entity. ``keep_uuid`` is the person to keep
    (the survivor); ``merge_uuid`` is the one absorbed into it. Find proposals with review_inbox
    ("Possible duplicate people").

    Args:
        keep_uuid: The uuid of the person to keep.
        merge_uuid: The uuid of the person to absorb (merge into ``keep_uuid``).
        decision: "approve" (merge), "keep_separate" (never merge this pair) or "clear"
            (remove a stored keep-separate decision so the pair is proposed again).
        namespace: Optional silo; a pair outside it is refused.

    Returns:
        What happened. An approved merge reports its operation id, which scripts/unmerge.py
        can reverse.
    """
    return await ReviewMergeTool().execute(
        keep_uuid=keep_uuid, merge_uuid=merge_uuid, decision=decision, namespace=namespace
    )


def _pair_label(keep_uuid: str, merge_uuid: str) -> str:
    return f"keep={keep_uuid} merge={merge_uuid}"


def _merged_message(keep_uuid: str, merge_uuid: str, status: dict[str, Any]) -> str:
    """The report for an approved merge: the op id (when there is one) and the unmerge hint."""
    pair = _pair_label(keep_uuid, merge_uuid)
    op_id = str(status.get("op_id") or "")
    if not op_id:
        return f"Merged {pair}. {_UNMERGE_HINT}"
    return f"Merged {pair} as operation {op_id}. {_UNMERGE_HINT}"


def _kept_separate_message(keep_uuid: str, merge_uuid: str, status: dict[str, Any]) -> str:
    """The report for a recorded keep_separate, noting any in-flight or already-merged op."""
    pair = _pair_label(keep_uuid, merge_uuid)
    parts = [f"Recorded keep_separate for {pair}."]
    in_flight = str(status.get("in_flight_op_id") or "")
    if in_flight:
        parts.append(
            f"A merge of this pair is in flight (op {in_flight}) and may still complete "
            "and the kept-separate decision does not undo it."
        )
    already = str(status.get("already_merged_op_id") or "")
    if already:
        parts.append(f"This pair is already merged (op {already}).")
    parts.append(_UNMERGE_HINT)
    return " ".join(parts)


def _cleared_message(keep_uuid: str, merge_uuid: str, status: dict[str, Any]) -> str:
    """The report for a cleared decision, distinguishing "nothing stored" from "removed"."""
    pair = _pair_label(keep_uuid, merge_uuid)
    if status.get("removed") is False:
        return (
            f"No stored decision for {pair}; the pair will be proposed again if it is still a "
            "candidate."
        )
    return f"Cleared the stored decision for {pair}; the pair will be proposed again."


def _refusal(decision: str, status: dict[str, Any]) -> McpToolRefusal:
    """Map a service refusal status onto its stable-coded refusal.

    The service returns ``{"status": "refused", "reason": ...}`` with uuids and codes only, so
    nothing here can echo stored text. Each reason keeps its own code so a caller can branch.
    """
    reason = str(status.get("reason") or "refused")
    keep_uuid = str(status.get("keep_uuid") or "")
    merge_uuid = str(status.get("merge_uuid") or "")
    pair = _pair_label(keep_uuid, merge_uuid)
    if reason == "invalid_decision":
        return McpToolRefusal(
            f"Invalid decision {decision!r}: use 'approve', 'keep_separate' or 'clear'.",
            code="invalid_argument",
        )
    if reason == "no_proposal":
        return McpToolRefusal(
            f"No open merge proposal for {pair}; approve answers a proposal that exists right "
            "now. Use keep_separate to record a decision, or review_inbox to list proposals.",
            code="no_proposal",
        )
    if reason == "not_found":
        return McpToolRefusal(
            f"No mergeable person pair for {pair} in this namespace; both must be visible "
            "person entities in one silo.",
            code="not_found",
        )
    detail = status.get("diagnostics")
    suffix = f" ({detail})" if detail else ""
    return McpToolRefusal(f"Refused {pair}: {reason}{suffix}.", code=reason)


class ReviewMergeTool(BaseTextTool):
    name = "review_merge"
    scope = ToolScope.NAMESPACED
    required_tier = "operator"
    title = "Review Merge"
    oauth_scopes = ("menhir:admin",)
    read_only_hint = False
    destructive_hint = True
    open_world_hint = False
    description = (
        "Approve (merge) or keep separate a proposed identity pair, or clear a stored "
        "keep-separate decision. Operator tier."
    )

    async def endpoint(
        self, keep_uuid: str, merge_uuid: str, decision: str, namespace: str = ""
    ) -> str:
        """Answer one identity proposal for ``(keep_uuid, merge_uuid)``.

        Args:
            keep_uuid: The uuid of the person to keep.
            merge_uuid: The uuid of the person to absorb.
            decision: "approve", "keep_separate" or "clear".
            namespace: Restrict the operation to a single silo. A pinned client has this forced;
                the parameter existing is what makes that possible.
        """
        choice = (decision or "").strip().lower()
        if choice not in _DECISIONS:
            raise McpToolRefusal(
                f"Invalid decision {decision!r}: use 'approve', 'keep_separate' or 'clear'."
            )
        keep = (keep_uuid or "").strip()
        merge = (merge_uuid or "").strip()
        if not keep or not merge:
            raise McpToolRefusal("Both keep_uuid and merge_uuid are required.")
        if keep == merge:
            raise McpToolRefusal("keep_uuid and merge_uuid must be different people.")
        backend = self.get_backend()
        ns = (namespace or "").strip() or None
        result = await self._decide(backend, keep, merge, choice, ns)
        return _report(choice, keep, merge, result)

    async def _decide(
        self,
        backend: MemoryBackend,
        keep_uuid: str,
        merge_uuid: str,
        decision: str,
        namespace: str | None,
    ) -> dict[str, Any]:
        """Call the backend op with the namespace only when scoped, like the candidate ops."""
        kwargs: dict[str, Any] = {"decision": decision}
        if namespace:
            kwargs["namespace"] = namespace
        result = await backend.decide_merge_proposal(keep_uuid, merge_uuid, **kwargs)
        return result if isinstance(result, dict) else {"status": "refused", "reason": "refused"}


def _report(
    decision: str, keep_uuid: str, merge_uuid: str, status: dict[str, Any]
) -> str:
    """Turn the service status into the operator-facing text, or raise its coded refusal."""
    kind = status.get("status")
    if kind == "merged":
        return _merged_message(keep_uuid, merge_uuid, status)
    if kind == "kept_separate":
        return _kept_separate_message(keep_uuid, merge_uuid, status)
    if kind == "cleared":
        return _cleared_message(keep_uuid, merge_uuid, status)
    raise _refusal(decision, status)
