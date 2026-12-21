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


class SurfaceRecorder:
    """Distinct canonical JSON surfaces per resolved uuid, in first-seen order.

    A surface is ``{"k": kind, "s": name}``; when the name is a relation said ("my brother") it
    also carries ``"r": role`` with the canonical role, so a later typed claim whose subject is
    that relation can bind to the entity. Any other surface is unchanged and carries no ``"r"``
    key.

    With a ``match_lookup``, each surface also carries the match keys that lookup returns for
    ``(node, resolved_uuid)``: ``"b"`` band, ``"c"`` reasons, ``"p"`` proposed uuid.
    """

    def __init__(self, match_lookup: Callable[[Any, str], dict | None] | None = None) -> None:
        self._surfaces: dict[str, list[str]] = {}
        self._lock = threading.Lock()
        self._match_lookup = match_lookup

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
            return {uuid: list(surfaces) for uuid, surfaces in self._surfaces.items()}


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
