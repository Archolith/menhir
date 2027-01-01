"""MCP tool: review_candidate."""

from __future__ import annotations

from typing import Any, NoReturn

from menhir.core.backend_protocol import MemoryBackend
from menhir.core.tenancy import foreign_object_refusal
from menhir.mcp.contracts import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.base import BaseTextTool

_DECISIONS = ("approve", "reject")
_PHASE_TEXT = {
    "ingesting": "waiting for its evidence episode to be processed; it advances automatically",
    "binding": "writing its facts",
    "rejecting": "being rejected",
}


async def review_candidate(uuid: str, decision: str, namespace: str = "") -> str:
    """Approve or reject a candidate staged with add_candidate.

    Approve makes it an ordinary memory: its name is embedded, it moves to PERSISTENT
    scope, and it is checked for contradictions with existing memories. Reject deletes it.
    Find candidates with list_candidates or review_inbox.

    Args:
        uuid: The candidate's uuid.
        decision: "approve" or "reject".
        namespace: Optional silo; a candidate outside it is refused.

    Returns:
        What happened, including any contradictions found on approval.
    """
    return await ReviewCandidateTool().execute(uuid=uuid, decision=decision, namespace=namespace)


async def _not_found(
    backend: MemoryBackend, uuid: str, scope: dict[str, Any], exists_code: str = "not_found"
) -> NoReturn:
    # A retry after a timed-out approval lands here; an existing memory with this uuid means
    # the earlier approval committed.
    if await backend.fetch_memory_by_uuid(uuid, **scope) is not None:
        raise McpToolRefusal(
            f"Candidate {uuid} is no longer awaiting review: a memory with this uuid exists, "
            "so it was already approved.",
            code=exists_code,
        )
    raise McpToolRefusal(f"No candidate awaiting review with uuid={uuid}.", code="not_found")


async def _reject(
    backend: MemoryBackend, uuid: str, scope: dict[str, Any]
) -> str:
    """Reject one candidate and report the service's own CAS outcome."""
    # The reject runs through CandidateService.reject, which refuses a candidate that is
    # mid-approval and erases every evidence episode before deleting; the reply is the
    # service's own CAS outcome, never a re-derived guess.
    outcome = await backend.reject_candidate(uuid, **scope)
    status = outcome.get("status") if isinstance(outcome, dict) else None
    if status == "rejected":
        return f"Rejected candidate {uuid}; it was deleted."
    if status == "approval_in_progress":
        phase = _PHASE_TEXT.get(str(outcome.get("phase") or ""))
        raise McpToolRefusal(
            f"Candidate {uuid} is {phase or 'being approved or rejected by another caller'}; "
            "it cannot be rejected until that finishes.",
            code="approval_in_progress",
        )
    if status == "already_approved":
        raise McpToolRefusal(
            f"Candidate {uuid} was already approved; it cannot be rejected.",
            code="already_approved",
        )
    if status == "failed":
        raise McpToolRefusal(
            f"Rejecting candidate {uuid} failed: {outcome.get('reason') or 'unknown'}; "
            "it can be rejected again.",
            code="reject_failed",
        )
    # not_found: a memory with this uuid means an earlier approval already committed.
    await _not_found(backend, uuid, scope, exists_code="already_approved")


def _approval_refusal(uuid: str, result: dict[str, Any]) -> McpToolRefusal | None:
    """Map an unsupported, in-progress, erase-covered or failed approval onto its refusal."""
    status = result.get("status")
    if status == "unsupported":
        reason = str(result.get("reason") or "structured candidate approval is unsupported here")
        if reason == "ingest_unavailable":
            reason = (
                "enrichment is not available in this process, so a mention-form candidate "
                "cannot be approved here (ingest_unavailable)"
            )
        return McpToolRefusal(reason, code="unsupported")
    if status == "approval_in_progress":
        phase = _PHASE_TEXT.get(str(result.get("phase") or ""))
        detail = (
            f"Candidate {uuid} is {phase}; retry shortly."
            if phase
            else f"Candidate {uuid} is being approved by another caller; retry shortly."
        )
        return McpToolRefusal(detail, code="approval_in_progress")
    if status == "erase_in_progress":
        return McpToolRefusal(
            f"Candidate {uuid} was not approved: an erase is running in its namespace; "
            "try again when it has finished.",
            code="erase_in_progress",
        )
    if status == "erased":
        return McpToolRefusal(
            f"Candidate {uuid} was not approved: it was erased or is being erased.", code="erased"
        )
    if status == "failed":
        reason = str(result.get("reason") or "unknown error")
        return McpToolRefusal(
            f"Approval of candidate {uuid} failed: {reason}; it can be approved again or "
            "rejected.",
            code="approval_failed",
        )
    return None


async def _approve(backend: MemoryBackend, uuid: str, scope: dict[str, Any]) -> str:
    """Approve one candidate and report what the approval did."""
    result = await backend.approve_candidate(uuid, **scope)
    if isinstance(result, dict):
        refusal = _approval_refusal(uuid, result)
        if refusal is not None:
            raise refusal
        if result.get("status") == "already_approved":
            # Only structured candidates answer this: their approval writes facts, not a memory.
            return f"Candidate {uuid} was already approved; its facts are written."
    if not isinstance(result, dict) or result.get("status") != "approved":
        await _not_found(backend, uuid, scope)
    # A structured approval writes typed assertions to a subject entity; there is no
    # memory with the candidate's uuid to look up.
    if result.get("subject_uuid"):
        assertion_ids = list(result.get("assertion_ids") or [])
        return (
            f"Approved candidate {uuid}; wrote {len(assertion_ids)} typed assertion(s) to "
            f"subject {result['subject_uuid']}."
        )
    # The contradiction check can merge the new memory into a near-duplicate, which deletes
    # it; say so rather than report a memory that no longer exists.
    uuid = uuid.partition("@")[0]
    if await backend.fetch_memory_by_uuid(uuid, **scope) is None:
        return (
            f"Approved candidate {uuid}, then the contradiction check merged it into an "
            "existing near-duplicate memory; this uuid no longer exists."
        )
    lines = [f"Approved candidate {uuid}; it is now a PERSISTENT memory."]
    conflicts = int(result.get("conflicts_detected") or 0)
    if conflicts:
        lines.append(
            f"{conflicts} possible contradiction(s) with existing memories were found; "
            "see list_conflicts."
        )
    if result.get("name_embedded") is False:
        lines.append(
            "Its name could not be embedded, so semantic recall may miss it until it is "
            "re-embedded."
        )
    return "\n".join(lines)


class ReviewCandidateTool(BaseTextTool):
    name = "review_candidate"
    scope = ToolScope.NAMESPACED
    required_tier = "operator"
    title = "Review Candidate"
    oauth_scopes = ("menhir:admin",)
    read_only_hint = False
    destructive_hint = True
    open_world_hint = False
    description = (
        "Approve (ordinary memory, contradiction-checked) or reject (delete) a candidate "
        "staged with add_candidate."
    )

    async def endpoint(self, uuid: str, decision: str, namespace: str = "") -> str:
        """Approve or reject one CANDIDATE-scope memory.

        Args:
            uuid: The candidate's uuid.
            decision: "approve" or "reject".
            namespace: Restrict the operation to a single silo. A pinned client has this forced;
                the parameter existing is what makes that possible.
        """
        choice = (decision or "").strip().lower()
        if choice not in _DECISIONS:
            raise McpToolRefusal(f"Invalid decision {decision!r}: use 'approve' or 'reject'.")
        uuid = (uuid or "").strip()
        if not uuid:
            raise McpToolRefusal("A candidate uuid is required.")
        backend = self.get_backend()
        ns = (namespace or "").strip() or None
        scope: dict[str, Any] = {"namespace": ns} if ns else {}
        # Ownership guard (ET-002), as in promote_memory: a uuid is not proof of tenancy. The
        # write below is also scoped in the same statement, so this read only picks the message;
        # it is never the authority.
        refusal = await foreign_object_refusal(
            uuid=uuid, namespace=ns or "", lookup=backend.fetch_candidate, label="candidate"
        )
        if refusal:
            raise McpToolRefusal(refusal, code="outside_namespace")

        if choice == "reject":
            return await _reject(backend, uuid, scope)
        return await _approve(backend, uuid, scope)
