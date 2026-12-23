"""Pure domain decisions for splitting one Entity into a new Entity.

The module maps already-decoded nodes (see ``merge_snapshot.decode_node``) to split
decisions: eligibility, episode selection, fact/assertion routing, snapshot encoding,
state classification, audit entries and undo blockers. It performs no I/O, reads no
clock and never mutates its inputs.
"""

from __future__ import annotations

import json
import math
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from menhir.domain import merge_eligibility as me
from menhir.domain import merge_snapshot as ms
from menhir.domain.merge_eligibility import NodeSignals

# Refusal codes.
NOT_FOUND = "not_found"
NOT_ELIGIBLE = "not_eligible"
INVALID_NAME = "invalid_name"
NO_EPISODES = "no_episodes"
EPISODE_NOT_LINKED = "episode_not_linked"
ALL_EPISODES = "all_episodes"
TOO_MANY = "too_many"
EMBEDDING_UNAVAILABLE = "embedding_unavailable"
CHANGED = "changed"
UNDO_BLOCKED = "undo_blocked"

# Limits.
MAX_SPLIT_EPISODES = 500
MAX_SPLIT_FACTS = 2000
MAX_SPLIT_NAME_CHARS = 200

SPLIT_SNAPSHOT_KIND = "entity_split"

ASSERTION_MOVES = "moves"
ASSERTION_STAYS = "stays"
ASSERTION_CITES_BOTH = "cites_both"
ASSERTION_UNSOURCED = "unsourced"

NEW_ABSENT = "absent"
NEW_FROM_THIS_SPLIT = "this_split"
NEW_FOREIGN = "foreign"

STATE_BEFORE = "before"
STATE_AFTER = "after"
STATE_DRIFT = "drift"

_NEW_NODE_STATES = frozenset({NEW_ABSENT, NEW_FROM_THIS_SPLIT, NEW_FOREIGN})
# Protected conflict states come from merge_eligibility's public predicate params.
_PROTECTED_CONFLICT_STATES = frozenset(
    str(value) for value in me.MUTABLE_PREDICATE_PARAMS["protected_conflict_states"]
)


class SplitRefused(ValueError):
    """A split request was refused with a stable code and safe details."""

    def __init__(self, code: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"split refused: {code}")
        self.code = code
        self.details: dict[str, Any] = dict(details) if details else {}


# --------------------------------------------------------------------------- node helpers

def _relationships(node: dict[str, Any]) -> list[dict[str, Any]]:
    rels = node.get("relationships")
    if not isinstance(rels, (list, tuple)):
        return []
    return [rel for rel in rels if isinstance(rel, dict)]


def _node_properties(node: dict[str, Any]) -> dict[str, Any]:
    props = node.get("properties")
    return props if isinstance(props, dict) else {}


def _rel_properties(rel: dict[str, Any]) -> dict[str, Any]:
    props = rel.get("properties")
    return props if isinstance(props, dict) else {}


def _in_set(value: object, values: frozenset[Any]) -> bool:
    try:
        return value in values
    except TypeError:
        return False


def _is_incoming_episode_mention(rel: dict[str, Any]) -> bool:
    return (
        rel.get("type") == "MENTIONS"
        and rel.get("direction") == "in"
        and "Episodic" in (rel.get("peer_labels") or [])
    )


def _incoming_episode_mentions(node: dict[str, Any]) -> set[str]:
    episodes: set[str] = set()
    for rel in _relationships(node):
        if _is_incoming_episode_mention(rel):
            peer = rel.get("peer_uuid")
            if isinstance(peer, str) and peer:
                episodes.add(peer)
    return episodes


# --------------------------------------------------------------------------- R2 name

def normalize_split_name(name: object) -> str:
    """Validate and whitespace-normalize a requested split name."""
    if not isinstance(name, str):
        raise SplitRefused(INVALID_NAME, {"reason": "not_a_string"})
    if any(
        unicodedata.category(ch) == "Cc" and not ch.isspace() for ch in name
    ):
        raise SplitRefused(INVALID_NAME, {"reason": "control_character"})
    normalized = " ".join(name.split())
    if not normalized:
        raise SplitRefused(INVALID_NAME, {"reason": "blank"})
    if len(normalized) > MAX_SPLIT_NAME_CHARS:
        raise SplitRefused(
            INVALID_NAME,
            {
                "reason": "too_long",
                "length": len(normalized),
                "limit": MAX_SPLIT_NAME_CHARS,
            },
        )
    return normalized


# --------------------------------------------------------------------------- R3 eligibility

def check_split_eligible(signals: NodeSignals) -> None:
    """Refuse a split whose original fails merge eligibility."""
    if not signals.exists:
        raise SplitRefused(NOT_FOUND, {"uuid": signals.uuid})
    partner = me.NodeSignals(
        uuid=f"{signals.uuid}::split-partner",
        exists=True,
        ineligible_role=False,
        namespace=signals.namespace,
        freshness="ACTIVE",
        scope="PERSISTENT",
        user_flagged=False,
        conflict_status=None,
    )
    original = replace(
        signals, source_retention_protected=False, restored_from_merge=None
    )
    decision = me.evaluate(original, partner)
    if not decision.allowed:
        raise SplitRefused(NOT_ELIGIBLE, {"reason": decision.reason_code})


# --------------------------------------------------------------------------- R4 episodes

def _live_mention_episodes(
    original: dict[str, Any], visible: frozenset[str]
) -> set[str]:
    live: set[str] = set()
    for rel in _relationships(original):
        if _is_incoming_episode_mention(rel):
            peer = rel.get("peer_uuid")
            if isinstance(peer, str) and peer in visible:
                live.add(peer)
    return live


def select_episodes(
    original: dict[str, Any],
    requested: Iterable[Any] | None,
    *,
    visible_episode_uuids: Iterable[str],
) -> tuple[str, ...]:
    """Choose sorted unique episodes for the split, refusing unsafe picks."""
    picks: set[str] = set()
    for value in requested or ():
        if value is None:
            continue
        text = value if isinstance(value, str) else str(value)
        if text.strip():
            picks.add(text)
    if not picks:
        raise SplitRefused(NO_EPISODES)
    if len(picks) > MAX_SPLIT_EPISODES:
        raise SplitRefused(
            TOO_MANY, {"count": len(picks), "limit": MAX_SPLIT_EPISODES}
        )
    visible = frozenset(visible_episode_uuids or ())
    live = _live_mention_episodes(original, visible)
    unlinked = sorted(picks - live)
    if unlinked:
        raise SplitRefused(EPISODE_NOT_LINKED, {"episode_uuids": unlinked})
    if not (live - picks):
        raise SplitRefused(ALL_EPISODES)
    return tuple(sorted(picks))


# --------------------------------------------------------------------------- R5 facts

def _is_real_fact_edge(rel: dict[str, Any], original_uuid: str) -> bool:
    props = _rel_properties(rel)
    uuid = props.get("uuid")
    peer = rel.get("peer_uuid")
    return (
        rel.get("type") == "RELATES_TO"
        and props.get("fact") is not None
        and isinstance(uuid, str)
        and uuid != ""
        and "Entity" in (rel.get("peer_labels") or [])
        and peer is not None
        and peer != original_uuid
    )


def _classify_fact_edge(
    rel: dict[str, Any], *, original_uuid: str, episodes: Iterable[str]
) -> str:
    """Classify one real fact edge as moves, cites_both, unsourced or stays.

    Expired facts (``expired_at``/``invalid_at``) count the same as live facts.
    """
    if not _is_real_fact_edge(rel, original_uuid):
        return ASSERTION_STAYS
    eps = _rel_properties(rel).get("episodes")
    if not isinstance(eps, (list, tuple)) or len(eps) == 0:
        return ASSERTION_UNSOURCED
    episode_set = frozenset(episodes or ())
    hits = sum(1 for entry in eps if _in_set(entry, episode_set))
    if hits == 0:
        return ASSERTION_STAYS
    if hits == len(eps):
        return ASSERTION_MOVES
    return ASSERTION_CITES_BOTH


def is_split_moved_fact(
    rel: dict[str, Any], *, original_uuid: str, episodes: Iterable[str]
) -> bool:
    """Whether a split moves this fact edge; the split statement's Cypher must match this rule.

    Expired facts (``expired_at``/``invalid_at``) count the same as live facts.
    """
    return (
        _classify_fact_edge(rel, original_uuid=original_uuid, episodes=episodes)
        == ASSERTION_MOVES
    )


# --------------------------------------------------------------------------- R6 assertions

@dataclass(frozen=True)
class AssertionGrounding:
    source_key: str
    grounding_id: str
    grounding_is_episode: bool
    admitted_episode_uuids: tuple[str, ...] = ()


def route_assertion(
    grounding: AssertionGrounding, episodes: Iterable[str]
) -> str:
    """Route one assertion grounding to moves, stays, cites_both or unsourced."""
    episode_set = frozenset(episodes or ())
    if grounding.grounding_is_episode:
        if _in_set(grounding.grounding_id, episode_set):
            return ASSERTION_MOVES
        return ASSERTION_STAYS
    admitted = grounding.admitted_episode_uuids or ()
    if not admitted:
        return ASSERTION_UNSOURCED
    hits = sum(1 for admitted_id in admitted if _in_set(admitted_id, episode_set))
    if hits == len(admitted):
        return ASSERTION_MOVES
    if hits > 0:
        return ASSERTION_CITES_BOTH
    return ASSERTION_STAYS


# --------------------------------------------------------------------------- R7 plan

@dataclass(frozen=True)
class SplitPlan:
    original_uuid: str
    episode_uuids: tuple[str, ...]
    moved_fact_uuids: tuple[str, ...]
    facts_citing_both: tuple[str, ...]
    facts_without_source: tuple[str, ...]
    moved_source_keys: tuple[str, ...]
    assertions_citing_both: tuple[str, ...]
    assertions_without_source: tuple[str, ...]
    left_in_place: tuple[tuple[str, int], ...]
    mentions_moved: int


def _route_source_keys(
    assertions: Iterable[AssertionGrounding], episodes: Iterable[str]
) -> tuple[set[str], set[str], set[str]]:
    routes_by_key: dict[str, set[str]] = {}
    for grounding in assertions or ():
        route = route_assertion(grounding, episodes)
        routes_by_key.setdefault(grounding.source_key, set()).add(route)
    moved: set[str] = set()
    citing_both: set[str] = set()
    without_source: set[str] = set()
    for source_key, routes in routes_by_key.items():
        route = next(iter(routes)) if len(routes) == 1 else ASSERTION_CITES_BOTH
        if route == ASSERTION_MOVES:
            moved.add(source_key)
        elif route == ASSERTION_CITES_BOTH:
            citing_both.add(source_key)
        elif route == ASSERTION_UNSOURCED:
            without_source.add(source_key)
    return moved, citing_both, without_source


def _tally_fact_edges(
    relationships: Iterable[dict[str, Any]],
    *,
    original_uuid: str,
    episode_set: frozenset[str],
) -> tuple[list[str], set[str], set[str]]:
    """Route each real fact edge to moved, citing-both or unsourced."""
    moved: list[str] = []
    citing_both: set[str] = set()
    unsourced: set[str] = set()
    for rel in relationships:
        if rel.get("type") != "RELATES_TO":
            continue
        route = _classify_fact_edge(
            rel, original_uuid=original_uuid, episodes=episode_set
        )
        if route == ASSERTION_STAYS:
            continue
        fact_uuid = str(_rel_properties(rel)["uuid"])
        if route == ASSERTION_MOVES:
            moved.append(fact_uuid)
        elif route == ASSERTION_CITES_BOTH:
            citing_both.add(fact_uuid)
        else:
            unsourced.add(fact_uuid)
    return moved, citing_both, unsourced


def _moved_mention_count(
    relationships: Iterable[dict[str, Any]], episode_set: frozenset[str]
) -> int:
    """Count incoming episode mentions whose episode moves with the split."""
    return sum(
        1
        for rel in relationships
        if _is_incoming_episode_mention(rel)
        and isinstance(rel.get("peer_uuid"), str)
        and _in_set(rel.get("peer_uuid"), episode_set)
    )


def _left_in_place_counts(
    relationships: Iterable[dict[str, Any]], *, original_uuid: str
) -> dict[str, int]:
    """Count relationships that stay on the original node, by type."""
    counts: dict[str, int] = {}
    for rel in relationships:
        rel_type = rel.get("type")
        if rel_type in ("MENTIONS", "RETENTION_SOURCE", "HAS_ASSERTION"):
            continue
        if rel_type == "RELATES_TO" and _is_real_fact_edge(rel, original_uuid):
            continue
        key = str(rel_type)
        counts[key] = counts.get(key, 0) + 1
    return counts


def plan_split(
    original: dict[str, Any],
    episodes: tuple[str, ...],
    *,
    assertions: Iterable[AssertionGrounding] = (),
) -> SplitPlan:
    """Build the fact, mention and assertion movement plan for a split."""
    original_uuid = str(original.get("uuid") or "")
    episode_set = frozenset(episodes or ())
    relationships = _relationships(original)
    moved_facts, citing_both, without_source = _tally_fact_edges(
        relationships, original_uuid=original_uuid, episode_set=episode_set
    )
    if len(moved_facts) > MAX_SPLIT_FACTS:
        raise SplitRefused(
            TOO_MANY, {"count": len(moved_facts), "limit": MAX_SPLIT_FACTS}
        )

    moved_keys, citing_keys, unsourced_keys = _route_source_keys(
        assertions, episodes
    )
    left_in_place = _left_in_place_counts(
        relationships, original_uuid=original_uuid
    )
    return SplitPlan(
        original_uuid=original_uuid,
        episode_uuids=tuple(episodes or ()),
        moved_fact_uuids=tuple(sorted(moved_facts)),
        facts_citing_both=tuple(sorted(citing_both)),
        facts_without_source=tuple(sorted(without_source)),
        moved_source_keys=tuple(sorted(moved_keys)),
        assertions_citing_both=tuple(sorted(citing_keys)),
        assertions_without_source=tuple(sorted(unsourced_keys)),
        left_in_place=tuple(sorted(left_in_place.items(), key=lambda item: item[0])),
        mentions_moved=_moved_mention_count(relationships, episode_set),
    )


# --------------------------------------------------------------------------- R8 snapshot

@dataclass(frozen=True)
class SplitSnapshot:
    name: str
    name_embedding: tuple[float, ...]
    labels: tuple[str, ...]


def _validated_name(name: object) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ms.SnapshotSchemaError(
            "split snapshot name must be a non-blank string"
        )
    return name


def _validated_labels(labels: object) -> tuple[str, ...]:
    if not isinstance(labels, (list, tuple, set, frozenset)):
        raise ms.SnapshotSchemaError(
            "split snapshot labels must be a collection of strings"
        )
    texts: list[str] = []
    for label in labels:
        if not isinstance(label, str):
            raise ms.SnapshotSchemaError("split snapshot labels must be strings")
        texts.append(label)
    normalized = tuple(sorted(set(texts)))
    if "Entity" not in normalized:
        raise ms.SnapshotSchemaError(
            "split snapshot labels must include Entity"
        )
    return normalized


def _embedding_entry(entry: object) -> float:
    """Validate one snapshot embedding entry as a number; return it as a float."""
    if isinstance(entry, bool) or not isinstance(entry, (int, float)):
        raise ms.SnapshotSchemaError(
            "split snapshot name_embedding entries must be numbers"
        )
    return float(entry)


def _builder_embedding(raw: object) -> tuple[float, ...]:
    if raw is None:
        raise SplitRefused(EMBEDDING_UNAVAILABLE, {"reason": "missing"})
    if not isinstance(raw, (list, tuple)):
        raise ms.SnapshotSchemaError(
            "split snapshot name_embedding must be a list of numbers"
        )
    if len(raw) == 0:
        raise SplitRefused(EMBEDDING_UNAVAILABLE, {"reason": "empty"})
    values: list[float] = []
    for entry in raw:
        value = _embedding_entry(entry)
        if not math.isfinite(value):
            raise SplitRefused(EMBEDDING_UNAVAILABLE, {"reason": "non_finite"})
        values.append(value)
    return tuple(values)


def _loader_embedding(raw: object) -> tuple[float, ...]:
    if not isinstance(raw, (list, tuple)) or len(raw) == 0:
        raise ms.SnapshotSchemaError(
            "split snapshot name_embedding must be a non-empty list of numbers"
        )
    values: list[float] = []
    for entry in raw:
        value = _embedding_entry(entry)
        if not math.isfinite(value):
            raise ms.SnapshotSchemaError(
                "split snapshot name_embedding entries must be finite"
            )
        values.append(value)
    return tuple(values)


def build_split_snapshot(
    *, name: str, name_embedding: object, labels: object
) -> dict[str, Any]:
    """Build a versioned, checksummed entity-split snapshot envelope."""
    validated_name = _validated_name(name)
    label_tuple = _validated_labels(labels)
    embedding = _builder_embedding(name_embedding)
    body = {
        "kind": SPLIT_SNAPSHOT_KIND,
        "name": validated_name,
        "name_embedding": list(embedding),
        "labels": list(label_tuple),
    }
    return {
        "schema_version": ms.SCHEMA_VERSION,
        "checksum": ms.compute_checksum(body),
        "body": body,
    }


def load_split_snapshot(snapshot: dict[str, Any]) -> SplitSnapshot:
    """Validate and load an entity-split snapshot, failing closed."""
    if not isinstance(snapshot, dict):
        raise ms.SnapshotSchemaError("split snapshot must be a mapping")
    body = ms.load_snapshot(snapshot)
    if body.get("kind") != SPLIT_SNAPSHOT_KIND:
        raise ms.SnapshotSchemaError(
            "split snapshot body has a missing or different kind"
        )
    name = _validated_name(body.get("name"))
    labels = _validated_labels(body.get("labels"))
    embedding = _loader_embedding(body.get("name_embedding"))
    return SplitSnapshot(name=name, name_embedding=embedding, labels=labels)


# --------------------------------------------------------------------------- R9 states

@dataclass(frozen=True)
class SplitState:
    original_present: bool
    new_node: str
    audit_recorded: bool

    def __post_init__(self) -> None:
        if not isinstance(self.new_node, str) or self.new_node not in _NEW_NODE_STATES:
            raise ValueError(f"unknown split new_node state {self.new_node!r}")


_SPLIT_BEFORE = (True, NEW_ABSENT, False)
_SPLIT_AFTER = (True, NEW_FROM_THIS_SPLIT, True)
_UNDO_BEFORE = (True, NEW_FROM_THIS_SPLIT, True)
_UNDO_AFTER = (True, NEW_ABSENT, False)


def classify_split_state(state: SplitState) -> str:
    """Classify the observed state of a split operation."""
    current = (state.original_present, state.new_node, state.audit_recorded)
    if current == _SPLIT_BEFORE:
        return STATE_BEFORE
    if current == _SPLIT_AFTER:
        return STATE_AFTER
    return STATE_DRIFT


def classify_split_undo_state(state: SplitState) -> str:
    """Classify the observed state of a split undo operation."""
    current = (state.original_present, state.new_node, state.audit_recorded)
    if current == _UNDO_BEFORE:
        return STATE_BEFORE
    if current == _UNDO_AFTER:
        return STATE_AFTER
    return STATE_DRIFT


def split_state_fingerprint(state: SplitState, *, op_id: str) -> str:
    """Checksum the three state fields plus op_id."""
    return ms.compute_checksum(
        {
            "op_id": str(op_id),
            "original_present": state.original_present,
            "new_node": state.new_node,
            "audit_recorded": state.audit_recorded,
        }
    )


# --------------------------------------------------------------------------- R10 audit

def build_split_audit_entry(
    *, op_id: str, new_uuid: str, at: str, plan: SplitPlan
) -> str:
    """Serialize one canonical split-audit entry for the original node."""
    payload = {
        "op_id": str(op_id),
        "new_uuid": str(new_uuid),
        "at": str(at),
        "episodes": len(plan.episode_uuids),
        "facts": len(plan.moved_fact_uuids),
        "assertions": len(plan.moved_source_keys),
    }
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )


def _matches_audit_op_id(entry: object, op_id: str) -> bool:
    if not isinstance(entry, str):
        return False
    try:
        parsed = json.loads(entry)
    except (TypeError, ValueError):
        return False
    return isinstance(parsed, dict) and parsed.get("op_id") == str(op_id)


def has_split_audit_entry(entries: list[str] | None, op_id: str) -> bool:
    """Whether any parsed audit entry has op_id as its op_id field."""
    if not entries:
        return False
    return any(_matches_audit_op_id(entry, op_id) for entry in entries)


def without_split_audit_entry(
    entries: list[str] | None, op_id: str
) -> list[str]:
    """Copy audit entries, dropping matches and keeping malformed ones as-is."""
    if not entries:
        return []
    return [
        entry for entry in entries if not _matches_audit_op_id(entry, op_id)
    ]


# --------------------------------------------------------------------------- R11 undo

@dataclass(frozen=True)
class SplitRecord:
    op_id: str
    original_uuid: str
    new_uuid: str
    episode_uuids: tuple[str, ...]
    moved_fact_uuids: tuple[str, ...]
    rebound_source_keys: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "episode_uuids", tuple(self.episode_uuids))
        object.__setattr__(self, "moved_fact_uuids", tuple(self.moved_fact_uuids))
        object.__setattr__(
            self, "rebound_source_keys", tuple(self.rebound_source_keys)
        )


@dataclass(frozen=True)
class UndoBlocker:
    reason: str
    uuids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "uuids", tuple(sorted(set(self.uuids))))


@dataclass(frozen=True)
class _NewRelationshipScan:
    mention_blocker: bool = False
    mention_uuids: tuple[str, ...] = ()
    fact_blocker: bool = False
    fact_uuids: tuple[str, ...] = ()
    fact_at_original_uuids: tuple[str, ...] = ()
    retention_blocker: bool = False
    unknown_types: tuple[str, ...] = ()


def _new_is_protected(props: dict[str, Any]) -> bool:
    if props.get("user_flagged"):
        return True
    if props.get("memory_retired"):
        return True
    status = str(props.get("conflict_status") or "").strip().lower()
    return status in _PROTECTED_CONFLICT_STATES


@dataclass
class _ScanState:
    original_uuid: str
    episode_set: frozenset[str]
    moved_set: frozenset[str]
    mention_blocker: bool = False
    mention_uuids: set[str] = field(default_factory=set)
    fact_blocker: bool = False
    fact_uuids: set[str] = field(default_factory=set)
    at_original: set[str] = field(default_factory=set)
    retention_blocker: bool = False
    unknown_types: set[str] = field(default_factory=set)


def _scan_mention(state: _ScanState, rel: dict[str, Any]) -> None:
    if not _is_incoming_episode_mention(rel):
        state.unknown_types.add("MENTIONS")
        return
    peer = rel.get("peer_uuid")
    if isinstance(peer, str) and peer in state.episode_set:
        return
    state.mention_blocker = True
    if isinstance(peer, str) and peer:
        state.mention_uuids.add(peer)


def _scan_fact(state: _ScanState, rel: dict[str, Any]) -> None:
    uuid = _rel_properties(rel).get("uuid")
    if not isinstance(uuid, str) or uuid == "":
        state.fact_blocker = True
        return
    if uuid not in state.moved_set:
        state.fact_blocker = True
        state.fact_uuids.add(uuid)
        return
    if rel.get("peer_uuid") == state.original_uuid:
        state.at_original.add(uuid)


def _scan_retention(state: _ScanState, rel: dict[str, Any]) -> None:
    peer = rel.get("peer_uuid")
    if not (isinstance(peer, str) and peer in state.episode_set):
        state.retention_blocker = True


def _scan_new_relationships(
    new: dict[str, Any], record: SplitRecord
) -> _NewRelationshipScan:
    state = _ScanState(
        original_uuid=record.original_uuid,
        episode_set=frozenset(record.episode_uuids),
        moved_set=frozenset(record.moved_fact_uuids),
    )
    for rel in _relationships(new):
        rel_type = rel.get("type")
        if rel_type == "MENTIONS":
            _scan_mention(state, rel)
        elif rel_type == "RELATES_TO":
            _scan_fact(state, rel)
        elif rel_type == "RETENTION_SOURCE":
            _scan_retention(state, rel)
        elif rel_type != "HAS_ASSERTION":
            state.unknown_types.add(str(rel_type))
    return _NewRelationshipScan(
        mention_blocker=state.mention_blocker,
        mention_uuids=tuple(sorted(state.mention_uuids)),
        fact_blocker=state.fact_blocker,
        fact_uuids=tuple(sorted(state.fact_uuids)),
        fact_at_original_uuids=tuple(sorted(state.at_original)),
        retention_blocker=state.retention_blocker,
        unknown_types=tuple(sorted(state.unknown_types)),
    )


def _unrebound_assertion_keys(
    new_assertion_source_keys: Iterable[str] | None,
    rebound_source_keys: Iterable[str],
) -> tuple[str, ...]:
    rebound = set(rebound_source_keys)
    return tuple(
        sorted(
            {
                key
                for key in (new_assertion_source_keys or ())
                if key not in rebound
            }
        )
    )


def _missing_node_blockers(
    original: dict[str, Any] | None, new: dict[str, Any] | None
) -> list[UndoBlocker]:
    blockers: list[UndoBlocker] = []
    if original is None:
        blockers.append(UndoBlocker("original_missing"))
    if new is None:
        blockers.append(UndoBlocker("new_missing"))
    return blockers


def _node_blockers(
    original: dict[str, Any], new: dict[str, Any], record: SplitRecord
) -> list[UndoBlocker]:
    original_props = _node_properties(original)
    new_props = _node_properties(new)
    blockers: list[UndoBlocker] = []
    if (
        new_props.get("split_from") != record.original_uuid
        or new_props.get("split_by_op") != record.op_id
    ):
        blockers.append(UndoBlocker("not_from_this_split"))
    if not has_split_audit_entry(
        original_props.get("split_audit"), record.op_id
    ):
        blockers.append(UndoBlocker("split_not_recorded"))
    if new_props.get("merged_from"):
        blockers.append(UndoBlocker("new_has_absorbed"))
    if new_props.get("split_audit"):
        blockers.append(UndoBlocker("new_was_split"))
    if _new_is_protected(new_props):
        blockers.append(UndoBlocker("new_is_protected"))
    return blockers


def _scan_blockers(scan: _NewRelationshipScan) -> list[UndoBlocker]:
    blockers: list[UndoBlocker] = []
    if scan.mention_blocker:
        blockers.append(UndoBlocker("new_mention", scan.mention_uuids))
    if scan.fact_blocker:
        blockers.append(UndoBlocker("new_fact", scan.fact_uuids))
    if scan.fact_at_original_uuids:
        blockers.append(
            UndoBlocker("fact_points_at_original", scan.fact_at_original_uuids)
        )
    if scan.retention_blocker:
        blockers.append(UndoBlocker("new_retention"))
    return blockers


def _unknown_relationship_blockers(
    scan: _NewRelationshipScan,
) -> list[UndoBlocker]:
    if not scan.unknown_types:
        return []
    return [UndoBlocker("new_relationship", scan.unknown_types)]


def undo_blockers(
    record: SplitRecord,
    *,
    original: dict[str, Any] | None,
    new: dict[str, Any] | None,
    new_assertion_source_keys: Iterable[str] | None,
) -> tuple[UndoBlocker, ...]:
    """All reasons an undo of this split is blocked, in fixed order."""
    if original is None or new is None:
        return tuple(_missing_node_blockers(original, new))

    scan = _scan_new_relationships(new, record)
    blockers = _node_blockers(original, new, record)
    blockers.extend(_scan_blockers(scan))
    assertion_keys = _unrebound_assertion_keys(
        new_assertion_source_keys, record.rebound_source_keys
    )
    if assertion_keys:
        blockers.append(UndoBlocker("new_assertion", assertion_keys))
    blockers.extend(_unknown_relationship_blockers(scan))
    regained = (
        _incoming_episode_mentions(original)
        & _incoming_episode_mentions(new)
        & set(record.episode_uuids)
    )
    if regained:
        blockers.append(
            UndoBlocker("original_regained_mention", tuple(sorted(regained)))
        )
    return tuple(blockers)


def check_undo_allowed(
    record: SplitRecord,
    *,
    original: dict[str, Any] | None,
    new: dict[str, Any] | None,
    new_assertion_source_keys: Iterable[str] | None,
) -> None:
    """Raise undo_blocked when any undo blocker exists."""
    blockers = undo_blockers(
        record,
        original=original,
        new=new,
        new_assertion_source_keys=new_assertion_source_keys,
    )
    if not blockers:
        return
    raise SplitRefused(
        UNDO_BLOCKED,
        {
            "blockers": [
                {"reason": blocker.reason, "uuids": list(blocker.uuids)}
                for blocker in blockers
            ]
        },
    )
