"""MCP tool: add_candidate."""

from __future__ import annotations

from typing import Any

from menhir.domain.candidate_write import EVIDENCE_TEXT_CAP, evidence_text_for
from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.structured_candidate import parse_structured_candidate
from menhir.mcp.tools.base import BaseTextTool
from menhir.mcp.tools.ingest.add_memory import erase_write_refusal
from menhir.mcp.contracts import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal

#: What a candidate refused for good says: the cluster it was staged under is gone with it, so the
#: advice is a new cluster_id for a genuinely new topic -- not the reminder/todo "drop the citation".
CANDIDATE_ERASED_ADVICE = (
    "the candidate was erased; use a new cluster_id only for a genuinely new topic."
)


async def add_candidate(
    content: str,
    source: str,
    cluster_id: str,
    label: str,
    kind: str = "memory",
    candidate_type: str = "other",
    type: str = "SEMANTIC",
    evidence_strength: str = "REPEATED",
    distinct_sessions: int = 0,
    first_seen: str | None = None,
    last_seen: str | None = None,
    notes: list[str] | None = None,
    source_confidence: float = 0.5,
    namespace: str = "",
    structured: dict[str, Any] | None = None,
    applies_to: str | None = None,
    project: str | None = None,
    situation: str | None = None,
    explicit: bool = False,
    user_statement: str | None = None,
    source_projects: list[dict[str, Any]] | None = None,
    update_only: bool = False,
) -> str:
    """Stage a low-trust memory/friction candidate for human review (not recalled until approved).

    Args:
        content: The candidate content to stage for review.
        source: Source label for where this candidate originated.
        cluster_id: Cluster identifier for grouping related candidates.
        label: Human-readable label for this candidate.
        kind: Type of candidate (default: memory).
        candidate_type: Candidate classification (default: other).
        type: Memory type (default: SEMANTIC).
        evidence_strength: Strength of supporting evidence (default: REPEATED).
        distinct_sessions: Number of distinct sessions providing evidence (default: 0).
        first_seen: ISO date when candidate was first observed (optional).
        last_seen: ISO date when candidate was last observed (optional).
        notes: List of supporting notes or context (optional).
        source_confidence: Confidence level from 0.0 to 1.0 (default: 0.5).
        namespace: Optional pinned or default silo when empty.
        applies_to: For preferences only, general, project, situation or unknown. Omit otherwise.
        project: Optional indexed project name where the preference was observed.
        situation: Condition required only for situation scope.
        explicit: True only for scope stated by the user in user_statement.
        user_statement: Optional exact user words stating the preference.
        source_projects: Optional list of up to 128 observations, each with project (name or null),
            sessions (positive count) and inferred (true for a guessed project).
        update_only: True to refresh a pending candidate without recreating one after rejection.
        structured: Optional structured payload (who it is about plus typed rows); approving it
            writes the rows as typed assertions about the subject.

    Returns:
        Confirmation with the candidate uuid, cluster_id, and review status.
    """

    return await AddCandidateTool().execute(
        content=content,
        source=source,
        cluster_id=cluster_id,
        label=label,
        kind=kind,
        candidate_type=candidate_type,
        type=type,
        evidence_strength=evidence_strength,
        distinct_sessions=distinct_sessions,
        first_seen=first_seen,
        last_seen=last_seen,
        notes=notes,
        source_confidence=source_confidence,
        namespace=namespace,
        structured=structured,
        applies_to=applies_to, project=project, situation=situation, explicit=explicit,
        user_statement=user_statement, source_projects=source_projects, update_only=update_only,
    )


def _candidate_scope_fields(
    namespace: str, structured: dict[str, Any] | None, applies_to: str | None,
    project: str | None, situation: str | None, explicit: bool, user_statement: str | None,
    source_projects: list[dict[str, Any]] | None, update_only: bool,
) -> dict[str, Any]:
    scope: dict[str, Any] = {"namespace": namespace} if namespace else {}
    scoped = applies_to is not None or project is not None or situation is not None or explicit or bool(user_statement)
    if scoped or source_projects is not None:
        from menhir.domain.preference_input import preference_input

        try:
            if scoped and structured is not None:
                raise ValueError("Stage typed assertions separately from scoped preferences.")
            preference_input(
                applies_to if scoped else "unknown", project, situation, explicit, user_statement,
                source_projects=source_projects, candidate=True,
            )
        except ValueError as exc:
            raise McpToolRefusal(f"No candidate stored. {exc}", code="invalid_argument") from exc
        if scoped:
            scope.update(applies_to=applies_to, project=project, situation=situation,
                         explicit=explicit, user_statement=user_statement)
        if source_projects is not None:
            scope["source_projects"] = source_projects
    if update_only:
        scope["update_only"] = True
    return scope


class AddCandidateTool(BaseTextTool):
    writes_namespace = True
    write_refusal_prefix = "Cannot stage candidate"
    name = "add_candidate"
    scope = ToolScope.NAMESPACED
    description = (
        "Stage a low-trust memory/friction candidate for human review (not recalled until "
        "approved). An optional structured payload records who it is about and typed rows to "
        "write when an operator approves it."
    )
    title = "Add Candidate"
    oauth_scopes = ("menhir:write",)
    read_only_hint = False
    destructive_hint = False
    open_world_hint = False

    async def endpoint(
        self,
        content: str,
        source: str,
        cluster_id: str,
        label: str,
        kind: str = "memory",
        candidate_type: str = "other",
        type: str = "SEMANTIC",
        evidence_strength: str = "REPEATED",
        distinct_sessions: int = 0,
        first_seen: str | None = None,
        last_seen: str | None = None,
        notes: list[str] | None = None,
        source_confidence: float = 0.5,
        namespace: str = "",
        structured: dict[str, Any] | None = None,
        applies_to: str | None = None,
        project: str | None = None,
        situation: str | None = None,
        explicit: bool = False,
        user_statement: str | None = None,
        source_projects: list[dict[str, Any]] | None = None,
        update_only: bool = False,
    ) -> str:
        """Stage a low-trust memory/friction candidate for human review (not recalled until approved).

        Args:
            content: The candidate content to stage for review.
            source: Source label for where this candidate originated.
            cluster_id: Cluster identifier for grouping related candidates.
            label: Human-readable label for this candidate.
            kind: Type of candidate (default: memory).
            candidate_type: Candidate classification (default: other).
            type: Memory type (default: SEMANTIC).
            evidence_strength: Strength of supporting evidence (default: REPEATED).
            distinct_sessions: Number of distinct sessions providing evidence (default: 0).
            first_seen: ISO date when candidate was first observed (optional).
            last_seen: ISO date when candidate was last observed (optional).
            notes: List of supporting notes or context (optional).
            source_confidence: Confidence level from 0.0 to 1.0 (default: 0.5).
            namespace: Optional pinned or default silo when empty.
            applies_to: For preferences only, general, project, situation or unknown. Omit otherwise.
            project: Optional indexed project name where the preference was observed.
            situation: Condition required only for situation scope.
            explicit: True only for scope stated by the user in user_statement.
            user_statement: Optional exact user words stating the preference.
            source_projects: Optional list of up to 128 observations, each with project (name or null),
                sessions (positive count) and inferred (true for a guessed project).
            update_only: True to refresh a pending candidate without recreating one after rejection.
            structured: Optional structured payload (who it is about plus typed rows); approving
                it writes the rows as typed assertions about the subject.

        Returns:
            Confirmation with the candidate uuid, cluster_id, and review status.
        """
        parsed_structured = None
        if structured is not None:
            try:
                parsed_structured = parse_structured_candidate(structured)
            except ValueError as exc:
                raise McpToolRefusal(str(exc), code="invalid_argument") from exc
            # F10: refuse a payload whose evidence text approval would reject for length.
            if len(evidence_text_for(parsed_structured)) > EVIDENCE_TEXT_CAP:
                raise McpToolRefusal(
                    f"The structured rows' evidence text exceeds {EVIDENCE_TEXT_CAP} characters "
                    "and could never be approved; shorten or drop quotes.",
                    code="invalid_argument",
                )
        backend = self.get_backend()
        # CF-33 step 4 resolved this as a MISDECLARATION, not a missing guard: `cluster_id`
        # is an emitter-side grouping label on a NEW write, not the address of an existing
        # object, so OBJECT never described this tool. It stages tenant memory -- an approved
        # candidate becomes recalled memory -- and did so with a hardcoded default group_id.
        scope = _candidate_scope_fields(
            namespace, structured, applies_to, project, situation, explicit, user_statement,
            source_projects, update_only,
        )
        if "applies_to" in scope:
            type = "PREFERENCE"
        try:
            result = await backend.create_candidate(
                content=content,
                source=source,
                cluster_id=cluster_id,
                label=label,
                kind=kind,
                candidate_type=candidate_type,
                type=type,
                evidence_strength=evidence_strength,
                distinct_sessions=distinct_sessions,
                first_seen=first_seen,
                last_seen=last_seen,
                notes=notes,
                source_confidence=source_confidence,
                structured=parsed_structured,
                **scope,
            )
        except ErasedWriteRefusedError as exc:
            raise erase_write_refusal(
                self.write_refusal_prefix, exc, erased=CANDIDATE_ERASED_ADVICE
            ) from exc

        if result.get("skipped"):
            return "No matching pending candidate. Nothing was changed."
        if not result.get("created") and (
            result.get("approval_state") == "done"
            or (result.get("scope") or "CANDIDATE") != "CANDIDATE"
        ):
            return (
                f"Candidate uuid={result.get('uuid')}, cluster_id={result.get('cluster_id')} was "
                "already approved; nothing was changed."
            )
        if result.get("preference_conflict"):
            return "Candidate changed. Use list_candidates to review its current text and scope."
        conflict = (
            " The structured payload stored earlier was kept and differs from this one; reject "
            "that candidate first to replace it."
            if result.get("structured_conflict") else ""
        )
        return (
            f"{'Created' if result.get('created') else 'Refreshed'} CANDIDATE uuid={result.get('uuid')}, "
            f"cluster_id={result.get('cluster_id')}, evidence_strength={result.get('evidence_strength')}, "
            f"distinct_sessions={result.get('distinct_sessions')} (held for review; not recalled until approved)"
            f"{conflict}"
            + (f" {result['preference_receipt']}" if result.get("preference_receipt") else "")
        )
