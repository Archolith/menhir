"""Mention surfaces: record the names each entity was called by on the episode's MENTIONS edge.

The fork calls ``ResolutionTrace.record_node_resolution(extracted_node, resolved_uuid)`` once
for every extracted node, new or merged. A ``SurfaceRecorder`` keeps the extracted name and
kind per resolved uuid; an after-write extra writes them as ``surfaces`` on the episode's
MENTIONS edge inside the fenced publish transaction.

The recorder never replaces a trace the caller already passes. The fork reads and writes the
trace's own fields (``ended_by_candidate``, ``operations``), so a forwarding wrapper would
split that state from the trace that owns it. With no trace, ``MentionSurfaceTrace`` is a
plain ``ResolutionTrace``; with a ``CandidateCapture``, the recorder is attached to it as an
observer.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from menhir.infrastructure.publish_fence import AfterWriteExtra

from menhir.domain.entity_kinds import kind_for_labels
from menhir.domain.identity_match import same_memory_match
from menhir.domain.relation_said import (
    copula_role_for,
    parse_relation_said,
    relations_in_noun_phrase,
)

try:  # the installed fork may predate the trace seam
    from graphiti_core.ingestion.change_set import ResolutionTrace as _TraceBase
except ImportError:  # pragma: no cover - exercised only against an old fork
    _TraceBase = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

# Reserved marker prefixes (casefolded for comparison)
_SUBJECT_PREFIX = "menhircurrentspeaker_"
_INFERRED_PREFIX = "menhirinferreduser_"

# Limits
_MAX_SURFACES_PER_UUID = 8
_MAX_NAME_LENGTH = 200
#: People per memory compared for same-memory merge suggestions (bounded work per episode).
_MAX_SAME_MEMORY_PEOPLE = 64


def parse_surface_match(surface: str) -> tuple[str | None, tuple[str, ...], str | None]:
    """Read the optional match keys of one encoded surface: ``(band, reasons, proposed uuid)``.

    ``b`` is a band string, ``c`` a list of reason strings, ``p`` a proposed uuid string. Bad
    JSON, non-dict JSON, missing keys and wrong types each fall back to the empty default for
    that key, so a surface without match keys parses to ``(None, (), None)``.
    """
    try:
        data = json.loads(surface)
    except (TypeError, ValueError):
        return (None, (), None)
    if not isinstance(data, dict):
        return (None, (), None)
    band = data.get("b")
    if not isinstance(band, str) or not band:
        band = None
    raw_reasons = data.get("c")
    reasons: tuple[str, ...] = ()
    if isinstance(raw_reasons, list):
        reasons = tuple(reason for reason in raw_reasons if isinstance(reason, str))
    proposed = data.get("p")
    if not isinstance(proposed, str) or not proposed:
        proposed = None
    return (band, reasons, proposed)


def _role_from_name_or_summary(name: str, extracted_node: object) -> str | None:
    """A single canonical role from the name's noun phrase, else from the node's summary.

    ``relations_in_noun_phrase`` on ``name`` is tried first. The node's ``summary`` attribute
    (coerced to ``str``, non-strings ignored) is read only through ``copula_role_for``, so the
    summary must say ``<name> is|was <owner> <role>`` at a sentence start; prose that merely
    mentions a relation, or a relation sentence about another subject, yields no role.
    """
    roles = relations_in_noun_phrase(name)
    if len(roles) == 1:
        return next(iter(roles))
    return copula_role_for(name, _summary_of(extracted_node))


def _summary_of(extracted_node: object) -> str:
    """The node's ``summary`` attribute as a string, or "" when absent or not a string."""
    summary = getattr(extracted_node, "summary", "")
    return summary if isinstance(summary, str) else ""


@dataclass(frozen=True)
class _RememberedPerson:
    """One recorded ``person`` mention, kept for same-memory merge suggestions."""

    resolved_uuid: str
    name: str
    summary: str
    is_new: bool
    surface: str


class SurfaceRecorder:
    """Distinct canonical JSON surfaces per resolved uuid, in first-seen order.

    A surface is ``{"k": kind, "s": name}``; when the name is a relation said ("my brother") it
    also carries ``"r": role`` with the canonical role, so a later typed claim whose subject is
    that relation can bind to the entity. Any other surface is unchanged and carries no ``"r"``
    key.

    With a ``match_lookup``, each surface also carries the match keys that lookup returns for
    ``(node, resolved_uuid)``: ``"b"`` band, ``"c"`` reasons, ``"p"`` proposed uuid.

    With ``suggest_same_memory``, each recorded ``person`` mention is also remembered (resolved
    uuid, name, summary, whether it was kept new) and matching pairs get a merge-suggestion ``p``
    in the surfaces read back.
    """

    def __init__(
        self,
        match_lookup: Callable[[Any, str], dict | None] | None = None,
        suggest_same_memory: bool = False,
    ) -> None:
        self._surfaces: dict[str, list[str]] = {}
        self._people: list[_RememberedPerson] = []
        self._people_seen: set[tuple[str, str]] = set()
        self._lock = threading.Lock()
        self._match_lookup = match_lookup
        self._suggest_same_memory = suggest_same_memory

    def record(self, extracted_node: object, resolved_uuid: str) -> None:
        name = getattr(extracted_node, "name", None)
        if not isinstance(name, str) or not isinstance(resolved_uuid, str) or not resolved_uuid:
            return
        name = name.strip()
        if not name:
            return
        cf = name.casefold()
        if cf.startswith(_SUBJECT_PREFIX) or cf.startswith(_INFERRED_PREFIX):
            return
        name = name[:_MAX_NAME_LENGTH]
        kind = kind_for_labels(getattr(extracted_node, "labels", None) or [])
        payload: dict[str, Any] = {"k": kind or "", "s": name}
        role = parse_relation_said(name)
        if role is None:
            role = _role_from_name_or_summary(name, extracted_node)
        if role is not None:
            payload["r"] = role
        self._add_match_keys(payload, extracted_node, resolved_uuid)
        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        with self._lock:
            surfaces = self._surfaces.setdefault(resolved_uuid, [])
            if canonical not in surfaces and len(surfaces) < _MAX_SURFACES_PER_UUID:
                surfaces.append(canonical)
            if self._suggest_same_memory and kind == "person" and canonical in surfaces:
                self._remember_person(extracted_node, resolved_uuid, name, canonical)

    def _remember_person(
        self, extracted_node: object, resolved_uuid: str, name: str, surface: str
    ) -> None:
        """Remember one recorded ``person`` surface for same-memory suggestions (lock held)."""
        key = (resolved_uuid, surface)
        if key in self._people_seen:
            return
        self._people_seen.add(key)
        own_uuid = getattr(extracted_node, "uuid", None)
        self._people.append(
            _RememberedPerson(
                resolved_uuid=resolved_uuid,
                name=name,
                summary=_summary_of(extracted_node),
                is_new=isinstance(own_uuid, str) and own_uuid == resolved_uuid,
                surface=surface,
            )
        )

    def _add_match_keys(
        self, payload: dict[str, Any], extracted_node: object, resolved_uuid: str
    ) -> None:
        """Append the match keys the lookup returns, when present and non-empty."""
        if self._match_lookup is None:
            return
        match = self._match_lookup(extracted_node, resolved_uuid)
        if not isinstance(match, dict):
            return
        band = match.get("b")
        if isinstance(band, str) and band:
            payload["b"] = band
        reasons = match.get("c")
        if isinstance(reasons, list):
            kept = [reason for reason in reasons if isinstance(reason, str)]
            if kept:
                payload["c"] = kept
        proposed = match.get("p")
        if isinstance(proposed, str) and proposed:
            payload["p"] = proposed

    def surfaces_by_uuid(self) -> dict[str, list[str]]:
        with self._lock:
            surfaces = {uuid: list(items) for uuid, items in self._surfaces.items()}
            people = list(self._people) if self._suggest_same_memory else []
        if not people:
            return surfaces
        return _with_same_memory_suggestions(surfaces, people)


def _with_same_memory_suggestions(
    surfaces: dict[str, list[str]], people: list[_RememberedPerson]
) -> dict[str, list[str]]:
    """A copy of ``surfaces`` with same-memory merge suggestions applied; never raises.

    ``surfaces`` is already a snapshot copy, so it is returned unchanged when the comparison
    fails: a suggestion failure must never fail the publish.
    """
    try:
        suggested = {uuid: list(items) for uuid, items in surfaces.items()}
        origins = _surface_origins(suggested)
        _suggest_same_memory(suggested, origins, people[:_MAX_SAME_MEMORY_PEOPLE])
        return suggested
    except Exception:  # noqa: BLE001 - a suggestion must never fail the publish
        logger.warning(
            "Same-memory merge suggestion failed; publishing mention surfaces without suggestions."
        )
        return surfaces


def _surface_origins(surfaces: dict[str, list[str]]) -> dict[tuple[str, str], int]:
    """Map each recorded ``(uuid, surface)`` to its index in the working surface list.

    A suggestion rewrites its item in place, so the index outlives the rewrite; a later
    suggestion for the same carrier mention is still found by the surface it was recorded as.
    """
    return {
        (uuid, surface): index
        for uuid, items in surfaces.items()
        for index, surface in enumerate(items)
    }


def _suggest_same_memory(
    surfaces: dict[str, list[str]],
    origins: dict[tuple[str, str], int],
    people: list[_RememberedPerson],
) -> None:
    """Write merge-suggestion keys on ``surfaces`` for each matching pair of remembered people."""
    by_uuid: dict[str, list[_RememberedPerson]] = {}
    for person in people:
        by_uuid.setdefault(person.resolved_uuid, []).append(person)
    uuids = list(by_uuid)
    for left_index, left_uuid in enumerate(uuids):
        for right_uuid in uuids[left_index + 1:]:
            _suggest_pair(surfaces, origins, by_uuid[left_uuid], by_uuid[right_uuid])


def _suggest_pair(
    surfaces: dict[str, list[str]],
    origins: dict[tuple[str, str], int],
    left_people: list[_RememberedPerson],
    right_people: list[_RememberedPerson],
) -> None:
    """Suggest one merge for the pair of entities when the pair rule allows it."""
    left_uuid = left_people[0].resolved_uuid
    right_uuid = right_people[0].resolved_uuid
    left_new = any(person.is_new for person in left_people)
    right_new = any(person.is_new for person in right_people)
    if not left_new and not right_new:
        return
    if _proposes(surfaces, left_uuid, right_uuid) or _proposes(surfaces, right_uuid, left_uuid):
        return
    for left_person in left_people:
        for right_person in right_people:
            result = same_memory_match(
                left_name=left_person.name,
                left_summary=left_person.summary,
                right_name=right_person.name,
                right_summary=right_person.summary,
            )
            if result is None:
                continue
            carrier, target_uuid = _carrier_and_target(
                left_person, right_person, left_new=left_new, right_new=right_new
            )
            _write_suggestion(surfaces, origins, carrier, target_uuid, result.reasons)
            return


def _carrier_and_target(
    left_person: _RememberedPerson,
    right_person: _RememberedPerson,
    *,
    left_new: bool,
    right_new: bool,
) -> tuple[_RememberedPerson, str]:
    """The carrier mention and the target uuid.

    Exactly one side new: the new side carries into the stored side. Both new: the later-seen
    side (the right one, pairs are visited in first-seen order) carries into the earlier one.
    """
    if left_new and not right_new:
        return left_person, right_person.resolved_uuid
    return right_person, left_person.resolved_uuid


def _proposes(surfaces: dict[str, list[str]], owner_uuid: str, target_uuid: str) -> bool:
    """True when any surface of ``owner_uuid`` already carries ``p`` naming ``target_uuid``."""
    return any(
        parse_surface_match(surface)[2] == target_uuid
        for surface in surfaces.get(owner_uuid, ())
    )


def _write_suggestion(
    surfaces: dict[str, list[str]],
    origins: dict[tuple[str, str], int],
    carrier: _RememberedPerson,
    target_uuid: str,
    reasons: tuple[str, ...],
) -> None:
    """Write ``p``/``c`` on the carrier's surface, else append a new surface."""
    items = surfaces.get(carrier.resolved_uuid)
    index = origins.get((carrier.resolved_uuid, carrier.surface))
    if not items or index is None or index >= len(items):
        return
    payload = json.loads(items[index])
    if not isinstance(payload, dict):
        return
    existing = payload.get("p")
    if isinstance(existing, str) and existing:
        _append_suggestion_surface(items, payload, carrier, target_uuid, reasons)
        return
    payload["p"] = target_uuid
    if "c" not in payload:
        payload["c"] = list(reasons)
    items[index] = _canonical_json(payload)


def _append_suggestion_surface(
    items: list[str],
    payload: dict[str, Any],
    carrier: _RememberedPerson,
    target_uuid: str,
    reasons: tuple[str, ...],
) -> None:
    """Append a further surface with the same ``k``/``s``/``r`` plus this ``p`` and ``c``."""
    extra: dict[str, Any] = {
        "k": payload.get("k", ""),
        "s": payload.get("s", carrier.name),
        "p": target_uuid,
        "c": list(reasons),
    }
    if "r" in payload:
        extra["r"] = payload["r"]
    encoded = _canonical_json(extra)
    if encoded not in items and len(items) < _MAX_SURFACES_PER_UUID:
        items.append(encoded)


def _canonical_json(payload: dict[str, Any]) -> str:
    """The canonical surface encoding: sorted keys, no spaces, unescaped text."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


if _TraceBase is not None:

    @dataclass
    class MentionSurfaceTrace(_TraceBase):  # type: ignore[misc,valid-type]
        """A plain ``ResolutionTrace`` that also feeds ``recorder``."""

        recorder: SurfaceRecorder = field(default_factory=SurfaceRecorder, repr=False, compare=False)

        def record_node_resolution(self, extracted_node: object, resolved_uuid: str) -> None:
            super().record_node_resolution(extracted_node, resolved_uuid)
            self.recorder.record(extracted_node, resolved_uuid)

else:  # pragma: no cover - old fork: the caller sees no resolution_trace parameter
    MentionSurfaceTrace = None  # type: ignore[assignment,misc]


def surfaces_after_write_extra(recorder: SurfaceRecorder) -> AfterWriteExtra:
    """Build an after-write extra that sets ``surfaces`` on this episode's MENTIONS edges.

    Runs inside the fenced publish transaction. SET replaces the property; a uuid with no
    MENTIONS edge from this episode (for example a node from a failed earlier attempt)
    matches nothing.
    """

    async def extra(tx: object, *, episode_uuid: str, entity_edge_uuids: Sequence[str]) -> None:
        from menhir.infrastructure.publish_fence import _tx_run

        rows = [
            {"uuid": uuid, "surfaces": surface_list}
            for uuid, surface_list in recorder.surfaces_by_uuid().items()
        ]
        if not rows:
            return
        # One statement for all entities: a composed Falkor publish has a step limit.
        await _tx_run(
            tx,
            "UNWIND $rows AS row "
            "MATCH (:Episodic {uuid:$episode_uuid})-[m:MENTIONS]->(n:Entity {uuid:row.uuid}) "
            "SET m.surfaces = row.surfaces",
            {"episode_uuid": episode_uuid, "rows": rows},
        )

    return extra
