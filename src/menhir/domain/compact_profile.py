"""Compact projection of an entity profile for token-bounded recall.

Pure and offline: takes an already-scrubbed :class:`EntityProfile` and keeps only
the parts a recall caller needs, under its own small caps. The profile itself
applies the full caps; this module only *selects* from what the profile already
holds, so it never re-reads and never needs the graph.

Caps (the one place, :data:`MAX_COMPACT_NAMES` etc.): names top 3 excluding the
profile's own name, current relations top 5 with ``to_self`` first, current typed
values top 5 (attribute, value, latest change kind and ``changed_at``), and the
top 3 current facts that replaced something (their text plus the replaced text).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from menhir.domain.entity_profile import EntityProfile, Fact, NameCount, ValueView

#: Compact caps, stricter than the profile's own caps.
MAX_COMPACT_NAMES = 3
MAX_COMPACT_RELATIONS = 5
MAX_COMPACT_STATE = 5
MAX_COMPACT_FACTS = 3


@dataclass(frozen=True)
class CompactRelation:
    """One relation, flattened to the fields a compact caller reads."""

    kind: str
    label: str
    other_name: str
    to_self: bool
    holder_is_self_entity: bool


@dataclass(frozen=True)
class CompactState:
    """One current typed value, with its latest change kind, date and previous value."""

    attribute: str
    value: Any
    change_kind: str | None
    changed_at: str | None
    previous_value: Any = None


@dataclass(frozen=True)
class CompactFact:
    """One current fact that replaced something: its text and the replaced text."""

    text: str
    replaced_text: str | None


@dataclass(frozen=True)
class CompactProfile:
    """The compact view: names, current relations, current state, replaced facts."""

    uuid: str
    name: str
    kind: str | None
    names: tuple[str, ...]
    relations: tuple[CompactRelation, ...]
    state: tuple[CompactState, ...]
    facts: tuple[CompactFact, ...]
    disputed: bool
    state_incomplete: bool


def _compact_names(profile: EntityProfile) -> tuple[str, ...]:
    """Top ``MAX_COMPACT_NAMES`` names by count, never the profile's own name."""
    other_names: list[NameCount] = [n for n in profile.names if n.name != profile.name]
    # ``profile.names`` is already ordered most-used first, then name; keep that stable order.
    return tuple(n.name for n in other_names[:MAX_COMPACT_NAMES])


def _compact_relations(profile: EntityProfile) -> tuple[CompactRelation, ...]:
    """Current relations only, ``to_self`` first (stable), capped at ``MAX_COMPACT_RELATIONS``."""
    current = [r for r in profile.relations if r.current]
    first = [r for r in current if r.to_self]
    rest = [r for r in current if not r.to_self]
    kept = (first + rest)[:MAX_COMPACT_RELATIONS]
    return tuple(
        CompactRelation(
            kind=r.kind,
            label=r.label,
            other_name=r.other_name,
            to_self=r.to_self,
            holder_is_self_entity=r.holder_is_self_entity,
        )
        for r in kept
    )


def _latest_change(value: ValueView) -> tuple[str | None, str | None, Any]:
    """The latest change's ``(kind, changed_at, previous_value)`` (newest first)."""
    if not value.changes:
        return None, None, None
    latest = value.changes[0]
    return latest.kind, latest.changed_at, latest.previous_value


def _compact_state(profile: EntityProfile) -> tuple[CompactState, ...]:
    """Current typed values, top ``MAX_COMPACT_STATE``, each with its latest change."""
    state: list[CompactState] = []
    for value in profile.values[:MAX_COMPACT_STATE]:
        kind, changed_at, previous_value = _latest_change(value)
        state.append(CompactState(
            attribute=value.attribute, value=value.value,
            change_kind=kind, changed_at=changed_at, previous_value=previous_value,
        ))
    return tuple(state)


def _replaced_text(fact: Fact) -> str | None:
    """The text of the newest fact this fact replaced, or ``None`` when it replaced none."""
    if not fact.replaces:
        return None
    return fact.replaces[0].text


def _compact_facts(profile: EntityProfile) -> tuple[CompactFact, ...]:
    """Top ``MAX_COMPACT_FACTS`` current facts that replaced something, in profile order."""
    facts: list[CompactFact] = []
    for fact in profile.facts:
        if not fact.replaces:
            continue
        facts.append(CompactFact(text=fact.text, replaced_text=_replaced_text(fact)))
        if len(facts) >= MAX_COMPACT_FACTS:
            break
    return tuple(facts)


def _is_disputed(profile: EntityProfile) -> bool:
    """True when any shown fact or any shown value is disputed."""
    if profile.disputed_facts or profile.disputed_values:
        return True
    return any(fact.disputed for fact in profile.facts)


def compact_profile(profile: EntityProfile) -> CompactProfile:
    """Project an already-scrubbed ``EntityProfile`` to its compact form.

    Pure: reads only ``profile`` and returns a frozen :class:`CompactProfile`. No
    text is scrubbed here (the input is already scrubbed); no facts, relations or
    values are read from the graph.
    """
    return CompactProfile(
        uuid=profile.uuid,
        name=profile.name,
        kind=profile.kind,
        names=_compact_names(profile),
        relations=_compact_relations(profile),
        state=_compact_state(profile),
        facts=_compact_facts(profile),
        disputed=_is_disputed(profile),
        state_incomplete=profile.state_incomplete,
    )


def _relation_payload(relation: CompactRelation) -> dict[str, Any]:
    return {
        "kind": relation.kind,
        "label": relation.label,
        "other_name": relation.other_name,
        "to_self": relation.to_self,
        "holder_is_self_entity": relation.holder_is_self_entity,
    }


def _state_payload(state: CompactState) -> dict[str, Any]:
    return {
        "attribute": state.attribute,
        "value": state.value,
        "change_kind": state.change_kind,
        "changed_at": state.changed_at,
        "previous_value": state.previous_value,
    }


def _fact_payload(fact: CompactFact) -> dict[str, Any]:
    return {"text": fact.text, "replaced_text": fact.replaced_text}


def compact_payload(compact: CompactProfile) -> dict[str, Any]:
    """Plain-dict form of a :class:`CompactProfile`, with tuples rendered as lists."""
    return {
        "uuid": compact.uuid,
        "name": compact.name,
        "kind": compact.kind,
        "names": list(compact.names),
        "relations": [_relation_payload(r) for r in compact.relations],
        "state": [_state_payload(s) for s in compact.state],
        "facts": [_fact_payload(f) for f in compact.facts],
        "disputed": compact.disputed,
        "state_incomplete": compact.state_incomplete,
    }


__all__ = [
    "MAX_COMPACT_FACTS",
    "MAX_COMPACT_NAMES",
    "MAX_COMPACT_RELATIONS",
    "MAX_COMPACT_STATE",
    "CompactFact",
    "CompactProfile",
    "CompactRelation",
    "CompactState",
    "compact_payload",
    "compact_profile",
]
