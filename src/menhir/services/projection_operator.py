"""Operator view and resolution of projection work held for review after an upgrade (#725).

Work held at an older definition version stays pending until someone decides it (D5). The
extension can decide at startup (``on_retained_work``); whatever it leaves is decided here.
Only the definition id and the shared-current version are needed, so this runs without the
extension's code. Every function returns a JSON-ready dict with an ``ok`` flag.
"""

from __future__ import annotations

from typing import Any, Protocol

from menhir.domain.projection_lifecycle import (
    ProjectionDefinitionNotPublishedError,
    ProjectionWorkToken,
    StaleProjectionDefinitionError,
    StaleProjectionWorkError,
)

ACTIONS = ("migrate", "retire")


class ProjectionOperatorQueue(Protocol):
    def definition_summaries(self) -> tuple[dict[str, Any], ...]: ...

    def retained_work(
        self, *, definition_id: str, below_version: int, after_work_key: str = "", limit: int = 100,
    ) -> tuple[ProjectionWorkToken, ...]: ...

    def retained_token(self, work_key: str) -> ProjectionWorkToken | None: ...

    def resolve_retained_work_at_current(
        self, token: ProjectionWorkToken, *, retire: bool, reason: str,
    ) -> ProjectionWorkToken: ...


def token_dict(token: ProjectionWorkToken) -> dict[str, Any]:
    return {
        "work_key": token.work_key,
        "definition_id": token.definition_id,
        "definition_version": token.definition_version,
        "generation": token.generation,
        "namespace": token.target.namespace,
        "subject_id": token.target.subject_id,
        "key": list(token.target.key),
        "target_present": token.target_present,
        "reason": token.reason,
    }


def list_definitions(queue: ProjectionOperatorQueue) -> dict[str, Any]:
    return {"ok": True, "definitions": list(queue.definition_summaries())}


def list_held(
    queue: ProjectionOperatorQueue, *, definition_id: str, after: str = "", limit: int = 50,
) -> dict[str, Any]:
    summary = next(
        (row for row in queue.definition_summaries() if row["definition_id"] == definition_id), None,
    )
    if summary is None:
        return {"ok": False, "error": f"projection definition {definition_id!r} is not published"}
    current = summary["current_version"]
    if current < 2:
        return {"ok": True, "definition_id": definition_id, "current_version": current, "held": [], "next_after": None}
    page = queue.retained_work(
        definition_id=definition_id, below_version=current, after_work_key=after, limit=limit,
    )
    return {
        "ok": True,
        "definition_id": definition_id,
        "current_version": current,
        "held": [token_dict(token) for token in page],
        "next_after": page[-1].work_key if len(page) == limit else None,
    }


def resolve_held(
    queue: ProjectionOperatorQueue, *, work_key: str, generation: int, action: str, by: str,
) -> dict[str, Any]:
    """Migrate or retire the exact held generation the operator inspected.

    ``generation`` must match the stored one, so a target that changed after the operator
    looked at it is refused rather than resolved blind.
    """
    if action not in ACTIONS:
        return {"ok": False, "error": f"action must be one of {', '.join(ACTIONS)}"}
    if not by.strip():
        return {"ok": False, "error": "--by is required: the operator name is recorded as the reason"}
    token = queue.retained_token(work_key)
    if token is None:
        return {"ok": False, "error": f"no held work under {work_key!r} (already resolved, drained or not retained)"}
    if token.generation != generation:
        return {
            "ok": False,
            "error": f"held work {work_key!r} is at generation {token.generation}, not {generation}; inspect it again",
            "held": token_dict(token),
        }
    try:
        queued = queue.resolve_retained_work_at_current(
            token, retire=action == "retire", reason=f"operator_{action}:{by.strip()}",
        )
    except (StaleProjectionWorkError, StaleProjectionDefinitionError, ProjectionDefinitionNotPublishedError) as exc:
        return {"ok": False, "error": f"not resolved, the queue changed: {exc}", "held": token_dict(token)}
    return {"ok": True, "action": action, "resolved": token_dict(token), "queued": token_dict(queued)}
