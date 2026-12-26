"""Scope a standing instruction from live, same-silo evidence only."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any


def preference_key(text: str) -> str:
    """Case, punctuation and internal whitespace can change the meaning of code."""
    return hashlib.sha256(text.strip().encode()).hexdigest()


@dataclass(frozen=True)
class Preference:
    """One observation, stored on the memory itself. The server resolves project_ids."""

    applies_to: str
    project: str | None = None
    situation: str | None = None
    explicit: bool = False
    source_projects: list[dict[str, Any]] | None = None
    user_statement: str | None = None
    project_ids: dict[str, str] | None = None
    unmatched: bool = False

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, value: str) -> Preference:
        return cls(**json.loads(value))


def effective_scope(
    observations: list[tuple[str, Preference]], current_id: str | None,
) -> dict[str, Any]:
    """Fold one exact preference in creation order. Later user corrections supersede earlier ones."""
    projects: dict[str, str] = {}
    correction = None
    for _, preference in observations:
        for name, identity in (preference.project_ids or {}).items():
            projects.setdefault(identity, name)
        if preference.explicit:
            correction = preference
    scope = "general" if len(projects) > 1 else "project" if projects else "unknown"
    if correction:
        scope = correction.applies_to
        if scope == "project":
            project = correction.project
            identity = (correction.project_ids or {}).get(project or "")
            projects = {identity: project} if identity and project else {}
            if not projects:
                scope = "unknown"
    elif observations[-1][1].situation:
        scope = "situation"
    condition = (correction or observations[-1][1]).situation
    return {
        "applies_to": scope,
        "explicit": correction is not None,
        "situation": condition,
        "projects": sorted(projects.values()),
        "memory_ids": [uuid for uuid, _ in observations],
        "applies_here": scope == "general" or (scope == "project" and current_id in projects),
        "warning": "Unrecognized project, recorded as unknown."
        if any(item.unmatched for _, item in observations) else None,
    }
