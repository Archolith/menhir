"""Validate untrusted preference metadata before resolving it against the index."""

from __future__ import annotations

from typing import Any

from menhir.domain.preference import Preference
from menhir.domain.secret_scrub import prepare_memory_text


def _text(value: object, field: str, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"Use at most {limit} characters for {field}.")
    return str(prepare_memory_text(value.strip())) if value.strip() else None


def preference_input(
    applies_to: str,
    project: str | None,
    situation: str | None,
    explicit: bool,
    user_statement: str | None,
    *,
    source_projects: list[dict[str, Any]] | None = None,
    candidate: bool = False,
) -> Preference:
    """Only the server can supply stable project identities, never an emitter."""
    if applies_to not in ("general", "project", "situation", "unknown"):
        raise ValueError("Set applies_to to general, project, situation or unknown.")
    project = _text(project, "project", 256)
    situation = _text(situation, "situation", 1024)
    statement = _text(user_statement, "user_statement", 8192)
    if (applies_to == "situation") != bool(situation):
        raise ValueError("Provide a situation exactly when applies_to is situation.")
    if not isinstance(explicit, bool) or (explicit and (not statement or applies_to == "unknown")):
        raise ValueError("Set explicit=true only for a known scope stated in user_statement.")
    if explicit and applies_to == "project" and not project:
        raise ValueError("Name the project specified by the user, or use unknown with explicit=false.")
    projects: list[dict[str, Any]] = []
    if source_projects is not None:
        if not isinstance(source_projects, list) or len(source_projects) > 128:
            raise ValueError("Send at most 128 source_projects.")
        for row in source_projects:
            if not isinstance(row, dict) or set(row) != {"project", "sessions", "inferred"}:
                raise ValueError("Each source_projects row needs project, sessions and inferred.")
            count = row["sessions"]
            if type(count) is not int or not 1 <= count <= 2**31 - 1 or not isinstance(row["inferred"], bool):
                raise ValueError("Use a positive session count and a boolean inferred flag.")
            projects.append({
                "project": _text(row["project"], "project", 256),
                "sessions": count,
                "inferred": row["inferred"],
            })
    return Preference(
        applies_to=applies_to, project=project, situation=situation, explicit=explicit,
        source_projects=projects or None, user_statement=statement if candidate else None,
    )


def preference_receipt(preference: Preference) -> str:
    """Describe the observation, leaving the aggregate decision to live recall."""
    kind = "explicit" if preference.explicit else "inferred"
    note = " Unmatched project saved as unknown." if preference.unmatched else ""
    return (
        f"recorded scope={preference.applies_to} ({kind}), project={preference.project or 'unknown'}."
        f"{note}"
    )
