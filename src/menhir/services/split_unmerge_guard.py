"""Split/unmerge cross-guards (Unit 4a): pure journal reads, no graph access.

A committed merge M of A into P can only be unmerged exactly while the graph still matches what
the merge wrote. An ENTITY_SPLIT S moves facts away from an entity; if S is still STANDING the
unmerge's restore plan would recreate a fact the split moved, creating a duplicate. The rules here
refuse that before any graph write:

* **G1 Survivor rule** -- a standing split of P not proven older than M (both a smaller
  ``created_at`` AND a smaller rowid on S's journal row) refuses.
* **G2 Fact rule** -- a standing split of A, or of one of M's facts' recorded peers, whose moved
  facts include one of M's facts refuses. No time comparison: the split's location is the evidence.
* **G3 In-flight rule** -- an unresolved (PREPARED or NEEDS_REVIEW) ENTITY_SPLIT or
  ENTITY_SPLIT_UNDO whose moved facts include any of M's facts refuses.
* **G4** is provided by :func:`find_unmerge_blocking_split` for the split/undo side (wired in 4b):
  an unresolved ENTITY_UNMERGE whose request ``fact_uuids`` include a split's moved fact.
* **G5** -- an unparseable ``request_json`` on a row a rule must inspect is a conflict, naming the
  op id (fail closed).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from menhir.infrastructure.graph_operations import GraphOperationsJournal

#: Shared refusal code for both unmerge coordinators.
SPLIT_SINCE_MERGE = "SPLIT_SINCE_MERGE"

_RULE_SURVIVOR_SPLIT = "survivor_split"
_RULE_FACT_MOVED = "fact_moved"
_RULE_SPLIT_IN_FLIGHT = "split_in_flight"
_RULE_UNREADABLE_SPLIT = "unreadable_split"


@dataclass(frozen=True)
class SplitBlock:
    """The standing/in-flight split that blocks an unmerge, and which rule refused."""

    split_op_id: str
    original_uuid: str
    rule: str


def _parse_request(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """The row's request_json as a dict, or None when it cannot be parsed (fail closed)."""
    raw = row.get("request_json")
    if not isinstance(raw, (str, bytes, bytearray)):
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _moved_fact_uuids(request: Mapping[str, Any]) -> set[str] | None:
    """The request's moved_fact_uuids as a set; None when missing or malformed (fail closed)."""
    moved = request.get("moved_fact_uuids")
    if not isinstance(moved, list) or not all(isinstance(item, str) for item in moved):
        return None
    return set(moved)


def split_block_message(block: SplitBlock) -> str:
    """A plain refusal sentence: undo the blocking split first, naming its op id."""
    target = block.original_uuid or "an entity"
    return (
        f"cannot unmerge: split operation {block.split_op_id} on {target} ({block.rule}) "
        "stands in the way; undo the split first"
    )


def _standing_split_block(
    journal: GraphOperationsJournal,
    *,
    survivor: str,
    absorbed: str,
    fact_uuids: set[str],
    facts_by_peer: Mapping[str, set[str]],
    merge_op_id: str | None,
    own: str | None,
) -> SplitBlock | None:
    """The standing split of P or A (or a fact peer) that blocks (G1/G2), or None."""
    candidates = [survivor, absorbed, *facts_by_peer]
    for row in journal.standing_split_rows(candidates):
        op_id = str(row["op_id"])
        if own is not None and op_id == own:
            continue
        original = str(row.get("original_uuid") or "")
        survivor_rule = original == survivor
        fact_rule = bool(fact_uuids) and (
            original == absorbed or original in facts_by_peer
        )
        if not survivor_rule and not fact_rule:
            continue
        block = _standing_row_block(
            journal,
            row,
            op_id=op_id,
            original=original,
            absorbed=absorbed,
            survivor_rule=survivor_rule,
            fact_rule=fact_rule,
            merge_op_id=merge_op_id,
            fact_uuids=fact_uuids,
            facts_by_peer=facts_by_peer,
        )
        if block is not None:
            return block
    return None


def _standing_row_block(
    journal: GraphOperationsJournal,
    row: Mapping[str, Any],
    *,
    op_id: str,
    original: str,
    absorbed: str,
    survivor_rule: bool,
    fact_rule: bool,
    merge_op_id: str | None,
    fact_uuids: set[str],
    facts_by_peer: Mapping[str, set[str]],
) -> SplitBlock | None:
    """The refusal one relevant standing split row justifies (G5, G1, G2), or None."""
    request = _parse_request(row)
    moved = _moved_fact_uuids(request) if request is not None else None
    if request is None or moved is None:
        return SplitBlock(op_id, original, _RULE_UNREADABLE_SPLIT)
    if survivor_rule and (
        merge_op_id is None or not journal.row_is_older(op_id, str(merge_op_id))
    ):
        return SplitBlock(op_id, original, _RULE_SURVIVOR_SPLIT)
    if fact_rule:
        relevant = fact_uuids if original == absorbed else facts_by_peer[original]
        if moved & relevant:
            return SplitBlock(op_id, original, _RULE_FACT_MOVED)
    return None


def _inflight_split_block(
    journal: GraphOperationsJournal, *, fact_uuids: set[str], own: str | None
) -> SplitBlock | None:
    """The unresolved split/undo moving one of the facts that blocks (G3), or None."""
    for row in journal.unresolved_requests(["ENTITY_SPLIT", "ENTITY_SPLIT_UNDO"]):
        op_id = str(row.get("op_id") or "")
        if own is not None and op_id == own:
            continue
        request = _parse_request(row)
        if request is None:
            return SplitBlock(op_id, "", _RULE_UNREADABLE_SPLIT)
        moved = _moved_fact_uuids(request)
        original = str(request.get("original_uuid") or "")
        if moved is None:
            return SplitBlock(op_id, original, _RULE_UNREADABLE_SPLIT)
        if moved & fact_uuids:
            return SplitBlock(op_id, original, _RULE_SPLIT_IN_FLIGHT)
    return None


def find_split_blocking_unmerge(
    journal: GraphOperationsJournal,
    *,
    survivor_uuid: str,
    absorbed_uuid: str,
    facts: Sequence[tuple[str, str]],
    merge_op_id: str | None,
    own_op_id: str | None = None,
) -> SplitBlock | None:
    """Return the split blocking this unmerge (G1-G3), or None when it may proceed.

    ``facts`` is a sequence of ``(fact_uuid, peer_uuid)`` for the facts the restore plan carries.
    ``merge_op_id=None`` (the legacy lane) means no split can ever be proven older.
    """
    fact_pairs = [(str(uuid), str(peer)) for uuid, peer in facts]
    fact_uuids = {uuid for uuid, _peer in fact_pairs}
    facts_by_peer: dict[str, set[str]] = {}
    for uuid, peer in fact_pairs:
        facts_by_peer.setdefault(peer, set()).add(uuid)
    own = None if own_op_id is None else str(own_op_id)
    survivor = str(survivor_uuid)
    absorbed = str(absorbed_uuid)

    block = _standing_split_block(
        journal,
        survivor=survivor,
        absorbed=absorbed,
        fact_uuids=fact_uuids,
        facts_by_peer=facts_by_peer,
        merge_op_id=merge_op_id,
        own=own,
    )
    if block is not None:
        return block
    if fact_uuids:
        return _inflight_split_block(journal, fact_uuids=fact_uuids, own=own)
    return None


def find_unmerge_blocking_split(
    journal: GraphOperationsJournal,
    *,
    moved_fact_uuids: Sequence[str],
    own_op_id: str | None,
) -> str | None:
    """Return the unresolved ENTITY_UNMERGE blocking a split/undo (G4), or None.

    Refuses when an unresolved unmerge's request ``fact_uuids`` include any of the split's moved
    facts. A missing ``fact_uuids`` key (or an unparseable request) counts as a conflict; the
    blocking op id is returned so the caller can name it.
    """
    wanted = {str(uuid) for uuid in moved_fact_uuids}
    own = None if own_op_id is None else str(own_op_id)
    for row in journal.unresolved_requests(["ENTITY_UNMERGE"]):
        op_id = str(row.get("op_id") or "")
        if own is not None and op_id == own:
            continue
        request = _parse_request(row)
        if request is None:
            return op_id
        if "fact_uuids" not in request:
            return op_id
        unmerge_facts = request.get("fact_uuids")
        if not isinstance(unmerge_facts, (list, tuple)):
            return op_id
        if wanted & {str(uuid) for uuid in unmerge_facts}:
            return op_id
    return None


__all__ = [
    "SPLIT_SINCE_MERGE",
    "SplitBlock",
    "find_split_blocking_unmerge",
    "find_unmerge_blocking_split",
    "split_block_message",
]
