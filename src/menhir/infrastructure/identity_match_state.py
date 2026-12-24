"""Per-episode identity-match state: scored (extracted, candidate) results behind the flag.

MENHIR_IDENTITY_MATCH (off by default) lets the candidate filter score a person mention against
a person candidate and drop low-band candidates so the mention is kept as a new entity. A merge
proposal is recorded on the surface when the pair has match evidence. The filter runs once per
(extracted node, candidate) and the recorder writes inside the same publish transaction, so the
two halves share this per-episode state:

* ``scores`` — one :class:`MatchResult` per ``(extracted uuid, candidate uuid)``;
* ``excluded`` — the ``(extracted uuid, candidate uuid)`` pairs the filter dropped;
* ``unsupported`` — the pairs with no match evidence, which are never proposed;
* ``evidence`` — the candidate evidence cache, keyed by candidate uuid, so one candidate read is
  reused for every extracted node compared against it.

A ContextVar carries the state for the duration of one ``add_episode`` call (bound in
``GraphitiClient.add_episode`` and reset in its ``finally``), the same pattern as
``invalidation_guard_state``. Tasks copy the binding, so Graphiti's own extraction task sees it.

This module is imported by the resolution policy, so it must not import any ``graphiti_client_*``
module or any ``menhir.services`` module — that would put the policy back in the client import
cycle.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from menhir.domain.identity_match import MatchResult
from menhir.domain.entity_kinds import kind_for_labels

logger = logging.getLogger(__name__)

#: Evidence reads allowed per ``add_episode`` call; past it every further candidate is scored
#: ``evidence_unavailable`` (band ``medium``) instead of reading the graph again.
IDENTITY_EVIDENCE_READS_PER_EPISODE = 40

#: Per-read wall-clock budget. Exceeded (or any error) -> ``evidence_unavailable`` (band medium).
IDENTITY_EVIDENCE_READ_TIMEOUT_S = 2.0

#: A synchronous candidate-evidence reader: ``(node_uuid, namespace) -> raw surface strings``.
EvidenceReader = Callable[[str, str], list[str]]


def is_person(node: object) -> bool:
    """True when the node's labels carry the ``person`` entity kind."""
    return kind_for_labels(getattr(node, "labels", None) or []) == "person"


def _node_uuid(node: object) -> str:
    return str(getattr(node, "uuid", "") or "")


def candidate_surface_pairs(surfaces: list[str]) -> list[tuple[str, str | None]]:
    """``(name, role)`` pairs from raw surface JSON strings, skipping unparseable entries."""
    pairs: list[tuple[str, str | None]] = []
    for surface in surfaces:
        try:
            data = json.loads(surface)
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        name = data.get("s")
        if not isinstance(name, str) or not name:
            continue
        role = data.get("r")
        pairs.append((name, role if isinstance(role, str) and role else None))
    return pairs


@dataclass
class IdentityMatchState:
    """Per-episode identity-match state; one instance per ``add_episode`` call."""

    #: Synchronous candidate-evidence reader, or ``None`` when the flag is off.
    reader: EvidenceReader | None = None
    #: Logical namespace the evidence read is scoped to.
    namespace: str = ""
    #: ``(extracted uuid, candidate uuid)`` -> scored result.
    scores: dict[tuple[str, str], MatchResult] = field(default_factory=dict)
    #: ``(extracted uuid, candidate uuid)`` pairs the filter EXCLUDEd.
    excluded: set[tuple[str, str]] = field(default_factory=set)
    #: ``(extracted uuid, candidate uuid)`` pairs with nothing in common, never proposed.
    unsupported: set[tuple[str, str]] = field(default_factory=set)
    #: candidate uuid -> raw evidence surface strings (``None`` when the read failed).
    evidence: dict[str, list[str] | None] = field(default_factory=dict)
    #: evidence reads spent this call (bounded by ``IDENTITY_EVIDENCE_READS_PER_EPISODE``).
    reads: int = 0
    #: set once the over-budget / failure notice has been logged for this call.
    warned: bool = False

    async def evidence_for(self, candidate_uuid: str) -> list[str] | None:
        """Raw evidence surfaces for a candidate, cached per call.

        Returns ``None`` (band medium, ``evidence_unavailable``) on a read failure, a timeout, or
        once the per-call read budget is spent. The notice is logged once per call.
        """
        if candidate_uuid in self.evidence:
            return self.evidence[candidate_uuid]
        if self.reader is None:
            return None
        if self.reads >= IDENTITY_EVIDENCE_READS_PER_EPISODE:
            self._warn_once("identity match evidence read budget exhausted")
            return None
        self.reads += 1
        try:
            surfaces = await asyncio.wait_for(
                asyncio.to_thread(self.reader, candidate_uuid, self.namespace),
                timeout=IDENTITY_EVIDENCE_READ_TIMEOUT_S,
            )
        except Exception:  # noqa: BLE001 - a failed read must not fail the episode
            self._warn_once(f"identity match evidence read failed for {candidate_uuid!r}")
            self.evidence[candidate_uuid] = None
            return None
        result = [str(surface) for surface in (surfaces or [])]
        self.evidence[candidate_uuid] = result
        return result

    def _warn_once(self, message: str) -> None:
        if self.warned:
            return
        self.warned = True
        logger.warning("%s; scoring candidates as evidence_unavailable", message)

    def record(self, extracted_uuid: str, candidate_uuid: str, result: MatchResult) -> None:
        self.scores[(extracted_uuid, candidate_uuid)] = result

    def exclude(self, extracted_uuid: str, candidate_uuid: str) -> None:
        self.excluded.add((extracted_uuid, candidate_uuid))

    def mark_unsupported(self, extracted_uuid: str, candidate_uuid: str) -> None:
        self.unsupported.add((extracted_uuid, candidate_uuid))

    def result_for(self, extracted_uuid: str, candidate_uuid: str) -> MatchResult | None:
        return self.scores.get((extracted_uuid, candidate_uuid))

    def results_for(self, extracted_uuid: str) -> dict[str, MatchResult]:
        """Every scored candidate for one extracted node, keyed by candidate uuid."""
        return {
            candidate_uuid: result
            for (extracted, candidate_uuid), result in self.scores.items()
            if extracted == extracted_uuid
        }


identity_match_state: ContextVar[IdentityMatchState | None] = ContextVar(
    "menhir_identity_match_state", default=None
)


def match_lookup_for(
    state: IdentityMatchState,
) -> Callable[[Any, str], dict[str, Any] | None]:
    """Build the ``SurfaceRecorder.match_lookup`` for one state.

    The recorder calls this for every resolved mention. It returns the ``b``/``c``/``p`` keys to
    write on that surface, or ``None`` when there is nothing to write. The lookup is defensive:
    a malformed node or state must never raise into the recorder (which would abort the publish).
    """

    def lookup(extracted_node: object, resolved_uuid: str) -> dict[str, Any] | None:
        try:
            return _match_keys(state, extracted_node, resolved_uuid)
        except Exception:  # noqa: BLE001 - the match lookup must never raise
            return None

    return lookup


def _best_excluded_candidate(
    state: IdentityMatchState, extracted_uuid: str, owner_uuid: str
) -> str | None:
    """The best-scoring supported EXCLUDEd candidate uuid, ties by uuid ascending."""
    best_uuid: str | None = None
    best_score: int | None = None
    for (extracted, candidate_uuid), result in state.scores.items():
        if extracted != extracted_uuid:
            continue
        if candidate_uuid == owner_uuid:
            continue
        if (extracted_uuid, candidate_uuid) not in state.excluded:
            continue
        if (extracted_uuid, candidate_uuid) in state.unsupported:
            continue
        if (
            best_score is None
            or result.score > best_score
            or (result.score == best_score and best_uuid is not None and candidate_uuid < best_uuid)
        ):
            best_score = result.score
            best_uuid = candidate_uuid
    return best_uuid


def _best_other_candidate(
    state: IdentityMatchState, extracted_uuid: str, owner_uuid: str
) -> str | None:
    """The best-scoring supported candidate that is neither ``owner_uuid`` nor excluded."""
    best_uuid: str | None = None
    best_score: int | None = None
    for (extracted, candidate_uuid), result in state.scores.items():
        if extracted != extracted_uuid:
            continue
        if candidate_uuid == owner_uuid:
            continue
        if (extracted_uuid, candidate_uuid) in state.excluded:
            continue
        if (extracted_uuid, candidate_uuid) in state.unsupported:
            continue
        if (
            best_score is None
            or result.score > best_score
            or (result.score == best_score and best_uuid is not None and candidate_uuid < best_uuid)
        ):
            best_score = result.score
            best_uuid = candidate_uuid
    return best_uuid


def _proposal_for(
    state: IdentityMatchState, extracted_uuid: str, resolved_uuid: str, own_uuid: str
) -> tuple[MatchResult | None, str | None]:
    """The ``(result, proposed uuid)`` behind one surface. Unsupported pairs are never proposed.

    * ``resolved_uuid`` is a scored candidate in ``S`` -> that result; the proposal is the
      best-scoring EXCLUDEd candidate; failing that, the best-scoring scored candidate other than
      ``resolved_uuid``.
    * ``resolved_uuid`` is the node's own uuid (kept new) and ``S`` is non-empty -> the low band
      with the reasons of the best-scoring excluded candidate (which is also the proposal); with
      no excluded candidate, no band and the best-scoring scored candidate other than
      ``resolved_uuid`` as the proposal.
    """
    results = state.results_for(extracted_uuid)
    if resolved_uuid in results:
        result = results[resolved_uuid]
        proposal = _best_excluded_candidate(state, extracted_uuid, resolved_uuid)
        if proposal is None:
            proposal = _best_other_candidate(state, extracted_uuid, resolved_uuid)
        return result, proposal
    if own_uuid and resolved_uuid == own_uuid and results:
        proposal = _best_excluded_candidate(state, extracted_uuid, resolved_uuid)
        if proposal is not None:
            return results[proposal], proposal
        other = _best_other_candidate(state, extracted_uuid, resolved_uuid)
        if other is not None:
            return None, other
        return None, None
    return None, None


def _match_keys(
    state: IdentityMatchState, extracted_node: object, resolved_uuid: str
) -> dict[str, Any] | None:
    """The ``b``/``c``/``p`` keys for one surface, or ``None`` when there is nothing to write."""
    if not is_person(extracted_node):
        return None
    extracted_uuid = _node_uuid(extracted_node)
    if not extracted_uuid or not resolved_uuid:
        return None
    own_uuid = extracted_uuid
    result, proposal = _proposal_for(state, extracted_uuid, resolved_uuid, own_uuid)
    keys: dict[str, Any] = {}
    if result is not None:
        keys["b"] = result.band
        keys["c"] = list(result.reasons)
    if proposal:
        keys["p"] = proposal
    return keys or None


__all__ = [
    "candidate_surface_pairs",
    "IDENTITY_EVIDENCE_READS_PER_EPISODE",
    "IDENTITY_EVIDENCE_READ_TIMEOUT_S",
    "EvidenceReader",
    "IdentityMatchState",
    "identity_match_state",
    "is_person",
    "match_lookup_for",
]
