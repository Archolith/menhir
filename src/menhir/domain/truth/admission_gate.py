"""Admission gate — verifying user-tier claims against turn evidence grounding.

When a caller claims `source="user"` or `source="manual"`, this gate verifies the claim is
grounded in actual user input before admitting it to the high-trust (1.0) tier. Any failure
downgrades the claim to `source="agent_inference"` (0.5 tier).

Design pattern from `services/perception.py::_stated_value_grounded`: deterministic,
LLM-free, fail-closed (precision-first — when in doubt, deny).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from menhir.domain.namespace import effective_memory_namespace, stamped_namespace
from menhir.domain.truth.assertion_spans import claim_is_grounded
from menhir.domain.turn_role import is_agent_quoted


@dataclass(frozen=True)
class AdmissionVerdict:
    """Gate verdict on a user-tier claim."""

    granted: bool
    """True if the claim is admitted at user tier; False if downgraded."""

    effective_source: str
    """The (possibly downgraded) source string to actually persist."""

    reason: str
    """Human-readable reason for the verdict."""

    turn_evidence_uuid: str | None
    """The UUID of the cited turn evidence, if any."""


def _text_grounded(claimed: str, source_span: str) -> bool:
    """True if the source span ASSERTS the claimed text (CF-17).

    Delegates to ``assertion_spans.claim_is_grounded``: equality against the whole evidence text,
    or equality against one extracted single-assertion span. See that module for the safety
    argument and for what is deliberately denied.

    This function previously granted on a contiguous substring OR on >= 50% of retained claimed
    tokens appearing anywhere in the source, and its docstring called that "conservative" and
    "precision-first". It was neither, which is a large part of why the defect survived review:
    every single-word contradiction of a multi-token claim grounded at the apex tier, and so did
    quotation, attribution and conditionals. Both branches are gone.
    """
    return claim_is_grounded(claimed, source_span)


def evaluate_user_tier_claim(
    *,
    requested_source: str,
    turn_evidence: dict[str, Any] | None,
    claimed_text: str,
    session_id: str | None,
    namespace: str | None,
) -> AdmissionVerdict:
    """Evaluate whether a user-tier claim (source='user' or 'manual') is grounded.

    Args:
        requested_source: The caller-declared source string (e.g. "user", "manual").
        turn_evidence: Dict with {turn_id, role, declarant, text, session_id, namespace}
                       from TurnEvidenceRepository.fetch_by_uuid(), or None if not provided.
        claimed_text: The memory text the caller wants to store.
        session_id: The session_id of the ingestion (for session/namespace matching).
        namespace: The namespace of the ingestion (for session/namespace matching).

    Returns:
        AdmissionVerdict with granted, effective_source, reason, turn_evidence_uuid.

    Logic:
    - Only applies when requested_source.strip().lower() in ("user", "manual").
    - Any other source passes through unchanged (granted=True, effective_source=unchanged).
    - Deny (downgrade to agent_inference) when:
      * turn_evidence is None
      * turn_evidence["turn_id"] is missing or blank
      * turn_evidence["role"] (stripped, lowercased) != "user"
      * turn_evidence["declarant"] (stripped, lowercased) != "user"
      * turn_evidence["source_kind"] is agent_quoted (missing/None is allowed for legacy rows)
      * namespace mismatch, or session mismatch when both sessions are explicit
      * claimed_text is not grounded in turn_evidence["text"]
    - On deny: effective_source="agent_inference" (0.5 tier, same as regular agent_inference).
    - On grant: effective_source=source_lower ("user" or "manual", 1.0 tier).
    """
    source_lower = requested_source.strip().lower()

    # Gate only applies to apex-tier claims.
    if source_lower not in ("user", "manual"):
        return AdmissionVerdict(
            granted=True,
            effective_source=requested_source,
            reason="passthrough (not user/manual)",
            turn_evidence_uuid=None,
        )

    # Missing evidence -> deny (fail closed).
    if turn_evidence is None:
        return AdmissionVerdict(
            granted=False,
            effective_source="agent_inference",
            reason="no turn_evidence_uuid provided",
            turn_evidence_uuid=None,
        )

    turn_id = str(turn_evidence.get("turn_id") or "").strip()
    if not turn_id:
        return AdmissionVerdict(
            granted=False,
            effective_source="agent_inference",
            reason="turn evidence is missing turn_id",
            turn_evidence_uuid=None,
        )

    role = str(turn_evidence.get("role") or "").strip().lower()
    declarant = str(turn_evidence.get("declarant") or "").strip().lower()
    text = str(turn_evidence.get("text") or "")

    # Role mismatch -> deny.
    if role != "user":
        return AdmissionVerdict(
            granted=False,
            effective_source="agent_inference",
            reason=f"turn role is {role!r}, not 'user'",
            turn_evidence_uuid=turn_id,
        )

    if declarant != "user":
        return AdmissionVerdict(
            granted=False,
            effective_source="agent_inference",
            reason=f"turn declarant is {declarant!r}, not 'user'",
            turn_evidence_uuid=turn_id,
        )

    # Agent-quoted evidence -> deny. The text on such a turn was supplied BY AN AGENT (e.g. via
    # the add_memory `user_statement` parameter), not captured from a real user turn, so citing
    # it must never upgrade a user-tier claim: an agent could otherwise mint its own grounds.
    if is_agent_quoted(turn_evidence.get("source_kind")):
        return AdmissionVerdict(
            granted=False,
            effective_source="agent_inference",
            reason="turn evidence is agent_quoted, not captured from the user",
            turn_evidence_uuid=turn_id,
        )

    # An omitted namespace selects the default silo. TEMPORAL has no session to compare.
    evidence_session = str(turn_evidence.get("session_id") or "") if turn_evidence.get("session_id") else None
    session_check = session_id or ""

    if evidence_session is not None and session_check and evidence_session != session_check:
        return AdmissionVerdict(
            granted=False,
            effective_source="agent_inference",
            reason=f"session mismatch: turn={evidence_session!r}, ingestion={session_check!r}",
            turn_evidence_uuid=turn_id,
        )

    # Legacy turns can lack a stamp. Match the write stamp, but never trim a malformed
    # stored name into a different silo or let two unknown scopes match each other.
    evidence_scope = effective_memory_namespace(stamped_namespace(turn_evidence.get("namespace")))
    write_scope = effective_memory_namespace(stamped_namespace(namespace))
    if evidence_scope is None or evidence_scope != write_scope:
        return AdmissionVerdict(
            granted=False,
            effective_source="agent_inference",
            reason="namespace mismatch",
            turn_evidence_uuid=turn_id,
        )

    # Grounding check: claimed text must be present in the turn's text.
    if not _text_grounded(claimed_text, text):
        return AdmissionVerdict(
            granted=False,
            effective_source="agent_inference",
            reason="claimed text not grounded in turn evidence",
            turn_evidence_uuid=turn_id,
        )

    # All checks passed -> grant at user tier with canonical source spelling.
    return AdmissionVerdict(
        granted=True,
        effective_source=source_lower,
        reason="grounded",
        turn_evidence_uuid=turn_id,
    )
