"""Computed entity profile: what is currently known about one entity and what
each current item replaced.

Read-only and computed live per call: nothing is stored, no model is used, and
nothing is touched for access tracking. The reads go through the graph adapter
(entity, facts, replacing/dispute edges, conflicts, mentions) and the scalar
state service the adapter builds with this deployment's counting flags. All
classification and capping is pure and lives in ``domain.entity_profile``;
this module sequences the reads, checks that the entity did not change under
them, and scrubs every text field.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from menhir.domain.entity_profile import (
    MAX_FACTS,
    MAX_SURFACES,
    EntityProfile,
    Fact,
    NameCount,
    assemble_profile,
    build_values,
    classify_facts,
    fact_from_row,
    find_disputes,
    is_live,
    mark_disputed_facts,
    parse_names,
)
from menhir.domain.secret_scrub import redact
from menhir.domain.self_identity import inferred_self_uuid_for_namespace, self_uuid_for_namespace

_UNKNOWN_SUBJECT = "unknown subject"
_CHANGES_MODES = ("latest", "all")
_ANCHORED = "anchored"
_INFERRED = "inferred"

#: Fields that hold ids, dates or fixed words, never free text. Every other string field in the
#: profile tree is scrubbed, so a field added later is scrubbed unless it is listed here.
UNSCRUBBED_FIELDS = frozenset({
    "uuid", "source_uuid", "target_uuid", "by_uuid", "kept_uuid", "cause_uuid", "assertion_id",
    "valid_at", "changed_at", "said_at", "learned_at", "ended_at", "since", "first_seen",
    "last_seen", "kind", "tier", "evidence_tier", "basis", "value_kind", "kept_by",
    "truncated", "since_said_at", "ended_said_at",
})


def _scrub(node: Any, field_name: str | None = None) -> Any:
    """Rebuild ``node`` with ``redact`` applied to every text string (never catches)."""
    if isinstance(node, str):
        return node if field_name in UNSCRUBBED_FIELDS else redact(node)[0]
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        changes = {
            f.name: _scrub(getattr(node, f.name), f.name) for f in dataclasses.fields(node)
        }
        return dataclasses.replace(node, **changes)
    if isinstance(node, tuple):
        return tuple(_scrub(item, field_name) for item in node)
    if isinstance(node, list):
        return [_scrub(item, field_name) for item in node]
    if isinstance(node, Mapping):
        return {key: _scrub(item, field_name) for key, item in node.items()}
    return node


def _tier_groups(
    subject_uuid: str, namespace: str,
) -> list[tuple[str | None, str]]:
    """(tier, entity uuid) groups to read: both self tiers for a self subject, else the subject."""
    anchored = self_uuid_for_namespace(namespace)
    inferred = inferred_self_uuid_for_namespace(namespace)
    if subject_uuid in (anchored, inferred):
        return [(_ANCHORED, anchored), (_INFERRED, inferred)]
    return [(None, subject_uuid)]


def _read_pass(
    adapter: Any, *, subject_uuid: str, namespace: str, now: datetime,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """One full set of reads. Returns (entities before, entities after, pieces)."""
    groups = _tier_groups(subject_uuid, namespace)
    is_tiered = groups[0][0] is not None

    def read_entities() -> dict[str, Any]:
        return {
            uuid: adapter.fetch_profile_entity(node_uuid=uuid, namespace=namespace)
            for _tier, uuid in groups
        }

    before = read_entities()
    if before[subject_uuid] is None:
        raise ValueError(_UNKNOWN_SUBJECT)
    present = [(tier, uuid) for tier, uuid in groups if before[uuid] is not None]
    nodes_of: dict[str, list[str]] = {}
    tier_of_node: dict[str, str | None] = {}
    for tier, uuid in present:
        merged = [str(m) for m in before[uuid].get("merged_from") or []]
        nodes_of[uuid] = [uuid, *merged]
        for node in nodes_of[uuid]:
            tier_of_node[node] = tier
    all_nodes = [node for nodes in nodes_of.values() for node in nodes]

    def tier_of(row: Mapping[str, Any]) -> str | None:
        if not is_tiered:
            return None
        ends = (str(row.get("source_uuid") or ""), str(row.get("target_uuid") or ""))
        if any(tier_of_node.get(end) == _ANCHORED for end in ends):
            return _ANCHORED
        return _INFERRED

    rows = list(adapter.fetch_profile_facts(
        node_uuids=all_nodes, namespace=namespace, limit=MAX_FACTS + 1))
    facts_more = len(rows) > MAX_FACTS
    rows = rows[:MAX_FACTS]
    visible: dict[str, Mapping[str, Any]] = {str(row["uuid"]): row for row in rows}

    wanted = {
        str(row.get("ended_by_edge")) for row in rows
        if row.get("expired_at") and row.get("ended_by_edge")
    } - visible.keys()
    fetched: dict[str, Mapping[str, Any]] = {}

    def fetch_edges(edge_uuids: set[str]) -> None:
        missing = sorted(edge_uuids - visible.keys() - fetched.keys())
        if missing:
            for row in adapter.fetch_profile_facts_by_uuid(edge_uuids=missing, namespace=namespace):
                fetched[str(row["uuid"])] = row

    fetch_edges(wanted)
    visible.update(fetched)
    current, past = classify_facts(rows, now=now, visible_by_uuid=visible, tier_of=tier_of)

    live: dict[str, Fact] = {fact.uuid: fact for fact in current}
    conflicts: list[Mapping[str, Any]] = []
    if live:
        conflicts = list(adapter.fetch_fact_conflicts(edge_uuids=sorted(live), namespace=namespace))
    # Dispute edges outside the facts read are fetched and kept only when live; they never
    # join ``facts``.
    needed = {
        str(uuid) for conflict in conflicts
        for uuid in (conflict.get("kept_edge_uuid"), conflict.get("cause_edge_uuid")) if uuid
    } - live.keys()
    fetch_edges(needed)
    for uuid in needed:
        row = fetched.get(uuid) or visible.get(uuid)
        if row is not None and is_live(row, now=now):
            live[uuid] = fact_from_row(row, tier=tier_of(row))
    disputes = find_disputes(conflicts, live_by_uuid=live)
    current = mark_disputed_facts(current, disputes)

    values: list[Any] = []
    ended: list[Any] = []
    disputed_values: list[Any] = []
    slot_cut = False
    service = adapter.scalar_state_service()
    for tier, uuid in present:
        entity_values = service.entity_values(uuid, namespace=namespace, as_of=now)
        tier_values, tier_ended, tier_disputed, cut = build_values(entity_values, tier=tier)
        values += tier_values
        ended += tier_ended
        disputed_values += tier_disputed
        slot_cut = slot_cut or cut

    subject_row = before[subject_uuid]
    mentions = adapter.fetch_profile_mentions(
        node_uuids=nodes_of[subject_uuid], namespace=namespace, surface_limit=MAX_SURFACES + 1)
    surfaces = list(mentions.get("surfaces") or [])
    surfaces_more = len(surfaces) > MAX_SURFACES
    names: list[NameCount] = parse_names(
        surfaces[:MAX_SURFACES], own_name=str(subject_row.get("name") or ""))

    merged_all = [node for nodes in nodes_of.values() for node in nodes[1:]]
    pending_rebind = bool(merged_all) and int(
        adapter.count_current_assertions(merged_all, namespace=namespace) or 0) > 0

    after = read_entities()
    pieces = {
        "facts": current, "past": past, "disputes": disputes, "values": values, "ended": ended,
        "disputed_values": disputed_values, "slot_cut": slot_cut, "facts_more": facts_more,
        "surfaces_more": surfaces_more, "names": names, "mentions": mentions,
        "pending_rebind": pending_rebind, "subject": subject_row,
    }
    return before, after, pieces


async def run_entity_profile(
    adapter: Any,
    *,
    subject: str,
    namespace: str,
    changes: str = "latest",
    now: datetime | None = None,
) -> EntityProfile:
    """Return what is currently known about one entity (uuid or name) and what each item replaced.

    ``changes`` is ``"latest"`` (newest change per value, newest replaced fact per current fact,
    10 past facts) or ``"all"``. Raises ``ValueError`` for bad arguments, an unknown or ambiguous
    subject, or an entity that disappeared during the read. Any failure of the credential scrub
    raises.
    """
    if changes not in _CHANGES_MODES:
        raise ValueError("changes must be 'latest' or 'all'")
    if not isinstance(subject, str) or not subject.strip():
        raise ValueError("subject must be a non-empty string")
    now_dt = now if now is not None else datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    rows = await asyncio.to_thread(
        adapter.resolve_timeline_subject, subject=subject, namespace=namespace)
    if not rows:
        raise ValueError(_UNKNOWN_SUBJECT)
    if len(rows) > 1:
        candidates = ", ".join(f"{r.get('name') or r.get('uuid')} ({r.get('uuid')})" for r in rows)
        raise ValueError(f"ambiguous subject; candidates: {candidates}")
    subject_uuid = str(rows[0]["uuid"])

    state_incomplete = False
    for attempt in range(2):
        before, after, pieces = await asyncio.to_thread(
            _read_pass, adapter, subject_uuid=subject_uuid, namespace=namespace, now=now_dt)
        if after[subject_uuid] is None:
            raise ValueError(_UNKNOWN_SUBJECT)
        if before == after:
            break
        state_incomplete = attempt == 1  # changed under two reads in a row

    subject_row = pieces["subject"]
    mentions = pieces["mentions"]
    profile = assemble_profile(
        uuid=subject_uuid,
        name=str(subject_row.get("name") or ""),
        kind=subject_row.get("entity_kind"),
        is_self=bool(subject_row.get("is_self")),
        names=pieces["names"],
        facts=pieces["facts"],
        past_facts=pieces["past"],
        values=pieces["values"],
        ended_values=pieces["ended"],
        disputed_facts=pieces["disputes"],
        disputed_values=pieces["disputed_values"],
        mention_count=int(mentions.get("mention_count") or 0),
        first_seen=mentions.get("first_seen"),
        last_seen=mentions.get("last_seen"),
        state_incomplete=state_incomplete or pieces["pending_rebind"],
        facts_more=pieces["facts_more"],
        surfaces_more=pieces["surfaces_more"],
        slot_changes_truncated=pieces["slot_cut"],
        changes_mode=changes,
    )
    return _scrub(profile)
