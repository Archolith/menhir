"""List the SPLIT SUGGESTIONS for one person: two roles that cannot both be true.

A split suggestion proposes that one stored identity is really two people. It is raised from the
self-relation evidence of a person -- the ``r`` role words on their MENTIONS surfaces and the
profile facts that run between them and the user's self entity -- and judged by
:func:`menhir.domain.relation_conflicts.find_relation_conflicts`: a family role against a work
role needs disjoint episodes, two incompatible kin roles conflict outright.

This service is the read surface over that evidence. ``list_split_suggestions`` reads the
evidence once, groups it per person, keeps only the statements where the person is X OF the user
(never where the user is the holder), and lists the conflicting pairs an operator has not already
dismissed.

Invariants this module enforces:

* I5 -- a suggestion is only ever raised inside one silo: a fact counts only when its self endpoint
  is the self entity of THAT person's own namespace, so two silos with the same person name and
  the same self are never joined, even for an unscoped caller.
* I7 -- every read is bounded, and listing mutates nothing.
* I8 -- nothing here changes default behaviour until a caller invokes it.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any, Protocol

from menhir.domain.entity_profile import classify_facts
from menhir.domain.profile_relations import build_fact_relations
from menhir.domain.relation_conflicts import RoleEvidence, find_relation_conflicts
from menhir.domain.relation_kinds import classify_role_word
from menhir.domain.self_identity import (
    inferred_self_uuid_for_namespace,
    self_uuid_for_namespace,
)
from menhir.infrastructure.split_suggestion_decisions import (
    SAME_PERSON,
    SplitSuggestionDecisionStore,
)
from menhir.services.merge_proposal_service import (
    MAX_LIST_LIMIT,
    PERSON_KIND,
    _normalized_namespaces,
    _resolve_visible_persons,
    _short_profile,
)

logger = logging.getLogger(__name__)

#: Fixed cap on the self-relation evidence a single ``list_split_suggestions`` call reads.
#: The read reports ``sampled`` when it hit this cap, so the caller never reads a sampled scan as
#: an exact (or empty) answer.
EVIDENCE_CAP = 2000

#: How many supporting-episode uuids each side of a listed conflict shows.
MAX_EPISODE_UUIDS = 10

#: Episode cap handed to ``build_fact_relations``: large enough that a fact's own supporting
#: episodes are never cut at the profile default of 10 before the conflict detector sees them.
_FACT_MAX_EPISODES = 1_000_000

#: Relation kinds that name a relation to the user; ``friend`` and everything else is ignored.
_KIN_KINDS: frozenset[str] = frozenset({"family", "partner"})
_WORK_KINDS: frozenset[str] = frozenset({"coworker", "manager_of"})


class SplitSuggestionGraphAdapter(Protocol):
    """The graph surface this service reads directly.

    The short profiles also use the entity-profile reads (see ``read_entity_brief``).
    """

    def fetch_self_relation_evidence(
        self, *, namespace: str | None, limit: int,
        entity_uuids: list[str] | None = None,
    ) -> dict[str, Any]: ...

    def fetch_entity_kinds(self, uuids: list[str], namespace: str | None) -> dict[str, str]: ...

    def fetch_node_namespaces(self, uuids: list[str]) -> dict[str, str]: ...


def _utc_now() -> datetime:
    """The current UTC time, aware, for the fact liveness comparison."""
    return datetime.now(timezone.utc)


def _self_uuids_for(namespace: str) -> frozenset[str]:
    """The two self entity uuids of one silo: the anchored and the inferred self."""
    return frozenset({
        self_uuid_for_namespace(namespace),
        inferred_self_uuid_for_namespace(namespace),
    })


def _label_for(kind: str, role: str | None) -> str | None:
    """The conflict label of one classified relation kind, or None when it is not evidence.

    ``family``/``partner`` become ``family:<role>``/``partner:<role>`` (skipped when the role is
    missing); ``coworker``/``manager_of`` are their own label; ``friend`` and every other kind is
    ignored.
    """
    if kind in _KIN_KINDS:
        return f"{kind}:{role}" if role else None
    if kind in _WORK_KINDS:
        return kind
    return None


def _person_uuids(mentions: Sequence[dict[str, Any]], facts: Sequence[dict[str, Any]]) -> list[str]:
    """Every person named by the evidence: mention entities plus each fact's non-self endpoint."""
    uuids: list[str] = []
    seen: set[str] = set()
    for row in mentions:
        uuid = str(row.get("entity_uuid") or "")
        if uuid and uuid not in seen:
            seen.add(uuid)
            uuids.append(uuid)
    for row in facts:
        source = str(row.get("source_uuid") or "")
        target = str(row.get("target_uuid") or "")
        for uuid in (source, target):
            if uuid and uuid not in seen:
                seen.add(uuid)
                uuids.append(uuid)
    return uuids


def _fact_person(row: dict[str, Any], self_uuids: frozenset[str]) -> str | None:
    """The non-self endpoint of a fact row, or None when it does not run to a self entity.

    A fact counts only when exactly one endpoint is one of the person's own silo's self uuids.
    """
    source = str(row.get("source_uuid") or "")
    target = str(row.get("target_uuid") or "")
    source_self = source in self_uuids
    target_self = target in self_uuids
    if source_self == target_self:
        return None
    return target if source_self else source


def _facts_by_person(
    facts: Sequence[dict[str, Any]], namespaces: dict[str, str]
) -> dict[str, list[dict[str, Any]]]:
    """Each person's fact rows, keeping only facts anchored on that person's own silo's self."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in facts:
        source = str(row.get("source_uuid") or "")
        target = str(row.get("target_uuid") or "")
        for uuid in (source, target):
            namespace = namespaces.get(uuid)
            if namespace is None:
                continue
            if _fact_person(row, _self_uuids_for(namespace)) != uuid:
                continue
            grouped.setdefault(uuid, []).append(row)
            break
    return grouped


def _fact_labels(
    person: str, rows: Sequence[dict[str, Any]], namespace: str
) -> dict[str, set[str]]:
    """``label -> episodes`` for one person's current fact rows (X OF the user only).

    Facts are classified current/past first (ended, past and not-yet-started facts are ignored), then turned into
    relations from the person's side. A relation is kept only when it points at the user's self
    entity AND the person holds the role; where the user is the holder it is dropped.
    """
    if not rows:
        return {}
    self_uuids = _self_uuids_for(namespace)
    current, _upcoming, _past = classify_facts(
        rows, now=_utc_now(), visible_by_uuid={str(row.get("uuid") or ""): row for row in rows}
    )
    relations = build_fact_relations(
        entity_uuid=person,
        entity_kind=PERSON_KIND,
        facts=current,
        past_facts=[],
        other_kinds={uuid: PERSON_KIND for uuid in self_uuids},
        self_uuids=self_uuids,
        max_episodes=_FACT_MAX_EPISODES,
    )
    labels: dict[str, set[str]] = {}
    for relation in relations:
        if not (relation.to_self and relation.holder_is_self_entity):
            continue
        label = _label_for(relation.kind, relation.role)
        if label is None:
            continue
        labels.setdefault(label, set()).update(relation.episodes)
    return labels


def _mention_labels(
    person: str, mentions: Sequence[dict[str, Any]]
) -> dict[str, set[str]]:
    """``label -> episodes`` for one person's mention role words (unknown words are skipped)."""
    labels: dict[str, set[str]] = {}
    for row in mentions:
        if str(row.get("entity_uuid") or "") != person:
            continue
        classified = classify_role_word(str(row.get("role") or ""))
        if classified is None:
            continue
        label = _label_for(classified.kind, classified.role)
        if label is None:
            continue
        episode = str(row.get("episode_uuid") or "")
        bucket = labels.setdefault(label, set())
        if episode:
            bucket.add(episode)
    return labels


def _evidence_by_person(
    mentions: Sequence[dict[str, Any]],
    facts: Sequence[dict[str, Any]],
    namespaces: dict[str, str],
) -> dict[str, list[RoleEvidence]]:
    """One ``RoleEvidence`` per (person, label), episodes the union of both sources."""
    facts_by_person = _facts_by_person(facts, namespaces)
    mentions_by_person: dict[str, list[dict[str, Any]]] = {}
    for row in mentions:
        uuid = str(row.get("entity_uuid") or "")
        if uuid:
            mentions_by_person.setdefault(uuid, []).append(row)

    evidence: dict[str, list[RoleEvidence]] = {}
    for person in dict.fromkeys([*facts_by_person, *mentions_by_person]):
        namespace = namespaces.get(person)
        if namespace is None:
            continue
        labels = _fact_labels(person, facts_by_person.get(person, []), namespace)
        for label, episodes in _mention_labels(person, mentions_by_person.get(person, [])).items():
            labels.setdefault(label, set()).update(episodes)
        if not labels:
            continue
        evidence[person] = [
            RoleEvidence(label=label, episodes=tuple(sorted(episodes)))
            for label, episodes in sorted(labels.items())
        ]
    return evidence


def _conflict_rows(
    evidence: dict[str, list[RoleEvidence]], namespaces: dict[str, str]
) -> list[dict[str, Any]]:
    """Every conflicting pair per person, sorted by ``(entity_uuid, conflict_key)``."""
    rows: list[dict[str, Any]] = []
    for person, items in evidence.items():
        for conflict in find_relation_conflicts(items):
            rows.append({
                "entity_uuid": person,
                "namespace": namespaces.get(person),
                "conflict_key": conflict.key,
                "left": conflict.left,
                "right": conflict.right,
                "shared_episodes": conflict.shared_episodes,
            })
    rows.sort(key=lambda row: (row["entity_uuid"], row["conflict_key"]))
    return rows


def _drop_dismissed(
    rows: list[dict[str, Any]], decisions: SplitSuggestionDecisionStore | None
) -> list[dict[str, Any]]:
    """Drop the pairs an operator already answered "same person" for.

    A decision-store read failure propagates: a failed read must not be reported as "no decisions".
    """
    if not rows:
        return []
    dismissed = decisions.dismissed(
        [(row["entity_uuid"], row["conflict_key"]) for row in rows]
    )
    return [
        row for row in rows
        if (row["entity_uuid"], row["conflict_key"]) not in dismissed
    ]


def _side(evidence: RoleEvidence) -> dict[str, Any]:
    """One side of a listed conflict: its label, its first episodes and its full count."""
    return {
        "label": evidence.label,
        "episode_uuids": list(evidence.episodes[:MAX_EPISODE_UUIDS]),
        "episodes": len(evidence.episodes),
    }


def _serialize(row: dict[str, Any], profile: dict[str, Any] | None) -> dict[str, Any]:
    """A JSON-safe suggestion row."""
    return {
        "entity_uuid": row["entity_uuid"],
        "namespace": row["namespace"],
        "conflict_key": row["conflict_key"],
        "left": _side(row["left"]),
        "right": _side(row["right"]),
        "shared_episodes": list(row["shared_episodes"]),
        "profile": profile,
    }


def _default_decisions() -> SplitSuggestionDecisionStore:
    """The durable split-suggestion decision store, constructed per call like the pair store."""
    return SplitSuggestionDecisionStore()


def _current_conflicts(
    adapter: SplitSuggestionGraphAdapter,
    *,
    namespace: str | None,
    entity_uuids: list[str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """The conflicting pairs the evidence supports right now, and whether the read was sampled.

    Reads the self-relation evidence once (``EVIDENCE_CAP``), groups it per person and returns every
    conflicting pair BEFORE any operator decision is applied, so a caller can both list the
    undismissed rows and check that one pair still exists. ``entity_uuids`` narrows the evidence
    read to those persons when given. A read failure propagates (it must not look like "no
    conflicts").
    """
    if entity_uuids is None:
        evidence_read = adapter.fetch_self_relation_evidence(
            namespace=namespace, limit=EVIDENCE_CAP
        )
    else:
        evidence_read = adapter.fetch_self_relation_evidence(
            namespace=namespace, limit=EVIDENCE_CAP, entity_uuids=entity_uuids
        )
    mentions = list(evidence_read.get("mentions") or [])
    facts = list(evidence_read.get("facts") or [])
    evidence_sampled = bool(evidence_read.get("sampled"))

    namespaces = _normalized_namespaces(adapter, _person_uuids(mentions, facts))
    evidence = _evidence_by_person(mentions, facts, namespaces)
    return _conflict_rows(evidence, namespaces), evidence_sampled


def list_split_suggestions(
    adapter: SplitSuggestionGraphAdapter,
    *,
    namespace: str | None,
    limit: int,
    decisions: SplitSuggestionDecisionStore | None = None,
) -> dict[str, Any]:
    """List the split suggestions for the caller's silo (I5, I7, read-only).

    Reads the self-relation evidence once (``EVIDENCE_CAP``), groups it per person, and lists every
    conflicting pair of role labels that person's evidence supports. A pair an operator dismissed
    through ``decisions`` is hidden; ``decisions`` defaults to a fresh
    ``SplitSuggestionDecisionStore``.

    Returns ``{"suggestions": [...], "sampled": bool, "total": int | None}``. ``sampled`` is True
    when the evidence read hit its cap OR the rows were cut by ``limit``. ``total`` is an exact
    count ONLY when the evidence read was not sampled, otherwise ``None``.

    At most ``min(limit, MAX_LIST_LIMIT)`` rows are returned, each with a short profile of the
    person. A read failure propagates (it must not look like "no suggestions").
    """
    cap = max(1, min(int(limit), MAX_LIST_LIMIT))
    store = _default_decisions() if decisions is None else decisions

    rows_before_dismissal, evidence_sampled = _current_conflicts(adapter, namespace=namespace)
    rows = _drop_dismissed(rows_before_dismissal, store)

    visible = _resolve_visible_persons(
        adapter, [row["entity_uuid"] for row in rows], namespace=namespace
    )
    rows = [row for row in rows if row["entity_uuid"] in visible]

    window = rows[:cap]
    suggestions = [
        _serialize(
            row,
            _short_profile(adapter, row["entity_uuid"], namespace=str(row["namespace"])),
        )
        for row in window
    ]
    return {
        "suggestions": suggestions,
        "sampled": evidence_sampled or len(rows) > cap,
        "total": None if evidence_sampled else len(rows),
    }


# ---------------------------------------------------------------------------- decide

#: ``SAME_PERSON`` is re-exported from the decision store: it is the only code that store writes.
CLEAR = "clear"
_DECISIONS = (SAME_PERSON, CLEAR)


def decide_split_suggestion(
    adapter: SplitSuggestionGraphAdapter,
    *,
    entity_uuid: str,
    conflict_key: str,
    decision: str,
    namespace: str | None,
    decisions: SplitSuggestionDecisionStore | None = None,
) -> dict[str, Any]:
    """Answer one split suggestion for ``(entity_uuid, conflict_key)`` (I5, I6).

    ``entity_uuid`` must be a visible ``person`` entity in the caller's silo; otherwise the call is
    refused with ``reason = "not_found"``. ``decision`` is one of ``same_person`` / ``clear``:

    * ``same_person`` also requires that conflict to exist right now -- this tool answers
      suggestions, it is not a general "these are one person" command. Refused with
      ``reason = "no_suggestion"`` when the pair is not currently conflicting. On success the
      decision is recorded through ``decisions`` and the pair stops being listed.
    * ``clear`` removes the stored decision, so the suggestion is listed again. It needs only the
      visible person, never a current conflict.

    The returned status dict is ``{"status": "recorded"|"cleared"|"refused", ...}``, with
    diagnostics limited to uuids and codes. A read or store failure propagates.
    """
    if decision not in _DECISIONS:
        return _refused(
            "invalid_decision",
            entity_uuid=entity_uuid,
            conflict_key=conflict_key,
            detail={"decision": str(decision)},
        )
    if not entity_uuid or not conflict_key:
        return _refused("not_found", entity_uuid=entity_uuid, conflict_key=conflict_key)

    store = _default_decisions() if decisions is None else decisions
    visible = _resolve_visible_persons(adapter, [entity_uuid], namespace=namespace)
    if entity_uuid not in visible:
        return _refused("not_found", entity_uuid=entity_uuid, conflict_key=conflict_key)

    if decision == CLEAR:
        removed = store.clear(entity_uuid, conflict_key)
        return {
            "status": "cleared",
            "entity_uuid": str(entity_uuid),
            "conflict_key": str(conflict_key),
            "removed": bool(removed),
        }

    rows, _sampled = _current_conflicts(
        adapter, namespace=namespace, entity_uuids=[entity_uuid]
    )
    if not any(
        row["entity_uuid"] == entity_uuid and row["conflict_key"] == conflict_key
        for row in rows
    ):
        return _refused("no_suggestion", entity_uuid=entity_uuid, conflict_key=conflict_key)

    decision_id = store.record(entity_uuid, conflict_key)
    return {
        "status": "recorded",
        "entity_uuid": str(entity_uuid),
        "conflict_key": str(conflict_key),
        "decision_id": str(decision_id),
        "decision": SAME_PERSON,
    }


def _refused(
    reason: str,
    *,
    entity_uuid: str,
    conflict_key: str,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A refusal status dict. Diagnostics are limited to uuids and codes."""
    status: dict[str, Any] = {
        "status": "refused",
        "reason": reason,
        "entity_uuid": str(entity_uuid),
        "conflict_key": str(conflict_key),
    }
    if detail:
        status["diagnostics"] = detail
    return status


__all__ = [
    "CLEAR",
    "EVIDENCE_CAP",
    "MAX_EPISODE_UUIDS",
    "MAX_LIST_LIMIT",
    "SAME_PERSON",
    "SplitSuggestionGraphAdapter",
    "decide_split_suggestion",
    "list_split_suggestions",
]
