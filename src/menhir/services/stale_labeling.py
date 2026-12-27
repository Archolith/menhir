"""Pure helper for labeling recall items with stale-anchor metadata.

Hook Center integration: enriches recall result items by matching against
stale-anchored memory rows from the graph adapter. Label-only — does not
filter, delete, expire, or down-rank recall output.
"""

from __future__ import annotations

from typing import Any

STALE_REASON = "file_changed_after_anchor"
STALE_ACTION = "verify_current_file_before_relying"
STALE_ADVISORY = (
    "This memory is anchored to a file that changed after anchoring. "
    "Inspect the current file before relying on it. "
    "If outdated, update or supersede the memory."
)
STALE_ACTION_OUTDATED = "do_not_rely_update_or_supersede"
STALE_ADVISORY_OUTDATED = (
    "This memory was verified against the current file and appears outdated. "
    "Do not rely on it as current truth. "
    "Update or supersede it."
)
STALE_ADVISORY_STILL_VALID = (
    "This memory is stale because its anchored file changed, but it was later "
    "verified against the current file. Use it with normal caution; inspect "
    "the file again if the answer is high-impact."
)
ALLOWED_VERIFICATION_OUTCOMES = (
    "still_valid",
    "outdated",
    "needs_review",
    "superseded",
)


def label_stale_anchors(
    items: list[dict[str, Any]],
    stale_anchors: list[dict[str, Any]],
) -> None:
    """Enrich each recall item with stale-anchor metadata, in place.

    Parameters
    ----------
    items:
        Recall output items as dicts. Each dict MUST contain a key that
        identifies the memory (preferred: ``uuid``). Modified in place.
    stale_anchors:
        Rows returned by ``stale_anchored_memories()``. Each must contain
        ``memory_uuid``. Optional enrichment fields: ``dirty_at``,
        ``anchored_at``, ``path``. Newest ``dirty_at`` first: a memory with
        several changed files is labeled with the first row.

    Matching is by ``memory_uuid`` ↔ ``uuid`` (preferred) or by
    ``name`` (fallback when uuid keys are absent).  No fuzzy or LLM matching.

    Items with a match get:
        ``stale_anchor=true, stale_reason="file_changed_after_anchor",
        dirty_at=…, anchored_at=…, path=…``

    Items without a match get:
        ``stale_anchor=false``

    No item is removed, no score/rank is changed, no graph writes occur.
    """
    if not items or not stale_anchors:
        _assign_default(items)
        return

    stale_by_uuid: dict[str, dict[str, Any]] = {}
    stale_by_name: dict[str, dict[str, Any]] = {}
    for sa in stale_anchors:
        uid = sa.get("memory_uuid")
        if uid:
            stale_by_uuid.setdefault(str(uid), sa)
        name = sa.get("name")
        if name:
            stale_by_name.setdefault(str(name), sa)

    for item in items:
        matched = None
        uid = item.get("uuid")
        if uid:
            matched = stale_by_uuid.get(uid)
        else:
            name = item.get("name")
            if name and name in stale_by_name:
                matched = stale_by_name[name]
        if matched is not None:
            item["stale_anchor"] = True
            item["stale_reason"] = STALE_REASON
            _set_changed_file(item, matched)
        else:
            item["stale_anchor"] = False


def _set_changed_file(item: dict[str, Any], row: dict[str, Any]) -> None:
    """Copy the changed file's fields from a stale-anchor row onto *item*."""
    for field in ("dirty_at", "anchored_at", "path"):
        item[field] = row.get(field)


#: Which changed file to show for a memory that has several: lower comes first. Every other
#: outcome, and a file nobody has checked, sits between these two.
_OUTCOME_PRIORITY = {"outdated": 0, "still_valid": 2}


def newest_row_per_file(stale_anchors: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Group rows (newest first) by memory, keeping the newest row for each path.

    Receipts are keyed by memory and path, so two projects with the same path share one receipt;
    it must be newer than the later change to count.
    """
    by_memory: dict[str, dict[str, dict[str, Any]]] = {}
    for row in stale_anchors:
        paths = by_memory.setdefault(str(row.get("memory_uuid") or ""), {})
        paths.setdefault(str(row.get("path") or ""), row)
    return {uuid: list(paths.values()) for uuid, paths in by_memory.items()}


def with_verification(
    info: dict[str, Any],
    rows: list[dict[str, Any]],
    verifications: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Return *info* describing the changed file that most needs attention, with its receipt.

    A file checked and found outdated comes first, then the newest file not confirmed as still
    valid. ``still_valid`` is shown only when every changed file of the memory has that receipt:
    otherwise one checked file would hide another that nobody has looked at.
    """
    def receipt(row: dict[str, Any]) -> dict[str, Any]:
        return verifications.get((str(row.get("memory_uuid") or ""), str(row.get("path") or ""))) or {}

    row = min(rows, key=lambda r: _OUTCOME_PRIORITY.get(str(receipt(r).get("outcome")), 1))
    updated = dict(info)
    _set_changed_file(updated, row)
    found = receipt(row)
    if found:
        updated["stale_verification"] = {
            field: found.get(field) for field in ("outcome", "verified_at", "verified_by", "basis")
        }
    return updated


def _assign_default(items: list[dict[str, Any]]) -> None:
    """Set ``stale_anchor=false`` on every item when there is nothing to match."""
    for item in items:
        item["stale_anchor"] = False
