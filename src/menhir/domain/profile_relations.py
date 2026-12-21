"""Build one entity's relations from its facts, its self-anchored text, and mention roles.

Turns the ``Fact``/``PastFact`` rows already assembled on an entity profile into a
flat list of :class:`Relation` views. A fact is attributed to the profiled entity
only when that uuid is exactly one of its two endpoints; the *other* endpoint
becomes the relation's ``other_*`` side. Relation names go through
:func:`menhir.domain.relation_kinds.classify_relation` with the endpoint kinds (the
profiled side from the caller, the other side from ``other_kinds``); unclassified
names are kept only when the pair is person-ish.

When the name does not classify and the fact runs between the profiled entity and a
self entity, the fact *text* is consulted: an exact first-person ``<owner> <role>``
mention (see :func:`menhir.domain.relation_said.find_relations`) that yields exactly
one role is classified with
:func:`menhir.domain.relation_kinds.classify_role_word`.

Mention roles (``build_mention_relations``) contribute self-anchored relations that
carry no fact edge. ``merge_mention_relations`` folds a mention relation into the fact
relation it agrees with (same other entity, label and holder) as ``source="mention+fact"``
and keeps both when they disagree. ``order_and_cap`` sorts the combined list
deterministically (mention-derived before fact-derived) and applies a cap.
``build_relations`` wires the four together.
Pure and offline: no IO, no graph. Callers pass already-capped fact lists; this
``episodes`` tuple to ``max_episodes``). ``episodes`` comes from the fact's own
``episodes`` sequence (``r.episodes`` on the row), capped to ``max_episodes``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from menhir.domain.relation_kinds import classify_relation, classify_role_word
from menhir.domain.relation_said import find_relations

#: Fallback cap on a relation's supporting-episode tuple when the caller does not pass one.
DEFAULT_MAX_EPISODES = 10

#: Default cap on the number of relations ``order_and_cap``/``build_relations`` keep.
DEFAULT_MAX_RELATIONS = 50

#: Raw-name prefix for an unclassified relation (``other:WORKS_ON``).
_OTHER_LABEL_PREFIX = "other:"


@dataclass(frozen=True)
class Relation:
    """One fact-derived relation, oriented between the profiled entity and the other side."""

    kind: str
    role: str | None
    label: str
    holder_is_self_entity: bool
    other_uuid: str
    other_name: str
    to_self: bool
    current: bool
    source: str
    fact_uuid: str
    raw: str
    since: str | None
    until: str | None
    attribution: str | None
    episodes: tuple[str, ...] = ()


def _text(value: object) -> str:
    return "" if value is None else str(value)


def _side_kind(side_uuid: str, *, entity_uuid: str, entity_kind: str | None,
               other_kinds: Mapping[str, str]) -> str | None:
    """The kind of an endpoint: the profiled entity's own kind, else ``other_kinds``."""
    if side_uuid == entity_uuid:
        return entity_kind
    return other_kinds.get(side_uuid)


def _fact_episodes(fact: object, max_episodes: int) -> tuple[str, ...]:
    """Distinct supporting-episode uuids on ``fact``, in order, capped at ``max_episodes``.

    ``Fact``/``PastFact`` carry ``episodes`` (``r.episodes``), so this reads that sequence
    and returns ``()`` when it is absent or empty.
    """
    raw = getattr(fact, "episodes", None) or ()
    seen: set[str] = set()
    episodes: list[str] = []
    for item in raw:
        episode = _text(item)
        if not episode or episode in seen:
            continue
        seen.add(episode)
        episodes.append(episode)
        if len(episodes) >= max_episodes:
            break
    return tuple(episodes)


def _unclassified_allowed(self_kind: str | None, other_kind: str | None) -> bool:
    """Whether an unclassified name is kept: any person endpoint, or an unknown one."""
    return self_kind == "person" or other_kind == "person" or self_kind is None or other_kind is None


def _fact_relation(
    fact: object,
    *,
    kind: str,
    role: str | None,
    label: str,
    holder_is_self_entity: bool,
    other_uuid: str,
    other_name: str,
    self_uuids: frozenset[str],
    current: bool,
    raw: str,
    max_episodes: int,
) -> Relation:
    """Assemble one fact-derived ``Relation`` from its already-resolved parts."""
    return Relation(
        kind=kind,
        role=role,
        label=label,
        holder_is_self_entity=holder_is_self_entity,
        other_uuid=other_uuid,
        other_name=other_name,
        to_self=other_uuid in self_uuids,
        current=current,
        source="fact",
        fact_uuid=_text(getattr(fact, "uuid", None)),
        raw=raw,
        since=getattr(fact, "valid_at", None),
        until=getattr(fact, "changed_at", None) if not current else None,
        attribution=getattr(fact, "attribution", None),
        episodes=_fact_episodes(fact, max_episodes),
    )


def _text_fallback_relation(
    fact: object,
    *,
    entity_uuid: str,
    source_uuid: str,
    target_uuid: str,
    to_self_side: bool,
    self_uuids: frozenset[str],
    current: bool,
    raw: str,
    max_episodes: int,
) -> Relation | None:
    """The first-person text fallback relation, or ``None`` when it does not apply.

    Applies only to a fact that runs between the profiled entity and a self entity and
    whose text yields exactly one role word. The holder is the NON-self endpoint.
    """
    other_uuid = source_uuid if to_self_side else target_uuid
    if (entity_uuid in self_uuids) == (other_uuid in self_uuids):
        return None
    roles = find_relations(_text(getattr(fact, "text", None)))
    if len(roles) != 1:
        return None
    role_cls = classify_role_word(next(iter(roles)))
    if role_cls is None:
        return None
    profiled_is_non_self = entity_uuid not in self_uuids
    kind = role_cls.kind
    role = role_cls.role
    label = f"family:{role}" if kind == "family" else kind
    holder_is_self_entity = (
        profiled_is_non_self if role_cls.holder == "source" else not profiled_is_non_self
    )
    if to_self_side:
        other_uuid = source_uuid
        other_name = _text(getattr(fact, "source_name", None))
    else:
        other_uuid = target_uuid
        other_name = _text(getattr(fact, "target_name", None))
    return _fact_relation(
        fact,
        kind=kind,
        role=role,
        label=label,
        holder_is_self_entity=holder_is_self_entity,
        other_uuid=other_uuid,
        other_name=other_name,
        self_uuids=self_uuids,
        current=current,
        raw=raw,
        max_episodes=max_episodes,
    )


def _relation_for(
    fact: object,
    *,
    entity_uuid: str,
    entity_kind: str | None,
    other_kinds: Mapping[str, str],
    self_uuids: frozenset[str],
    current: bool,
    max_episodes: int,
) -> Relation | None:
    """One fact's relation from ``entity_uuid``'s side, or ``None`` when it is not kept."""
    raw = _text(getattr(fact, "relation", None))
    if not raw:
        return None
    source_uuid = _text(getattr(fact, "source_uuid", None))
    target_uuid = _text(getattr(fact, "target_uuid", None))
    if entity_uuid == source_uuid:
        to_self_side = False
    elif entity_uuid == target_uuid:
        to_self_side = True
    else:
        return None

    source_kind = _side_kind(source_uuid, entity_uuid=entity_uuid, entity_kind=entity_kind,
                             other_kinds=other_kinds)
    target_kind = _side_kind(target_uuid, entity_uuid=entity_uuid, entity_kind=entity_kind,
                             other_kinds=other_kinds)
    cls = classify_relation(raw, source_kind=source_kind, target_kind=target_kind)

    if cls is None:
        self_kind = source_kind if not to_self_side else target_kind
        other_kind = target_kind if not to_self_side else source_kind
        fallback = _text_fallback_relation(
            fact, entity_uuid=entity_uuid, source_uuid=source_uuid, target_uuid=target_uuid,
            to_self_side=to_self_side, self_uuids=self_uuids, current=current, raw=raw,
            max_episodes=max_episodes,
        )
        if fallback is not None:
            return fallback
        if not _unclassified_allowed(self_kind, other_kind):
            return None
        kind = "other"
        role = None
        label = f"{_OTHER_LABEL_PREFIX}{raw}"
        holder_is_self_entity = not to_self_side
    else:
        kind = cls.kind
        role = cls.role
        label = f"family:{role}" if kind == "family" else kind
        holder_is_self_entity = (not to_self_side) if cls.holder == "source" else to_self_side

    if to_self_side:
        other_uuid = source_uuid
        other_name = _text(getattr(fact, "source_name", None))
    else:
        other_uuid = target_uuid
        other_name = _text(getattr(fact, "target_name", None))

    return _fact_relation(
        fact,
        kind=kind,
        role=role,
        label=label,
        holder_is_self_entity=holder_is_self_entity,
        other_uuid=other_uuid,
        other_name=other_name,
        self_uuids=self_uuids,
        current=current,
        raw=raw,
        max_episodes=max_episodes,
    )


def build_fact_relations(
    *,
    entity_uuid: str,
    entity_kind: str | None,
    facts: Iterable[object],
    past_facts: Iterable[object],
    other_kinds: Mapping[str, str],
    self_uuids: frozenset[str],
    max_episodes: int = DEFAULT_MAX_EPISODES,
) -> list[Relation]:
    """Build the profiled entity's fact relations from current then past facts.

    Current facts produce ``current=True`` relations with ``until=None``; past facts
    produce ``current=False`` relations whose ``until`` is the past fact's
    ``changed_at``. A fact is skipped unless ``entity_uuid`` is exactly one endpoint
    and the relation name is non-empty. Unclassified names are kept only when either
    endpoint kind is ``person`` or unknown. The output is neither sorted nor capped.
    """
    relations: list[Relation] = []
    for fact in facts:
        relation = _relation_for(
            fact, entity_uuid=entity_uuid, entity_kind=entity_kind, other_kinds=other_kinds,
            self_uuids=self_uuids, current=True, max_episodes=max_episodes,
        )
        if relation is not None:
            relations.append(relation)
    for past_fact in past_facts:
        relation = _relation_for(
            past_fact, entity_uuid=entity_uuid, entity_kind=entity_kind, other_kinds=other_kinds,
            self_uuids=self_uuids, current=False, max_episodes=max_episodes,
        )
        if relation is not None:
            relations.append(relation)
    return relations


def build_mention_relations(
    *,
    mention_roles: Iterable[str],
    self_uuids: frozenset[str],
    anchored_self_uuid: str | None,
    self_name: str = "the user",
) -> list[Relation]:
    """Build self-anchored relations from bare mention role words.

    Each distinct role word (casefolded, sorted for determinism) is mapped by
    :func:`menhir.domain.relation_kinds.classify_role_word`; unknown words are skipped.
    A kept word yields one ``Relation`` to ``anchored_self_uuid`` with ``to_self=True``,
    ``holder_is_self_entity=True``, ``source="mention"`` and no fact edge. The anchor is
    the caller's anchored self uuid, never a pick from ``self_uuids``; ``None`` (or empty
    ``self_uuids``) yields ``[]``. Agreement with fact relations is resolved later by
    :func:`merge_mention_relations`.
    """
    if not self_uuids or anchored_self_uuid is None:
        return []
    self_uuid = anchored_self_uuid
    relations: list[Relation] = []
    seen_words: set[str] = set()
    for raw_role in mention_roles:
        word = _text(raw_role).casefold()
        if not word or word in seen_words:
            continue
        seen_words.add(word)
        cls = classify_role_word(word)
        if cls is None:
            continue
        label = f"family:{cls.role}" if cls.kind == "family" else cls.kind
        relations.append(Relation(
            kind=cls.kind,
            role=cls.role,
            label=label,
            holder_is_self_entity=True,
            other_uuid=self_uuid,
            other_name=self_name,
            to_self=True,
            current=True,
            source="mention",
            fact_uuid="",
            raw=word,
            since=None,
            until=None,
            attribution=None,
            episodes=(),
        ))
    relations.sort(key=lambda relation: relation.raw.casefold())
    return relations


def _is_mention_derived(relation: Relation) -> bool:
    """True when the relation came (at least partly) from a mention role word."""
    return relation.source.startswith("mention")


def _agrees_with_fact(mention: Relation, fact: Relation) -> bool:
    """True when a mention relation and a fact relation describe the same relation."""
    return (
        mention.other_uuid == fact.other_uuid
        and mention.label == fact.label
        and mention.holder_is_self_entity == fact.holder_is_self_entity
    )


def _merged_mention_fact(mention: Relation, fact: Relation) -> Relation:
    """One relation for an agreeing mention/fact pair: the fact's data, both sources."""
    return replace(
        fact,
        source="mention+fact",
        current=fact.current,
        to_self=fact.to_self,
    )


def merge_mention_relations(
    fact_relations: Sequence[Relation], mention_relations: Sequence[Relation]
) -> list[Relation]:
    """Fold mention relations into the fact relations they agree with.

    A mention relation that agrees with a fact relation on ``other_uuid``, ``label`` and
    ``holder_is_self_entity`` is merged into it: one relation survives with
    ``source="mention+fact"`` and the fact's ``fact_uuid``/``raw``/``since``/``until``/
    ``attribution``/``episodes``/``current``/``to_self``. A mention relation that
    disagrees (different label or holder) is kept alongside the fact relation.
    """
    merged = list(fact_relations)
    for mention in mention_relations:
        index = next(
            (
                i for i, fact in enumerate(merged)
                if not _is_mention_derived(fact) and _agrees_with_fact(mention, fact)
            ),
            None,
        )
        if index is None:
            merged.append(mention)
        else:
            merged[index] = _merged_mention_fact(mention, merged[index])
    return merged


def _order_key(relation: Relation) -> tuple[bool, bool, int, str, str, str]:
    """Sort key: current, to_self, mention-derived first, then kind, name, label."""
    return (
        not relation.current,
        not relation.to_self,
        0 if _is_mention_derived(relation) else 1,
        relation.kind,
        relation.other_name.casefold(),
        relation.label,
    )


def order_and_cap(
    relations: Sequence[Relation], max_relations: int = DEFAULT_MAX_RELATIONS
) -> tuple[tuple[Relation, ...], bool]:
    """Sort ``relations`` deterministically and cap them, reporting whether any were dropped.

    Sort key: ``(not current, not to_self, source rank, kind, other_name.casefold(), label)``
    where a source starting with ``"mention"`` ranks before a fact source; stable so equal
    keys keep their input order. ``max_relations`` bounds the kept tuple; the returned bool
    is ``True`` when at least one relation was dropped.
    """
    ordered = sorted(relations, key=_order_key)
    truncated = len(ordered) > max_relations
    return tuple(ordered[:max_relations]), truncated


def build_relations(
    *,
    entity_uuid: str,
    entity_kind: str | None,
    facts: Iterable[object],
    past_facts: Iterable[object],
    other_kinds: Mapping[str, str],
    self_uuids: frozenset[str],
    mention_roles: Iterable[str],
    anchored_self_uuid: str | None,
    max_relations: int = DEFAULT_MAX_RELATIONS,
    max_episodes: int = DEFAULT_MAX_EPISODES,
) -> tuple[tuple[Relation, ...], bool]:
    """Build, order and cap one entity's relations: fact relations merged with mentions.

    Mention relations that agree with a fact relation are folded into it as
    ``source="mention+fact"``; disagreeing ones are kept alongside. Mention relations
    anchor on ``anchored_self_uuid`` (``None`` -> no mention relations). Returns
    ``(rels, truncated)`` where ``rels`` is the ordered, capped tuple and
    ``truncated`` is ``True`` when ``order_and_cap`` dropped anything.
    """
    facts_list = list(facts)
    past_facts_list = list(past_facts)
    fact_relations = build_fact_relations(
        entity_uuid=entity_uuid,
        entity_kind=entity_kind,
        facts=facts_list,
        past_facts=past_facts_list,
        other_kinds=other_kinds,
        self_uuids=self_uuids,
        max_episodes=max_episodes,
    )
    mention_relations = build_mention_relations(
        mention_roles=mention_roles, self_uuids=self_uuids,
        anchored_self_uuid=anchored_self_uuid,
    )
    relations = merge_mention_relations(fact_relations, mention_relations)
    return order_and_cap(relations, max_relations=max_relations)


__all__ = [
    "DEFAULT_MAX_EPISODES",
    "DEFAULT_MAX_RELATIONS",
    "Relation",
    "build_fact_relations",
    "build_mention_relations",
    "build_relations",
    "merge_mention_relations",
    "order_and_cap",
]
