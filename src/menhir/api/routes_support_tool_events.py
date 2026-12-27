"""Tool-event and stale-anchor models.

Part of menhir.api.routes_support; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any
from pydantic import BaseModel, field_validator

class ToolEventRequest(BaseModel):
    """A normalized Hook Center tool/file event (v0: file changes). A hook observes a real file edit/
    write/delete/rename and posts this; the server marks the affected structure-file node dirty so
    stale file references are detectable. NO file content or transcript — only the path + optional
    provenance. Only `event_type` and `path` are required; everything else is optional so hooks with
    partial metadata still succeed (fail-open)."""
    event_type: str = "file_changed"
    source_client: str | None = None      # claude_code | codex | opencode | unknown
    source_kind: str = "hook"
    session_id: str | None = None
    namespace: str | None = None
    project: str | None = None            # structure_project to scope the match (else path-only)
    repository: str | None = None         # stable graph ArtifactSource repository identity
    project_root: str | None = None
    cwd: str | None = None
    path: str | None = None
    old_path: str | None = None           # set on rename/move
    operation: str = "edit"               # write | edit | delete | rename | create
    before_hash: str | None = None
    after_hash: str | None = None
    mtime: str | None = None
    git_branch: str | None = None
    git_commit: str | None = None
    metadata: dict[str, Any] | None = None

    @field_validator("repository", mode="before")
    @classmethod
    def _normalize_repository(cls, value: object) -> str | None:
        """Treat blank or malformed optional identity as missing so structural marking can proceed."""
        if not isinstance(value, str):
            return None
        value = value.strip()
        return value or None


class ToolEventResponse(BaseModel):
    accepted: bool
    event_type: str
    operation: str
    matched: int          # existing structure-file nodes matched
    marked_dirty: bool
    project_fallback_used: bool = False
    matched_project: str | None = None
    ignored_reason: str | None = None
    # Optional and additive. Artifact reconciliation runs AFTER structural dirty
    # marking and cannot fail it: a path outside the corpus, an ambiguous move,
    # or a repository error all leave this null-or-unapplied and change nothing
    # about the structural half of the response.
    artifact_reconciliation: dict[str, Any] | None = None


class StaleAnchorVerificationRequest(BaseModel):
    """A durable audit receipt recording that a stale file-anchored memory was
    inspected against the current file."""
    memory_uuid: str
    project: str | None = None
    path: str
    outcome: str                              # still_valid | outdated | needs_review | superseded
    verified_by: str | None = None
    basis: str | None = None                  # e.g., "inspected_current_file"
    current_file_hash: str | None = None
    notes: str | None = None
    verified_at: str | None = None            # server-assigned if omitted


class StaleAnchorVerificationResponse(BaseModel):
    accepted: bool
    verification: dict[str, Any]
