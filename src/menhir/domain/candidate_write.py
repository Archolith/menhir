"""CandidateWrite - the pure value object and builder for approving a structured candidate.

Approving a structured candidate (design ``design-e3-approval-saga.md`` Revision 2) is ONE fenced
Cypher statement that writes the candidate's typed rows as ``:TypedAssertion`` nodes, creates the
single evidence ``:TurnEvidence`` they are grounded in, and marks the candidate ``done`` (its
scope stays ``CANDIDATE``). This module builds the STABLE, engine-independent inputs for that statement:
the evidence text, the deterministic turn identity, and the ``:TypedAssertion`` value objects.

Pure and deterministic: no I/O, no graph, no LLM, and (per the E3b spec section 1) no
``menhir.infrastructure`` import. The store-specific pieces that need infrastructure - the
``turn_key`` namespace scoping (``_namespace_scoped_key``), the stamped namespace and the per-row
query parameters (the shared ``_to_params`` builder ``record_assertion`` uses) - are applied by the
infrastructure repository method (:func:`menhir.infrastructure.candidate_write_repository.
write_approved_candidate`) so the two write paths cannot drift.

The caller (infrastructure) passes the built :class:`CandidateWrite` to the graph operation
``write_approved_candidate``.
"""

from __future__ import annotations

import uuid as uuidlib
from dataclasses import dataclass
from typing import Any

from menhir.domain.structured_candidate import StructuredCandidate, StructuredRow
from menhir.domain.typed_assertion import TypedAssertion

#: The maximum length of the evidence ``:TurnEvidence.text`` this builder produces. Matches the cap
#: ``record_turn_evidence`` applies (``text[:8000]`` in turn_evidence_repository_record.py and
#: falkor_backend/turn_evidence.py). The cap is not currently a named constant upstream, so it is
#: named here and pinned by a test.
EVIDENCE_TEXT_CAP = 8000

#: The accepted evidence tiers for an approval. The human approver is the verifier (design Q3), so a
#: fact from the approved quote is ``user``; everything else is ``agent``.
APPROVAL_TIERS: tuple[str, ...] = ("user", "agent")

#: The fixed UUID namespace folded into the deterministic turn id, so the turn identity is stable
#: across processes and retries for one candidate.
TURN_ID_NAMESPACE = uuidlib.UUID("6f0f2b2c-7f5a-4e2c-9b1e-0d5c2a7e9a41")


def approval_turn_id(candidate_uuid: str) -> str:
    """The deterministic approval turn id of a structured candidate."""
    return str(uuidlib.uuid5(TURN_ID_NAMESPACE, "cand:" + candidate_uuid))


#: ``time_basis`` for a row that states its own world-time (row ``at`` non-blank). Mirrors
#: ``_resolve_valid_time`` in services/typed_scalar_rules_temporal.py: an explicit ``when`` is
#: ``'explicit'``.
_TIME_BASIS_EXPLICIT = "explicit"

#: ``time_basis`` for a row with no stated world-time: the ingest time is used, tagged
#: ``'learned_fallback'`` (same source as above; there is no episode reference for an approval row,
#: so the ``'episode_reference'`` branch of ``_resolve_valid_time`` never applies here).
_TIME_BASIS_LEARNED = "learned_fallback"


@dataclass(frozen=True)
class CandidateWrite:
    """Everything the approval statement needs, engine-independent.

    ``rows`` are the :class:`TypedAssertion` value objects (one per structured row); their store
    parameters are produced by the shared ``_to_params`` builder at write time, so they are NOT
    carried here.

    ``turn_key`` is the RAW base key (``"cand:<candidate_uuid>"``) BEFORE namespace scoping; the
    repository applies ``_namespace_scoped_key`` to it so a caller in one namespace cannot address
    another namespace's evidence node (the same guarantee ``record_turn_evidence`` gives a supplied
    ``turn_key``). ``namespace_stamped`` is likewise resolved by the repository (``stamped_namespace``).
    """

    candidate_uuid: str
    namespace: str | None
    subject_uuid: str
    subject_display: str
    tier: str
    turn_id: str
    turn_key: str
    evidence_text: str
    rows: tuple[TypedAssertion, ...]


def _evidence_text_and_spans(
    rows: tuple[StructuredRow, ...],
) -> tuple[str, list[tuple[int, int]]]:
    """DISTINCT row quotes in first-seen row order, joined with ``"\\n"``, plus each row's offsets.

    Each row's ``(span_start, span_end)`` is the offset of its quote's FIRST occurrence in the
    joined text. A repeated quote keeps its first offset for every row that carries it (the text
    deduplicates, so the later occurrence is not in the text at all).
    """
    distinct: list[str] = []
    seen: set[str] = set()
    for row in rows:
        if row.quote not in seen:
            seen.add(row.quote)
            distinct.append(row.quote)
    text = "\n".join(distinct)
    first_offset: dict[str, int] = {}
    cursor = 0
    for quote in distinct:
        first_offset[quote] = cursor
        cursor += len(quote) + 1  # + the "\n" separator
    spans = [(first_offset[row.quote], first_offset[row.quote] + len(row.quote)) for row in rows]
    return text, spans


def evidence_text_for(structured: StructuredCandidate) -> str:
    """The evidence text of an approval: the distinct row quotes joined with ``"\\n"``.

    The one source of the text, used by :func:`build_candidate_write` (the TurnEvidence text) and
    by the mention-form evidence episode, so the two cannot drift. No length cap is applied here.
    """
    return _evidence_text_and_spans(structured.rows)[0]


def build_candidate_write(
    *,
    candidate_uuid: str,
    namespace: str | None,
    structured: StructuredCandidate,
    subject_uuid: str,
    subject_display: str,
    tier: str,
    fallback_valid_at: str,
    learned_at: str,
) -> CandidateWrite:
    """Build the pure value object the approval statement writes.

    Raises ``ValueError`` for an unsupported ``tier`` or an evidence text over
    :data:`EVIDENCE_TEXT_CAP`.
    """
    if tier not in APPROVAL_TIERS:
        raise ValueError(f"tier must be one of {APPROVAL_TIERS}, got {tier!r}")

    rows = structured.rows
    _, spans = _evidence_text_and_spans(rows)
    evidence_text = evidence_text_for(structured)
    if len(evidence_text) > EVIDENCE_TEXT_CAP:
        raise ValueError("evidence too long")

    turn_id = approval_turn_id(candidate_uuid)
    turn_key = "cand:" + candidate_uuid

    assertions: list[TypedAssertion] = []
    for index, row in enumerate(rows):
        at = (row.at or "").strip()
        valid_at = at if at else fallback_valid_at
        time_basis = _TIME_BASIS_EXPLICIT if at else _TIME_BASIS_LEARNED
        span_start, span_end = spans[index]
        assertions.append(
            TypedAssertion(
                subject_uuid=subject_uuid,
                subject_display=subject_display,
                attribute=row.attribute,
                scope=row.scope,
                value_kind=row.value_kind,
                unit=row.unit,
                operation=row.operation,
                value=row.value,
                stated_span=row.quote,
                episode_uuid=turn_id,
                span_start=span_start,
                span_end=span_end,
                claim_ordinal=index,
                valid_at=valid_at,
                learned_at=learned_at,
                time_basis=time_basis,
                evidence_tier=tier,
                namespace=namespace,
                metadata={"candidate_uuid": candidate_uuid, "candidate_row": index},
            )
        )

    return CandidateWrite(
        candidate_uuid=candidate_uuid,
        namespace=namespace,
        subject_uuid=subject_uuid,
        subject_display=subject_display,
        tier=tier,
        turn_id=turn_id,
        turn_key=turn_key,
        evidence_text=evidence_text,
        rows=tuple(assertions),
    )


def turn_evidence_metadata(candidate_uuid: str) -> dict[str, Any]:
    """The ``:TurnEvidence.metadata`` payload for an approval's evidence node.

    Kept here (pure) so the repository and any future reader agree on the shape, and so the
    candidate uuid is the only value in it.
    """
    return {"candidate_uuid": candidate_uuid}


__all__ = [
    "APPROVAL_TIERS",
    "EVIDENCE_TEXT_CAP",
    "TURN_ID_NAMESPACE",
    "CandidateWrite",
    "approval_turn_id",
    "build_candidate_write",
    "evidence_text_for",
    "turn_evidence_metadata",
]
