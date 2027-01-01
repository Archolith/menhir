"""MCP tool: delete_memory."""

from __future__ import annotations

from typing import Any

from menhir.domain.erasure import SAVED_QUERIES_UNCHECKED, own_erase_id
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.base import BaseTextTool
from menhir.mcp.contracts import ToolScope

#: Synthetic reason: the id is proven to belong to another namespace; nothing ran.
OUTSIDE_NAMESPACE = "outside_namespace"


async def delete_memory(node_uuid: str, namespace: str = "") -> str:
    """Delete a specific memory node and all its relationships.

    Args:
        node_uuid: The UUID of the memory node to delete. Get this from recall_memories results.
        namespace: Restrict the operation to a single silo. A pinned client has this forced.

    Returns:
        Confirmation or failure message.
    """

    return await DeleteMemoryTool().execute(node_uuid=node_uuid, namespace=namespace)


#: ``derived`` counts that mean the erase removed or hid something.
_CHANGED_COUNTS = (
    "entities_deleted",
    "entities_flagged",
    "edges_deleted",
    "edges_flagged",
    "conflicts_deleted",
    "merge_audits_tombstoned",
    "leftover_views_scrubbed",
    "leftover_notes_deleted",
)


def _gap_sentences(outcome: dict[str, Any]) -> list[tuple[str, str]]:
    """(reason code, sentence) for each gap the outcome's own fields prove."""
    derived = outcome.get("derived") or {}
    unaddressable = len(outcome.get("unaddressable") or [])
    unknown_provenance = int(derived.get("unknown_provenance") or 0)
    checks = (
        (
            unaddressable,
            "unaddressable_content",
            f"{unaddressable} content location(s) could not be addressed and were left "
            "untouched.",
        ),
        (
            unknown_provenance,
            "unknown_provenance",
            f"{unknown_provenance} derived fact(s) or entit(ies) have no traceable source "
            "and were left in place.",
        ),
        (
            derived.get("twin_missing"),
            "twin_missing",
            "The memory's extracted graph data could not be located (no twin link), so "
            "derived facts may remain.",
        ),
        (
            outcome.get("unaddressable_known") is False,
            "unaddressable_census_failed",
            "The stored content census failed, so completeness is unknown.",
        ),
        (
            outcome.get("wal_checkpoint_complete") is False,
            "wal_checkpoint_incomplete",
            "The telemetry database's write-ahead log could not be checkpointed, so erased "
            "bytes may remain in it until the next checkpoint.",
        ),
        (
            SAVED_QUERIES_UNCHECKED in (outcome.get("incomplete_reasons") or []),
            SAVED_QUERIES_UNCHECKED,
            "Saved search queries (the opt-in query log) could not be checked "
            "for this memory's text. They go when the namespace they were saved in is erased, or "
            "when their retention period ends.",
        ),
    )
    return [(code, sentence) for found, code, sentence in checks if found]


def _derived_changed(outcome: dict[str, Any]) -> bool:
    """Whether the erase removed or hid anything derived from the memory."""
    derived = outcome.get("derived") or {}
    return any(derived.get(key) for key in _CHANGED_COUNTS)


def _describe_incomplete(node_uuid: str, outcome: dict[str, Any]) -> str:
    """The purge ran but provably missed something; enumerate what we can prove.

    A reason code is listed only when no sentence here explains it: a late-twin follow-up merges
    its codes into the outcome without the fields the sentences are built from.
    """
    gaps = _gap_sentences(outcome)
    explained = {code for code, _ in gaps}
    details = [sentence for _, sentence in gaps]
    codes = [c for c in outcome.get("incomplete_reasons") or [] if c not in explained]
    if codes:
        details.append(f"Reasons: {', '.join(codes)}.")

    found_nothing = (
        outcome.get("graph_deleted") == 0
        and not sum((outcome.get("purged") or {}).values())
        and not _derived_changed(outcome)
    )
    if found_nothing:
        opening = (
            f"Nothing was found to erase for {node_uuid}, but completeness could not be "
            "confirmed"
        )
        return f"{opening}: {' '.join(details)}" if details else f"{opening}."
    opening = f"Erased memory {node_uuid}, but the erasure is INCOMPLETE:"
    return " ".join([opening, *(details or ["completeness could not be confirmed."])])


def _describe_erase(node_uuid: str, outcome: dict[str, Any]) -> str:
    """The honest one-line description of an erase outcome (never claims unproven success).

    Shared by delete_memory and delete_memories so a batch reports exactly as a single call does.
    """
    reason = outcome.get("reason")
    purged = sum((outcome.get("purged") or {}).values())

    if reason == "invalid_target":
        return (
            f"Refused: {node_uuid!r} is not a valid memory uuid (expected the full "
            "36-character form). Nothing was erased."
        )
    if reason == OUTSIDE_NAMESPACE:
        return (
            f"Refused: memory {node_uuid} exists but is outside namespace "
            f"{outcome.get('namespace')}."
        )
    if reason == "nothing_to_erase":
        return f"No memory found with uuid={node_uuid}, and no stored content for it."
    if reason == "graph_already_absent" and not purged:
        if _derived_changed(outcome):
            return (
                f"Memory {node_uuid} was already absent from the graph; data derived from it "
                "was removed or hidden."
            )
        return (
            f"Memory {node_uuid} was already absent from the graph, and none of its stored "
            "records still held content. Nothing was left to erase."
        )
    if reason == "graph_already_absent":
        # Not "not found": the node was gone from the graph -- which is how a merge leaves
        # the node it absorbed -- but its stored content was still there and is now erased.
        message = (
            f"Memory {node_uuid} was already absent from the graph, but {purged} stored "
            "record(s) still held its content. Those are now erased."
        )
        if _derived_changed(outcome):
            message += " Data derived from it was also removed or hidden."
        return message
    if reason == "namespace_erase_unfinished":
        # Fixed text from the coordinator, naming the unfinished erase.
        message = (outcome.get("diagnostics") or {}).get("message") or (
            "An erase of this memory's namespace is unfinished. Try again later."
        )
        return f"Erasure of {node_uuid} did NOT run (reason: {reason}). {message}"
    if reason == "residual_content_after_purge":
        return (
            f"Erasure of {node_uuid} did NOT complete: content remains after the purge and "
            "the operation is quarantined for review."
        )
    if reason == "prepare_failed":
        # The erase never started -- a lock or a paused saga refused it. Nothing was
        # touched, so say that plainly instead of implying a partial erasure.
        return (
            f"Erasure of {node_uuid} did NOT run: the operation could not be prepared "
            "(another operation holds this memory, or saga writes are paused). Nothing "
            "was erased; retry later."
        )
    if reason == "erased_incomplete" and "foreign_target" in (
        outcome.get("incomplete_reasons") or []
    ):
        # CF-326: refused before anything ran; "Erased ... INCOMPLETE" would be untrue.
        return (
            f"Refused: {node_uuid} belongs to another namespace. Nothing was erased."
        )
    if reason == "erased_incomplete":
        return _describe_incomplete(node_uuid, outcome)
    if reason == "erased":
        if int(outcome.get("graph_deleted") or 0) > 0:
            message = (
                f"Erased memory {node_uuid}: the graph node, all its relationships, and "
                f"{purged} stored record(s) of its content."
            )
        else:
            # The node itself was gone (a merge removes what it absorbs); what this erase
            # provably did is the derived work reported below. Never claim a node was erased.
            message = (
                f"Memory {node_uuid} was already absent from the graph; data derived from it "
                "was removed or hidden."
            )
        derived = outcome.get("derived") or {}
        entities_deleted = int(derived.get("entities_deleted") or 0)
        edges_deleted = int(derived.get("edges_deleted") or 0)
        entities_flagged = int(derived.get("entities_flagged") or 0)
        edges_flagged = int(derived.get("edges_flagged") or 0)
        merge_audits_tombstoned = int(derived.get("merge_audits_tombstoned") or 0)
        conflicts_deleted = int(derived.get("conflicts_deleted") or 0)
        if (
            entities_deleted
            + edges_deleted
            + entities_flagged
            + edges_flagged
            + merge_audits_tombstoned
            + conflicts_deleted
        ) > 0:
            message += (
                f" Derived data: {entities_deleted} entit(ies) and {edges_deleted} fact(s) "
                f"removed; {entities_flagged + edges_flagged} shared item(s) hidden pending "
                f"re-derivation; {merge_audits_tombstoned} merge(s) made non-reversible."
            )
            if conflicts_deleted:
                message += f" {conflicts_deleted} fact-conflict record(s) quoting it removed."
        unaddressable = outcome.get("unaddressable") or []
        if unaddressable:
            # Never let an erasure claim a completeness it does not have.
            message += (
                f" NOTE: {len(unaddressable)} content location(s) could not be addressed and "
                "were left untouched."
            )
        if outcome.get("wal_checkpoint_complete") is False:
            message += (
                " NOTE: erased bytes may remain in the telemetry database's write-ahead log "
                "until the next checkpoint."
            )
        return message
    # Unknown reason. An outcome we do not recognise is exactly the case where a
    # cheerful default message would be a lie, so never claim success.
    return (
        f"Erasure of {node_uuid} returned an unexpected result ({reason!r}); it may not "
        "have completed. Check get_memory_stats or the operator logs."
    )


#: Outcomes whose reply names the sources Menhir will never read claims from again.
_REREAD_REPLY_REASONS = ("erased", "graph_already_absent", "erased_incomplete")
#: At most this many blocked source ids are listed in a reply.
_REREAD_ID_LIMIT = 10


def _reread_sentence(outcome: dict[str, Any]) -> str:
    """The reply sentence naming the sources this erase blocked from being read again."""
    derived = outcome.get("derived") or {}
    sources = [str(u) for u in derived.get("reread_blocked_sources") or [] if u]
    if not sources:
        return ""
    listed = ", ".join(sources[:_REREAD_ID_LIMIT])
    more = len(sources) - _REREAD_ID_LIMIT
    suffix = f" and {more} more" if more > 0 else ""
    return (
        f" Menhir will not read claims from {len(sources)} source message(s) again. "
        "The message text is still stored; to remove it, erase the message as well: "
        f"{listed}{suffix}."
    )


def describe_erase(
    node_uuid: str, outcome: dict[str, Any], *, include_id: bool = True
) -> str:
    """``_describe_erase`` plus this erase's own op id, when it has one and ``include_id``.

    The batch carries the id in its own field and passes ``include_id=False`` so the text does
    not repeat it.
    """
    message = _describe_erase(node_uuid, outcome)
    op_id = own_erase_id(outcome)
    if include_id and op_id is not None:
        message += f" Erase id: {op_id}."
    if outcome.get("reason") in _REREAD_REPLY_REASONS:
        message += _reread_sentence(outcome)
    return message


def erase_failure_code(outcome: dict[str, Any]) -> str | None:
    """The error code for an erase outcome that is a refusal or a failure, None for a success.

    ``erased``, ``graph_already_absent`` and ``nothing_to_erase`` are successes. Used at the
    delete_memory call site; describe_erase itself stays a pure describer (delete_memories
    reports these per id).
    """
    reason = outcome.get("reason")
    if reason in ("erased", "graph_already_absent", "nothing_to_erase"):
        return None
    if reason == "invalid_target":
        return "invalid_argument"
    if reason == OUTSIDE_NAMESPACE:
        return "outside_namespace"
    if reason == "erased_incomplete" and "foreign_target" in (
        outcome.get("incomplete_reasons") or []
    ):
        return "outside_namespace"
    if reason == "namespace_erase_unfinished":
        return "erase_refused"
    return "write_failed"


class DeleteMemoryTool(BaseTextTool):
    name = "delete_memory"
    scope = ToolScope.NAMESPACED
    required_tier = "operator"
    title = "Delete Memory"
    oauth_scopes = ("menhir:admin",)
    read_only_hint = False
    destructive_hint = True
    open_world_hint = False
    description = "Delete a specific memory node and all its relationships."

    async def endpoint(self, node_uuid: str, namespace: str = "") -> str:
        """Delete a specific memory node and all its relationships.

        Args:
            node_uuid: The UUID of the memory node to delete. Get this from recall_memories results.
            namespace: Restrict the operation to a single silo. A pinned client has this forced.

        Returns:
            Confirmation or failure message.
        """
        from menhir.domain.erase_target import INVALID_TARGET, normalize_erase_target

        target = normalize_erase_target(node_uuid)
        if target is None:
            raise McpToolRefusal(
                describe_erase(node_uuid, {"reason": INVALID_TARGET}), code="invalid_argument"
            )
        backend = self.get_backend()
        # Ownership guard. Without the `namespace` parameter above, the pin cannot reach
        # this tool at all: _apply_pinned_namespace injects only into endpoints whose
        # signature names it, so a pinned client could erase any uuid it had learned.
        #
        # Two lookups, not one, and the second is the point. Refusing whenever the node is
        # not found IN this namespace would also refuse when it is not in the graph AT ALL
        # -- and that is a supported erasure path, not an error: `graph_already_absent` is
        # how a merge leaves the node it absorbed, whose stored content must still be
        # erasable. So absent-from-graph proceeds, and only a node that demonstrably
        # belongs to another silo is refused.
        ns = namespace.strip() or None
        if ns is not None and await backend.fetch_memory_by_uuid(target, namespace=ns) is None:
            if await backend.fetch_memory_by_uuid(target) is not None:
                raise McpToolRefusal(
                    describe_erase(target, {"reason": OUTSIDE_NAMESPACE, "namespace": ns}),
                    code="outside_namespace",
                )
        outcome = dict(await backend.erase_memory(target, namespace=ns) or {})
        message = describe_erase(target, outcome)
        code = erase_failure_code(outcome)
        if code is not None:
            raise McpToolRefusal(message, code=code)
        return message
