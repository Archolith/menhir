"""MCP tool: review_split."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from menhir.core.backend_protocol import MemoryBackend
from menhir.mcp.contracts import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.base import BaseTextTool

_DECISIONS = ("same_person", "clear", "split", "undo")


async def review_split(
    entity_uuid: str = "",
    conflict_key: str = "",
    decision: str = "",
    namespace: str = "",
    episode_uuids: list[str] | None = None,
    new_name: str = "",
    op_id: str = "",
    execute: bool = False,
) -> str:
    """Answer a split suggestion, split an entity into two people, or undo a split.

    Menhir lists a person as a possible split when their evidence conflicts. ``review_inbox``
    shows suggestions. ``same_person`` records that the entity is one person, ``clear`` removes
    that record, ``split`` moves the picked episodes' mentions, facts and claims to a new person,
    and ``undo`` reverses a committed split. Split and undo preview unless ``execute`` is exactly
    true.

    Args:
        entity_uuid: The uuid of the person the suggestion or split is about.
        conflict_key: The conflict key of the suggestion (same_person and clear).
        decision: "same_person", "clear", "split" or "undo".
        namespace: Optional silo; an entity outside it is refused.
        episode_uuids: For split, the mentions that belong to the new person.
        new_name: For split, the new person's name.
        op_id: For undo, the split operation to reverse. Without it, entity_uuid lists that
            entity's standing splits through the refusal op_id_required.
        execute: Preview only unless exactly true (default false).

    Returns:
        What happened: a preview, the counts that moved, or a coded refusal.
    """
    return await ReviewSplitTool().execute(
        entity_uuid=entity_uuid,
        conflict_key=conflict_key,
        decision=decision,
        namespace=namespace,
        episode_uuids=episode_uuids,
        new_name=new_name,
        op_id=op_id,
        execute=execute,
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


def _clean(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _given(value: object) -> bool:
    """Whether an argument counts as supplied; execute is handled separately (only True)."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, frozenset)):
        return bool(value)
    return True


def _refuse_foreign_suggestion(
    choice: str,
    episode_uuids: object,
    new_name: object,
    op_id: str,
    execute: object,
) -> None:
    """Refuse arguments that do not belong to same_person or clear, naming the argument."""
    allowed = "same_person" if choice == "same_person" else "clear"
    if _given(episode_uuids):
        raise McpToolRefusal(
            f"episode_uuids does not belong to decision={allowed}; it is only for decision=split.",
            code="invalid_argument",
        )
    if _given(new_name):
        raise McpToolRefusal(
            f"new_name does not belong to decision={allowed}; it is only for decision=split.",
            code="invalid_argument",
        )
    if op_id:
        raise McpToolRefusal(
            f"op_id does not belong to decision={allowed}; it is only for decision=undo.",
            code="invalid_argument",
        )
    if execute is True:
        raise McpToolRefusal(
            f"execute does not belong to decision={allowed}; it is only for decision=split or "
            "undo.",
            code="invalid_argument",
        )


def _refuse_foreign_split(conflict_key: str, op_id: str) -> None:
    if conflict_key:
        raise McpToolRefusal(
            "conflict_key does not belong to decision=split; it is only for decision=same_person "
            "or clear.",
            code="invalid_argument",
        )
    if op_id:
        raise McpToolRefusal(
            "op_id does not belong to decision=split; it is only for decision=undo.",
            code="invalid_argument",
        )


def _refuse_foreign_undo(
    conflict_key: str, episode_uuids: object, new_name: object
) -> None:
    if conflict_key:
        raise McpToolRefusal(
            "conflict_key does not belong to decision=undo; it is only for decision=same_person "
            "or clear.",
            code="invalid_argument",
        )
    if _given(episode_uuids):
        raise McpToolRefusal(
            "episode_uuids does not belong to decision=undo; it is only for decision=split.",
            code="invalid_argument",
        )
    if _given(new_name):
        raise McpToolRefusal(
            "new_name does not belong to decision=undo; it is only for decision=split.",
            code="invalid_argument",
        )


#: One plain sentence per refusal code carried by the split coordinator and its domain.
_SENTENCES = {
    "not_found": "No visible entity for that split request in this namespace",
    "not_eligible": "That entity cannot be split under the merge rules",
    "invalid_name": "The new name is not valid for a split",
    "no_episodes": "Pick at least one episode to move to the new person",
    "episode_not_linked": "Some picked episodes are not mentioned by this entity",
    "all_episodes": "Pick some but not all of the entity's episodes",
    "too_many": "Too many episodes or facts were picked for one split",
    "embedding_unavailable": "The new name could not be embedded, so nothing was split",
    "changed": "The graph changed while this split operation was being processed",
    "undo_blocked": (
        "The split cannot be undone because the new person gained something the split did not "
        "put there"
    ),
    "ban_not_recorded": (
        "The keep-separate decision for the split pair could not be recorded, so nothing was "
        "split"
    ),
    "PREPARE_FAILED": (
        "The split operation could not be prepared in the journal, so nothing was changed"
    ),
    "already_undone": "This split was already undone",
    "not_committed": "This split is not committed, so it cannot be undone",
    "invalid_snapshot": "The split snapshot could not be read, so nothing was changed",
    "MERGE_SNAPSHOT_TOO_LARGE": "The split snapshot is too large to store, so nothing was changed",
    "unmerge_in_progress": (
        "An unresolved unmerge touches the facts of this split, so nothing was changed"
    ),
    "op_id_required": "op_id is required to undo a split",
    "invalid_argument": "The request arguments are not valid for this decision",
}
_UUID_KEYS = (
    "uuid", "entity_uuid", "original_uuid", "new_uuid", "split_op_id", "op_id", "unmerge_op_id",
)
_UUID_LIST_KEYS = ("episode_uuids", "moved_fact_uuids", "undo_op_ids")
_COUNT_KEYS = ("count", "limit", "length", "mentions_moved", "facts_moved", "episodes")
_CODE_KEYS = ("reason", "state", "classification", "fence_reason")


def _name_hit(value: str, forbidden: str) -> bool:
    return bool(forbidden) and (forbidden in value or value in forbidden)


def _safe_code(value: object, forbidden: str) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 64
        and value.isascii()
        and value.replace("_", "").replace("-", "").isalnum()
        and not _name_hit(value, forbidden)
    )


def _uuid_list(value: object, forbidden: str) -> str:
    if not isinstance(value, (list, tuple)):
        return ""
    items = [
        str(item)
        for item in value
        if isinstance(item, (str, int)) and not isinstance(item, bool) and str(item)
    ]
    items = [item for item in items if not _name_hit(item, forbidden)]
    if not items:
        return ""
    shown = items[:10]
    more = len(items) - len(shown)
    listed = ", ".join(shown)
    return f"{listed} (+{more} more)" if more else listed


def _split_text(split: Mapping[str, object], forbidden: str) -> str:
    op_id = str(split.get("op_id") or "")
    if not op_id or _name_hit(op_id, forbidden):
        return ""
    parts = [op_id]
    new_uuid = str(split.get("new_uuid") or "")
    if new_uuid and not _name_hit(new_uuid, forbidden):
        parts.append(f"new={new_uuid}")
    state = split.get("state")
    if _safe_code(state, forbidden):
        parts.append(f"state={state}")
    return " ".join(parts)


def _blocker_text(blocker: object, forbidden: str) -> str:
    if not isinstance(blocker, Mapping):
        return ""
    reason = blocker.get("reason")
    reason_text = str(reason) if _safe_code(reason, forbidden) else "blocked"
    uuids = _uuid_list(blocker.get("uuids"), forbidden)
    return f"{reason_text} ({uuids})" if uuids else reason_text


def _uuid_clauses(details: Mapping[str, object], forbidden: str) -> list[str]:
    clauses: list[str] = []
    for key in _UUID_KEYS:
        value = details.get(key)
        if isinstance(value, str) and value and not _name_hit(value, forbidden):
            clauses.append(f"{key}={value}")
    for key in _UUID_LIST_KEYS:
        listed = _uuid_list(details.get(key), forbidden)
        if listed:
            clauses.append(f"{key}={listed}")
    return clauses


def _count_clauses(details: Mapping[str, object]) -> list[str]:
    clauses: list[str] = []
    for key in _COUNT_KEYS:
        value = details.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            clauses.append(f"{key}={value}")
    return clauses


def _code_clauses(details: Mapping[str, object], forbidden: str) -> list[str]:
    clauses: list[str] = []
    for key in _CODE_KEYS:
        value = details.get(key)
        if _safe_code(value, forbidden):
            clauses.append(f"{key}={value}")
    return clauses


def _blocker_clause(details: Mapping[str, object], forbidden: str) -> str:
    blockers = details.get("blockers")
    if not isinstance(blockers, (list, tuple)):
        return ""
    rendered = [text for item in blockers if (text := _blocker_text(item, forbidden))]
    return "blockers=" + "; ".join(rendered) if rendered else ""


def _standing_splits_clause(details: Mapping[str, object], forbidden: str) -> str:
    splits = details.get("splits")
    rendered = [
        text
        for item in (splits if isinstance(splits, (list, tuple)) else [])
        if isinstance(item, Mapping) and (text := _split_text(item, forbidden))
    ]
    return "standing splits: " + (", ".join(rendered) if rendered else "none")


def _detail_clause(reason: str, details: Mapping[str, object], forbidden: str) -> str:
    """Safe detail clauses: uuids, codes and counts only; never the new name or stored text."""
    clauses = _uuid_clauses(details, forbidden)
    clauses += _count_clauses(details)
    clauses += _code_clauses(details, forbidden)
    blocker = _blocker_clause(details, forbidden)
    if blocker:
        clauses.append(blocker)
    if reason == "op_id_required":
        clauses.append(_standing_splits_clause(details, forbidden))
    return ("; " + "; ".join(clauses)) if clauses else ""


def _split_refusal(status: Mapping[str, Any], forbidden: str = "") -> McpToolRefusal:
    """One plain sentence for a known code; an unknown code still carries its code."""
    reason = str(status.get("reason") or "refused")
    sentence = _SENTENCES.get(reason)
    if sentence is None:
        return McpToolRefusal(f"Refused with code {reason}.", code=reason)
    details = status.get("details")
    detail_map = details if isinstance(details, Mapping) else {}
    clause = _detail_clause(reason, detail_map, forbidden)
    return McpToolRefusal(f"{sentence}{clause}.", code=reason)


def _counts_map(result: Mapping[str, Any]) -> Mapping[str, Any]:
    counts = result.get("counts")
    return counts if isinstance(counts, Mapping) else {}


def _metric(
    result: Mapping[str, Any],
    counts: Mapping[str, Any],
    keys: tuple[str, ...],
    list_key: str | None = None,
) -> int:
    for container in (counts, result):
        for key in keys:
            value = container.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    if list_key:
        items = result.get(list_key)
        if isinstance(items, (list, tuple)):
            return len(items)
    return 0


def _uuids(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [
        str(item)
        for item in value
        if isinstance(item, (str, int)) and not isinstance(item, bool) and str(item)
    ]


def _stay_line(label: str, count: int, uuids: list[str]) -> str:
    total = max(count, len(uuids))
    shown = uuids[:10]
    more = max(0, total - len(shown))
    listed = ", ".join(shown) if shown else "none"
    suffix = f" (+{more} more)" if more else ""
    return f"{label}: {total} ({listed}){suffix}"


def _scalar_warning(result: Mapping[str, Any]) -> str:
    if str(result.get("scalar_state") or "") != "pending":
        return ""
    return (
        "Scalar state is pending: claims are still being moved; the scheduled consolidation "
        "pass finishes it."
    )


def _split_preview_message(result: Mapping[str, Any], entity_uuid: str) -> str:
    counts = _counts_map(result)
    original = str(result.get("original_uuid") or entity_uuid)
    mentions = _metric(result, counts, ("mentions_moved",))
    facts = _metric(result, counts, ("moved_facts", "facts_moved"), "moved_fact_uuids")
    claims = _metric(result, counts, ("assertions_moving",), "moved_source_keys")
    both_facts = _uuids(result.get("facts_citing_both"))
    unsourced_facts = _uuids(result.get("facts_without_source"))
    both_claims = _uuids(result.get("assertions_citing_both"))
    unsourced_claims = _uuids(result.get("assertions_without_source"))
    lines = [
        "Preview only; nothing was changed.",
        f"Original: {original}",
        f"Would move: {mentions} mentions, {facts} facts, {claims} claims.",
        _stay_line(
            "Facts that STAY on the original because they cite both sides",
            _metric(result, counts, ("facts_citing_both",), "facts_citing_both"),
            both_facts,
        ),
        _stay_line(
            "Facts that STAY on the original because they have no source",
            _metric(result, counts, ("facts_without_source",), "facts_without_source"),
            unsourced_facts,
        ),
        _stay_line(
            "Claims that STAY on the original because they cite both sides",
            _metric(result, counts, ("assertions_citing_both",), "assertions_citing_both"),
            both_claims,
        ),
        _stay_line(
            "Claims that STAY on the original because they have no source",
            _metric(result, counts, ("assertions_without_source",), "assertions_without_source"),
            unsourced_claims,
        ),
        (
            "Call review_split with execute=true and the same entity_uuid, episode_uuids and "
            "new_name to split."
        ),
    ]
    return "\n".join(lines)


def _split_success_message(result: Mapping[str, Any], entity_uuid: str) -> str:
    counts = _counts_map(result)
    original = str(result.get("original_uuid") or entity_uuid)
    new_uuid = str(result.get("new_uuid") or "")
    op_id = str(result.get("op_id") or "")
    lines = [
        f"Split complete: original={original} new={new_uuid} op_id={op_id}.",
        (
            f"Moved: {_metric(result, counts, ('mentions_moved',))} mentions, "
            f"{_metric(result, counts, ('facts_moved', 'moved_facts'), 'moved_fact_uuids')} facts, "
            f"{_metric(result, counts, ('assertions_moving',), 'moved_source_keys')} claims, "
            f"{_metric(result, counts, ('retention_copied',))} retention copies."
        ),
        "The original's summary was NOT rewritten and may still describe both people.",
        "This pair will not be merged automatically again.",
        f"To reverse it, undo with decision=undo op_id={op_id}.",
    ]
    warning = _scalar_warning(result)
    if warning:
        lines.append(warning)
    return "\n".join(lines)


def _split_report(result: Mapping[str, Any], entity_uuid: str, new_name: str) -> str:
    kind = result.get("status")
    if kind == "preview":
        return _split_preview_message(result, entity_uuid)
    if kind == "split":
        return _split_success_message(result, entity_uuid)
    forbidden = new_name.strip() if isinstance(new_name, str) else ""
    raise _split_refusal(result, forbidden)


def _undo_preview_message(result: Mapping[str, Any], op_id: str) -> str:
    counts = _counts_map(result)
    split_id = str(result.get("split_op_id") or op_id)
    original = str(result.get("original_uuid") or "")
    new_uuid = str(result.get("new_uuid") or "")
    lines = [
        "Preview only; nothing was changed.",
        f"Undo of split {split_id}: original={original} new={new_uuid}.",
        (
            f"Would move back: {_metric(result, counts, ('mentions_moved',))} mentions, "
            f"{_metric(result, counts, ('facts_moved',))} facts, "
            f"{_metric(result, counts, ('assertion_links_removed',))} claims, "
            f"{_metric(result, counts, ('retention_removed',))} retention sources."
        ),
        f"Call review_split with decision=undo, op_id={split_id} and execute=true to undo.",
    ]
    return "\n".join(lines)


def _undo_success_message(result: Mapping[str, Any], op_id: str) -> str:
    counts = _counts_map(result)
    undo_id = str(result.get("op_id") or "")
    split_id = str(result.get("split_op_id") or op_id)
    head = f"Undid split {split_id}"
    if undo_id:
        head += f" as undo op {undo_id}"
    lines = [
        f"{head}.",
        (
            f"Moved back: {_metric(result, counts, ('mentions_moved',))} mentions, "
            f"{_metric(result, counts, ('facts_moved',))} facts, "
            f"{_metric(result, counts, ('assertion_links_removed',))} claims, "
            f"{_metric(result, counts, ('retention_removed',))} retention sources."
        ),
    ]
    warning = _scalar_warning(result)
    if warning:
        lines.append(warning)
    return "\n".join(lines)


def _undo_report(result: Mapping[str, Any], op_id: str) -> str:
    kind = result.get("status")
    if kind == "preview":
        return _undo_preview_message(result, op_id)
    if kind == "undone":
        return _undo_success_message(result, op_id)
    raise _split_refusal(result)


class ReviewSplitTool(BaseTextTool):
    name = "review_split"
    scope = ToolScope.NAMESPACED
    required_tier = "operator"
    title = "Review Split"
    oauth_scopes = ("menhir:admin",)
    read_only_hint = False
    destructive_hint = True
    open_world_hint = False
    description = (
        "Answer a split suggestion: same_person records that the entity is one person, clear "
        "removes that record, split previews or splits the entity into two people, and undo "
        "previews or reverses a committed split. Previews unless execute=true. Operator tier."
    )

    async def endpoint(
        self,
        entity_uuid: str = "",
        conflict_key: str = "",
        decision: str = "",
        namespace: str = "",
        episode_uuids: list[str] | None = None,
        new_name: str = "",
        op_id: str = "",
        execute: bool = False,
    ) -> str:
        """Act on one split suggestion or split operation.

        Args:
            entity_uuid: The uuid of the person the suggestion or split is about.
            conflict_key: The conflict key (same_person and clear).
            decision: "same_person", "clear", "split" or "undo".
            namespace: Restrict the operation to a single silo. A pinned client has this forced;
                the parameter existing is what makes that possible.
            episode_uuids: For split, the mentions that belong to the new person.
            new_name: For split, the new person's name.
            op_id: For undo, the split operation to reverse.
            execute: Preview only unless exactly true (default false).
        """
        choice = (decision or "").strip().lower()
        if choice not in _DECISIONS:
            raise McpToolRefusal(
                f"Invalid decision {decision!r}: use 'same_person', 'clear', 'split' or 'undo'."
            )
        entity = _clean(entity_uuid)
        key = _clean(conflict_key)
        op = _clean(op_id)
        if choice in ("same_person", "clear"):
            _refuse_foreign_suggestion(choice, episode_uuids, new_name, op, execute)
            if not entity or not key:
                raise McpToolRefusal("Both entity_uuid and conflict_key are required.")
            backend = self.get_backend()
            ns = _clean(namespace) or None
            result = await self._decide(backend, entity, key, choice, ns)
            return _report(choice, entity, key, result)
        if choice == "split":
            _refuse_foreign_split(key, op)
            name = new_name if isinstance(new_name, str) else ""
            if not entity:
                raise McpToolRefusal("entity_uuid is required for decision=split.")
            if episode_uuids is not None and not isinstance(episode_uuids, (list, tuple)):
                raise McpToolRefusal(
                    "episode_uuids must be a list of episode uuids for decision=split."
                )
            episodes = list(episode_uuids) if episode_uuids is not None else []
            if not episodes:
                raise McpToolRefusal("episode_uuids is required for decision=split.")
            if not name.strip():
                raise McpToolRefusal("new_name is required for decision=split.")
            backend = self.get_backend()
            ns = _clean(namespace) or None
            result = await self._split(backend, entity, episodes, name, ns, execute)
            return _split_report(result, entity, name)
        _refuse_foreign_undo(key, episode_uuids, new_name)
        if not op and not entity:
            raise McpToolRefusal("op_id or entity_uuid is required for decision=undo.")
        backend = self.get_backend()
        ns = _clean(namespace) or None
        result = await self._undo(backend, op, entity, ns, execute)
        return _undo_report(result, op)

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

    async def _split(
        self,
        backend: MemoryBackend,
        entity_uuid: str,
        episode_uuids: list[str],
        new_name: str,
        namespace: str | None,
        execute: object,
    ) -> dict[str, Any]:
        """Call the split op; execute is passed as a real bool and namespace only when set."""
        kwargs: dict[str, Any] = {
            "episode_uuids": episode_uuids,
            "new_name": new_name,
            "execute": execute is True,
        }
        if namespace:
            kwargs["namespace"] = namespace
        result = await backend.request_entity_split(entity_uuid, **kwargs)
        return (
            result
            if isinstance(result, dict)
            else {"status": "refused", "reason": "refused"}
        )

    async def _undo(
        self,
        backend: MemoryBackend,
        split_op_id: str,
        entity_uuid: str,
        namespace: str | None,
        execute: object,
    ) -> dict[str, Any]:
        """Call the undo op; namespace and entity_uuid only when set, execute as a real bool."""
        kwargs: dict[str, Any] = {"execute": execute is True}
        if entity_uuid:
            kwargs["entity_uuid"] = entity_uuid
        if namespace:
            kwargs["namespace"] = namespace
        result = await backend.request_entity_split_undo(split_op_id, **kwargs)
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
