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
import base64
import binascii
import dataclasses
import json
import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from menhir.domain.entity_kinds import KIND_LABELS
from menhir.domain.entity_profile import (
    MAX_FACTS,
    MENTION_SURFACE_ROWS,
    EntityProfile,
    Fact,
    NameCount,
    assemble_profile,
    band_rank,
    build_values,
    classify_facts,
    episode_bands,
    fact_from_row,
    find_disputes,
    is_live,
    mark_disputed_facts,
    parse_names,
    summarize_identity,
)
from menhir.domain.profile_line import render_relation
from menhir.domain.profile_relations import build_relations
from menhir.domain.secret_scrub import redact
from menhir.domain.self_identity import inferred_self_uuid_for_namespace, self_uuid_for_namespace

_UNKNOWN_SUBJECT = "unknown subject"
_CHANGES_MODES = ("latest", "all")
logger = logging.getLogger(__name__)
_ANCHORED = "anchored"
_INFERRED = "inferred"
#: Cap on the distinct other-endpoint uuids read for the relation kinds batch.
_MAX_RELATION_ENDPOINTS = 200

#: Small read caps used by ``run_entity_profile_recall``: a single bounded pass with no re-read.
RECALL_FACTS = 20
RECALL_MENTION_ROWS = 100

#: Fields that hold ids, dates or fixed words, never free text. Every other string field in the
#: profile tree is scrubbed, so a field added later is scrubbed unless it is listed here.
UNSCRUBBED_FIELDS = frozenset({
    "uuid", "source_uuid", "target_uuid", "by_uuid", "kept_uuid", "cause_uuid", "assertion_id",
    "valid_at", "changed_at", "said_at", "learned_at", "ended_at", "since", "first_seen",
    "last_seen", "kind", "tier", "evidence_tier", "basis", "value_kind", "kept_by",
    "truncated", "since_said_at", "ended_said_at", "attribution", "proposed_merges",
    "role", "source", "holder_is_self_entity", "to_self", "current", "fact_uuid",
    "other_uuid", "episodes", "until",
})


def _scrub(node: object, field_name: str | None = None) -> object:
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


def _read_entities(
    adapter: object, groups: list[tuple[str | None, str]], namespace: str,
) -> dict[str, Any]:
    """Read every entity row of ``groups``, keyed by uuid."""
    return {
        uuid: adapter.fetch_profile_entity(node_uuid=uuid, namespace=namespace)
        for _tier, uuid in groups
    }


def _node_index(
    before: dict[str, Any], present: list[tuple[str | None, str]],
) -> tuple[dict[str, list[str]], dict[str, str | None]]:
    """Map each present entity uuid to its node uuids (itself plus merged_from) and tier."""
    nodes_of: dict[str, list[str]] = {}
    tier_of_node: dict[str, str | None] = {}
    for tier, uuid in present:
        merged = [str(m) for m in before[uuid].get("merged_from") or []]
        nodes_of[uuid] = [uuid, *merged]
        for node in nodes_of[uuid]:
            tier_of_node[node] = tier
    return nodes_of, tier_of_node


def _tier_lookup(
    is_tiered: bool, tier_of_node: dict[str, str | None],
) -> Callable[[Mapping[str, Any]], str | None]:
    """Return the row -> tier classifier used by ``classify_facts``."""
    def tier_of(row: Mapping[str, Any]) -> str | None:
        if not is_tiered:
            return None
        ends = (str(row.get("source_uuid") or ""), str(row.get("target_uuid") or ""))
        if any(tier_of_node.get(end) == _ANCHORED for end in ends):
            return _ANCHORED
        return _INFERRED

    return tier_of


def _fetch_missing_edges(
    adapter: object,
    edge_uuids: set[str],
    *,
    visible: dict[str, Mapping[str, Any]],
    fetched: dict[str, Mapping[str, Any]],
    namespace: str,
) -> None:
    """Fetch the edge rows of ``edge_uuids`` not already visible or fetched, into ``fetched``."""
    missing = sorted(edge_uuids - visible.keys() - fetched.keys())
    if missing:
        for row in adapter.fetch_profile_facts_by_uuid(edge_uuids=missing, namespace=namespace):
            fetched[str(row["uuid"])] = row


def _read_facts(
    adapter: object,
    *,
    all_nodes: list[str],
    namespace: str,
    now: datetime,
    tier_of: Callable[[Mapping[str, Any]], str | None],
    attribution_of: Callable[[Mapping[str, Any]], str | None] | None = None,
    max_facts: int = MAX_FACTS,
) -> tuple[list[Fact], list[Fact], list[Any], list[Any], bool]:
    """Read the facts of ``all_nodes``: (current, upcoming, past, disputes, truncated)."""
    rows = list(adapter.fetch_profile_facts(
        node_uuids=all_nodes, namespace=namespace, limit=max_facts + 1))
    facts_more = len(rows) > max_facts
    rows = rows[:max_facts]
    visible: dict[str, Mapping[str, Any]] = {str(row["uuid"]): row for row in rows}

    wanted = {
        str(row.get("ended_by_edge")) for row in rows
        if row.get("expired_at") and row.get("ended_by_edge")
    } - visible.keys()
    fetched: dict[str, Mapping[str, Any]] = {}

    _fetch_missing_edges(
        adapter, wanted, visible=visible, fetched=fetched, namespace=namespace)
    visible.update(fetched)
    current, upcoming, past = classify_facts(
        rows, now=now, visible_by_uuid=visible, tier_of=tier_of, attribution_of=attribution_of)

    # A fact shown as current only until its replacement starts is already settled: no dispute.
    live: dict[str, Fact] = {
        fact.uuid: fact for fact in [*current, *upcoming] if is_live(visible[fact.uuid], now=now)
    }
    conflicts: list[Mapping[str, Any]] = []
    if live:
        conflicts = list(adapter.fetch_fact_conflicts(edge_uuids=sorted(live), namespace=namespace))
    # Dispute edges outside the facts read are fetched and kept only when live; they never
    # join ``facts``.
    needed = {
        str(uuid) for conflict in conflicts
        for uuid in (conflict.get("kept_edge_uuid"), conflict.get("cause_edge_uuid")) if uuid
    } - live.keys()
    _fetch_missing_edges(
        adapter, needed, visible=visible, fetched=fetched, namespace=namespace)
    for uuid in needed:
        row = fetched.get(uuid) or visible.get(uuid)
        if row is not None and is_live(row, now=now):
            live[uuid] = fact_from_row(row, tier=tier_of(row))
    disputes = find_disputes(conflicts, live_by_uuid=live)
    current = mark_disputed_facts(current, disputes)
    upcoming = mark_disputed_facts(upcoming, disputes)
    return current, upcoming, past, disputes, facts_more


def _read_values(
    adapter: object, present: list[tuple[str | None, str]], *, namespace: str, now: datetime,
) -> tuple[list[Any], list[Any], list[Any], bool]:
    """Read the scalar values of every present entity, grouped by tier."""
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
    return values, ended, disputed_values, slot_cut


def _read_mentions(
    adapter: object, *, subject_row: Mapping[str, Any], nodes: list[str], namespace: str,
    surface_limit: int = MENTION_SURFACE_ROWS,
) -> tuple[dict[str, Any], list[NameCount], bool]:
    """Read the subject's mentions, its parsed names and whether the surfaces were truncated.

    The read returns per-(episode, surface) rows; ``parse_names`` groups them by the parsed
    name (a name with per-episode bands/proposals is one row, not one per episode).
    ``surfaces_more`` is set when the newest-``MENTION_SURFACE_ROWS`` read hit its cap, so
    per-name counts are then over those newest rows only.
    """
    mentions = adapter.fetch_profile_mentions(
        node_uuids=nodes, namespace=namespace, surface_limit=surface_limit)
    surfaces = list(mentions.get("surfaces") or [])
    surfaces_more = bool(mentions.get("sampled"))
    names: list[NameCount] = parse_names(
        surfaces, own_name=str(subject_row.get("name") or ""))
    return mentions, names, surfaces_more


def _read_bands(
    adapter: object, *, node_uuid: str, namespace: str,
    edge_limit: int = MENTION_SURFACE_ROWS,
) -> dict[str, Any]:
    """Read the subject's bounded per-(episode, surface) mention rows and proposal existence."""
    bands = dict(adapter.fetch_mention_bands(
        node_uuid=node_uuid, namespace=namespace, edge_limit=edge_limit))
    # The backend returns {episode_uuid, surfaces: [...]} per episode; flatten to the
    # per-(episode, surface) rows the domain helpers read. Rows already flat pass through.
    flat: list[Mapping[str, Any]] = []
    for row in bands.get("mentions") or []:
        if isinstance(row.get("surfaces"), list):
            flat.extend({"episode_uuid": row.get("episode_uuid"), "surface": s}
                        for s in row["surfaces"])
        else:
            flat.append(row)
    bands["mentions"] = flat
    return bands


def _attribution_lookup(
    bands: Mapping[str, Any],
) -> Callable[[Mapping[str, Any]], str | None]:
    """A row -> best-band classifier over the fact's supporting ``episodes`` property."""
    by_episode = episode_bands(bands.get("mentions") or [])

    def attribution_of(row: Mapping[str, Any]) -> str | None:
        best: str | None = None
        for episode in row.get("episodes") or []:
            band = by_episode.get(str(episode))
            if band is not None and (best is None or band_rank(band) > band_rank(best)):
                best = band
        return best

    return attribution_of


def _relation_mention_roles(bands: Mapping[str, Any]) -> list[str]:
    """Distinct non-empty ``r`` role values on the subject's parsed mention surfaces, in order."""
    roles: list[str] = []
    seen: set[str] = set()
    for row in bands.get("mentions") or []:
        payload = row.get("surface")
        if isinstance(payload, str):
            try:
                parsed: Any = json.loads(payload)
            except (TypeError, ValueError):
                continue
        else:
            parsed = payload
        if not isinstance(parsed, Mapping):
            continue
        role = parsed.get("r")
        if not isinstance(role, str) or not role or role in seen:
            continue
        seen.add(role)
        roles.append(role)
    return roles


def _relation_endpoints(
    entity_uuid: str, facts: list[Fact], past: list[Any],
) -> list[str]:
    """Distinct other-endpoint uuids of the current and past facts (excluding the entity)."""
    endpoints: list[str] = []
    seen: set[str] = set()
    for fact in [*facts, *past]:
        for uuid in (str(fact.source_uuid or ""), str(fact.target_uuid or "")):
            if not uuid or uuid == entity_uuid or uuid in seen:
                continue
            seen.add(uuid)
            endpoints.append(uuid)
            if len(endpoints) >= _MAX_RELATION_ENDPOINTS:
                return endpoints
    return endpoints


def _read_relations(
    adapter: object, *,
    entity_uuid: str, entity_kind: str | None, namespace: str,
    facts: list[Fact], past: list[Any], bands: Mapping[str, Any],
) -> tuple[tuple[Any, ...], bool]:
    """Build the entity's relations from its facts, mention roles and endpoint kinds.

    The kinds read is one ``fetch_entity_kinds`` call, skipped when there are no other
    endpoints; any failure of that read is logged and degrades to an empty mapping rather
    than failing the profile, so relations are still built with unknown kinds.
    """
    endpoints = _relation_endpoints(entity_uuid, facts, past)
    other_kinds: dict[str, str] = {}
    if endpoints:
        try:
            other_kinds = dict(adapter.fetch_entity_kinds(endpoints, namespace))
        except Exception:
            logger.warning(
                "entity profile: fetch_entity_kinds failed for %d endpoint(s); "
                "relations built with unknown kinds", len(endpoints), exc_info=True,
            )
            other_kinds = {}
    anchored_self_uuid = self_uuid_for_namespace(namespace)
    self_uuids = frozenset({
        anchored_self_uuid,
        inferred_self_uuid_for_namespace(namespace),
    })
    return build_relations(
        entity_uuid=entity_uuid,
        entity_kind=entity_kind,
        facts=facts,
        past_facts=past,
        other_kinds=other_kinds,
        self_uuids=self_uuids,
        mention_roles=_relation_mention_roles(bands),
        anchored_self_uuid=anchored_self_uuid,
    )


def _read_pass(
    adapter: object, *, subject_uuid: str, namespace: str, now: datetime,
    max_facts: int = MAX_FACTS, mention_rows: int = MENTION_SURFACE_ROWS,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """One full set of reads. Returns (entities before, entities after, pieces).

    ``max_facts``/``mention_rows`` are the read caps; the defaults reproduce the full
    profile read byte-for-byte. ``run_entity_profile_recall`` passes the small recall caps.
    """
    groups = _tier_groups(subject_uuid, namespace)
    is_tiered = groups[0][0] is not None

    before = _read_entities(adapter, groups, namespace)
    if before[subject_uuid] is None:
        raise ValueError(_UNKNOWN_SUBJECT)
    present = [(tier, uuid) for tier, uuid in groups if before[uuid] is not None]
    nodes_of, tier_of_node = _node_index(before, present)
    all_nodes = [node for nodes in nodes_of.values() for node in nodes]
    tier_of = _tier_lookup(is_tiered, tier_of_node)

    # Bounded banded mention rows for the profiled entity: feed both the fact attribution and
    # the identity roll-up. Read before the facts so attribution is available to them.
    bands = _read_bands(adapter, node_uuid=subject_uuid, namespace=namespace, edge_limit=mention_rows)
    attribution_of = _attribution_lookup(bands)

    current, upcoming, past, disputes, facts_more = _read_facts(
        adapter, all_nodes=all_nodes, namespace=namespace, now=now, tier_of=tier_of,
        attribution_of=attribution_of, max_facts=max_facts)
    relations, relations_truncated = _read_relations(
        adapter, entity_uuid=subject_uuid, entity_kind=before[subject_uuid].get("entity_kind"),
        namespace=namespace, facts=current, past=past, bands=bands)
    values, ended, disputed_values, slot_cut = _read_values(
        adapter, present, namespace=namespace, now=now)

    subject_row = before[subject_uuid]
    mentions, names, surfaces_more = _read_mentions(
        adapter, subject_row=subject_row, nodes=nodes_of[subject_uuid], namespace=namespace,
        surface_limit=mention_rows)
    identity = summarize_identity(
        bands.get("mentions") or [],
        own_uuid=subject_uuid,
        existing_uuids=bands.get("existing_uuids") or [],
    )

    merged_all = [node for nodes in nodes_of.values() for node in nodes[1:]]
    pending_rebind = bool(merged_all) and int(
        adapter.count_current_assertions(merged_all, namespace=namespace) or 0) > 0

    after = _read_entities(adapter, groups, namespace)
    pieces = {
        "facts": current, "upcoming": upcoming, "past": past, "disputes": disputes, "values": values, "ended": ended,
        "disputed_values": disputed_values, "slot_cut": slot_cut, "facts_more": facts_more,
        "surfaces_more": surfaces_more, "names": names, "mentions": mentions,
        "pending_rebind": pending_rebind, "subject": subject_row, "identity": identity,
        "names_sampled": surfaces_more,
        "relations": relations, "relations_truncated": relations_truncated,
    }
    return before, after, pieces


def _coerce_now(now: datetime | None) -> datetime:
    """``now`` as an aware UTC datetime (defaulting to the current time)."""
    now_dt = now if now is not None else datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    return now_dt


async def _resolve_subject_uuid(
    adapter: object, *, subject: str, namespace: str,
) -> str:
    """Resolve ``subject`` (uuid or name) to one uuid, raising ``ValueError`` otherwise."""
    rows = await asyncio.to_thread(
        adapter.resolve_timeline_subject, subject=subject, namespace=namespace)
    if not rows:
        raise ValueError(_UNKNOWN_SUBJECT)
    if len(rows) > 1:
        # The timeline resolver also returns retired and gone entities, which a profile never
        # serves: only the entities this read could return can make the name ambiguous.
        visible = [
            await asyncio.to_thread(
                adapter.fetch_profile_entity, node_uuid=str(row["uuid"]), namespace=namespace)
            for row in rows
        ]
        rows = [row for row in visible if row is not None]
        if not rows:
            raise ValueError(_UNKNOWN_SUBJECT)
    if len(rows) > 1:
        candidates = ", ".join(f"{r.get('name') or r.get('uuid')} ({r.get('uuid')})" for r in rows)
        raise ValueError(f"ambiguous subject; candidates: {redact(candidates)[0]}")
    return str(rows[0]["uuid"])


async def run_entity_profile(
    adapter: object,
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
    now_dt = _coerce_now(now)

    subject_uuid = await _resolve_subject_uuid(adapter, subject=subject, namespace=namespace)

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
        identity=pieces["identity"],
        names_sampled=pieces["names_sampled"],
        relations=pieces["relations"],
        relations_truncated=pieces["relations_truncated"],
        upcoming_facts=pieces["upcoming"],
    )
    return _scrub(profile)


async def run_entity_profile_recall(
    adapter: object,
    *,
    subject: str,
    namespace: str,
    now: datetime | None = None,
) -> EntityProfile:
    """Return a small, single-pass entity profile for recall (uuid or name).

    Identical output shape and scrubbing to ``run_entity_profile`` with ``changes="latest"``,
    but the reads are bounded to ``RECALL_FACTS`` facts and ``RECALL_MENTION_ROWS`` mention
    rows, and there is exactly ONE read pass: the entity is never re-read to detect a change
    under the read, so ``state_incomplete`` reflects only a pending rebind. Raises
    ``ValueError`` for a bad subject or an unknown/ambiguous subject, the same way as
    ``run_entity_profile``.
    """
    if not isinstance(subject, str) or not subject.strip():
        raise ValueError("subject must be a non-empty string")
    now_dt = _coerce_now(now)

    subject_uuid = await _resolve_subject_uuid(adapter, subject=subject, namespace=namespace)

    before, _after, pieces = await asyncio.to_thread(
        _read_pass, adapter, subject_uuid=subject_uuid, namespace=namespace, now=now_dt,
        max_facts=RECALL_FACTS, mention_rows=RECALL_MENTION_ROWS)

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
        state_incomplete=pieces["pending_rebind"],
        facts_more=pieces["facts_more"],
        surfaces_more=pieces["surfaces_more"],
        slot_changes_truncated=pieces["slot_cut"],
        changes_mode="latest",
        identity=pieces["identity"],
        names_sampled=pieces["names_sampled"],
        relations=pieces["relations"],
        relations_truncated=pieces["relations_truncated"],
        upcoming_facts=pieces["upcoming"],
    )
    return _scrub(profile)


def read_entity_brief(
    adapter: object,
    *,
    uuid: str,
    namespace: str,
    max_names: int,
    max_relations: int,
    max_facts: int,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """A few names, current relations and current facts of one entity, or None when it is not served.

    For telling two similar people apart. Same reads, caps and scrubbing as
    ``run_entity_profile_recall`` without the state values. ``relations`` are rendered phrases such
    as ``family:brother of you``. Synchronous; a failed read raises.
    """
    row = adapter.fetch_profile_entity(node_uuid=uuid, namespace=namespace)
    if row is None:
        return None
    nodes = [uuid, *(str(m) for m in row.get("merged_from") or [])]
    bands = _read_bands(
        adapter, node_uuid=uuid, namespace=namespace, edge_limit=RECALL_MENTION_ROWS)
    facts, _upcoming, past, _disputes, _more = _read_facts(
        adapter, all_nodes=nodes, namespace=namespace, now=_coerce_now(now),
        tier_of=lambda _row: None, max_facts=RECALL_FACTS)
    relations, _truncated = _read_relations(
        adapter, entity_uuid=uuid, entity_kind=row.get("entity_kind"), namespace=namespace,
        facts=facts, past=past, bands=bands)
    mentions, names, _sampled = _read_mentions(
        adapter, subject_row=row, nodes=nodes, namespace=namespace,
        surface_limit=RECALL_MENTION_ROWS)

    name = str(row.get("name") or "")
    phrases = [
        render_relation(dataclasses.asdict(relation), name)
        for relation in relations if relation.current
    ]
    return _scrub({
        "uuid": uuid,
        "name": name,
        "kind": row.get("entity_kind"),
        "names": [entry.name for entry in names[:max_names]],
        "relations": list(dict.fromkeys(p for p in phrases if p))[:max_relations],
        "first_seen": mentions.get("first_seen"),
        "last_seen": mentions.get("last_seen"),
        "sample_facts": [fact.text for fact in facts if fact.text][:max_facts],
    })


#: Additive keys dropped from the payload when they hold nothing, so a profile with no
#: scored surface is byte-identical to the pre-identity-match output.
_ABSENT_ADDITIVE_KEYS = ("identity",)

#: Payload sections holding facts, whose additive per-fact fields are stripped.
_FACT_SECTIONS = ("facts", "upcoming_facts", "past_facts")


def profile_payload(profile: EntityProfile) -> dict[str, Any]:
    """``asdict(profile)`` with the additive keys removed when they carry nothing.

    ``identity`` is dropped when ``None``; ``names_sampled`` is dropped when ``False``;
    ``relations`` and ``upcoming_facts`` are dropped when empty; a fact's or past fact's ``attribution`` is dropped
    when ``None`` and its additive ``episodes`` is never serialized. Each relation serializes as
    a plain dict of its fields, with ``episodes`` rendered as a list. So a profile with no scored
    surface and no relations serializes exactly as it did before these units.
    """
    payload = dataclasses.asdict(profile)
    for key in _ABSENT_ADDITIVE_KEYS:
        if payload.get(key) is None:
            payload.pop(key, None)
    for key in ("names_sampled", "relations", "upcoming_facts"):
        if not payload.get(key):
            payload.pop(key, None)
    for relation in payload.get("relations") or []:
        relation["episodes"] = list(relation.get("episodes") or ())
    _strip_fact_episodes(payload)
    if "identity" in payload:
        return payload  # something is scored: keep every item's attribution (null when unscored)
    for section in _FACT_SECTIONS:
        for item in payload.get(section) or []:
            item.pop("attribution", None)
            for replaced in item.get("replaces") or []:
                replaced.pop("attribution", None)
    return payload


def _strip_fact_episodes(payload: dict[str, Any]) -> None:
    """Drop the additive ``episodes`` field from the fact sections (relation views keep theirs)."""
    for section in _FACT_SECTIONS:
        for item in payload.get(section) or []:
            item.pop("episodes", None)
            for replaced in item.get("replaces") or []:
                replaced.pop("episodes", None)


_LIST_LIMIT_MAX = 200
_LIST_LIMIT_MIN = 1


def _encode_list_cursor(uuid: str) -> str:
    """Encode a page's last row uuid as an opaque, caller-safe token."""
    payload = {"u": str(uuid)}
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_list_cursor(token: str) -> str:
    """Decode an opaque list cursor to the anchor uuid, raising ``ValueError`` on anything malformed."""
    if not token or not isinstance(token, str):
        raise ValueError("cursor must be a non-empty token")
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("cursor is not a valid entity-list cursor") from exc
    if not isinstance(payload, dict) or set(payload) != {"u"}:
        raise ValueError("cursor is not a valid entity-list cursor")
    uuid = payload["u"]
    if not isinstance(uuid, str) or not uuid:
        raise ValueError("cursor is not a valid entity-list cursor")
    return uuid


def _scrub_entity_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Scrub every text field of one listed entity, keyed by its own field name."""
    return {key: _scrub(value, key) for key, value in row.items()}


async def run_list_entities(
    adapter: object,
    *,
    namespace: str,
    kind: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    """List the ordinary entities in one namespace, optionally of one kind, in name order.

    Returns ``{"entities": [...], "next_cursor": str | None}``. ``next_cursor`` is ``None`` on the
    last page; the read fetches ``limit + 1`` rows to detect whether more remain. Raises
    ``ValueError`` for a ``limit`` outside 1..200, a ``kind`` that is not a known entity kind, a
    malformed ``cursor``, or a ``cursor`` whose anchor row no longer exists. Every text field is
    scrubbed the same way ``run_entity_profile`` scrubs.
    """
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise ValueError("limit must be an integer")
    if not _LIST_LIMIT_MIN <= limit <= _LIST_LIMIT_MAX:
        raise ValueError(f"limit must be between {_LIST_LIMIT_MIN} and {_LIST_LIMIT_MAX}")
    if kind is not None and kind not in KIND_LABELS:
        raise ValueError(f"kind must be one of {sorted(KIND_LABELS)}, got {kind!r}")
    after = _decode_list_cursor(cursor) if cursor is not None else None

    rows = list(await asyncio.to_thread(
        adapter.list_profile_entities,
        namespace=namespace,
        kind=kind,
        limit=limit + 1,
        after=after,
    ))
    # A vanished anchor makes the keyset query's anchor read match no row, which the adapter turns
    # into ``ListCursorExpired`` (a ``ValueError``); no separate existence read is needed here.
    has_more = len(rows) > limit
    page = rows[:limit]
    next_cursor = None
    if has_more and page:
        last = page[-1]
        next_cursor = _encode_list_cursor(str(last.get("uuid") or ""))
    return {"entities": [_scrub_entity_row(row) for row in page], "next_cursor": next_cursor}
