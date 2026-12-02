"""Operator view and resolution of projection work held for review after an upgrade (#725).

Work held at an older definition version stays pending until someone decides it (D5). The
extension can decide at startup (``on_retained_work``); whatever it leaves is decided here.
Only the definition id and the shared-current version are needed, so this runs without the
extension's code. Every function returns a JSON-ready dict with an ``ok`` flag; a refusal
(the queue changed, bad input) is ``ok: false`` with an ``error``, never an exception.
"""

from __future__ import annotations

from typing import Any, Protocol

from menhir.domain.projection_lifecycle import (
    ProjectionLifecycleCorruptionError,
    ProjectionLifecycleError,
    ProjectionWorkToken,
)

ACTIONS = ("migrate", "retire")
#: The operator name is stored in the work's reason; keep it a short printable label.
MAX_BY_LENGTH = 100


class ProjectionOperatorQueue(Protocol):
    def definition_summaries(self) -> tuple[dict[str, Any], ...]: ...

    def preparation_reports(self, *, definition_id: str | None = None) -> tuple[dict[str, Any], ...]: ...

    def quarantined_work(
        self, *, definition_id: str, after_work_key: str = "", limit: int = 100,
    ) -> tuple[dict[str, Any], ...]: ...

    def definition_current_version(self, definition_id: str) -> int | None: ...

    def retained_work(
        self, *, definition_id: str, below_version: int, after_work_key: str = "", limit: int = 100,
    ) -> tuple[ProjectionWorkToken, ...]: ...

    def retained_token(self, work_key: str) -> ProjectionWorkToken | None: ...

    def resolve_retained_work_at_version(
        self, token: ProjectionWorkToken, *, current_version: int, retire: bool, reason: str,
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
    """Definitions with their counts and each host's latest retained-work pass (#1154).

    ``attention`` lists the passes at the current version an operator should look at: a policy
    that failed on some items, or retained work that could not be read. Reports from hosts at an
    older version (``older_than_shared``, ``superseded_during_startup``) are history and stay
    out of it; hosts that have not reported for 30 days drop out of the list.
    """
    summaries = queue.definition_summaries()
    current = {str(row["definition_id"]): row.get("current_version") for row in summaries}
    reports: dict[str, list[dict[str, Any]]] = {}
    attention: list[str] = []
    for report in queue.preparation_reports():
        definition_id = str(report.get("definition_id"))
        reports.setdefault(definition_id, []).append(report)
        failed, note = int(report.get("failed") or 0), str(report.get("note") or "")
        if (failed or note) and report.get("installed_version") == current.get(definition_id):
            attention.append(
                f"{report.get('definition_id')} on {report.get('host')} (v{report.get('installed_version')}, "
                f"{report.get('state')}): failed={failed}" + (f" note={note}" if note else "")
            )
    definitions = [
        {**summary, "preparation": reports.get(str(summary["definition_id"]), [])}
        for summary in summaries
    ]
    return {"ok": True, "definitions": definitions, "attention": attention}


def list_quarantined(
    queue: ProjectionOperatorQueue, *, definition_id: str, after: str = "", limit: int = 50,
) -> dict[str, Any]:
    """One page of quarantined work for a definition, as stored, in work-key order. Read-only.

    A quarantined generation is never materialized. The next write to its target replaces it.
    """
    page = queue.quarantined_work(definition_id=definition_id, after_work_key=after, limit=limit)
    return {
        "ok": True,
        "definition_id": definition_id,
        "quarantined": list(page),
        "next_after": page[-1]["work_key"] if len(page) == limit else None,
    }


def list_held(
    queue: ProjectionOperatorQueue, *, definition_id: str, after: str = "", limit: int = 50,
) -> dict[str, Any]:
    """One page of held work for a definition, in work-key order (not by version or age)."""
    current = queue.definition_current_version(definition_id)
    if current is None:
        return {"ok": False, "error": f"projection definition {definition_id!r} is not published"}
    if current < 2:
        return {"ok": True, "definition_id": definition_id, "current_version": current, "held": [], "next_after": None}
    try:
        page = queue.retained_work(
            definition_id=definition_id, below_version=current, after_work_key=after, limit=limit,
        )
    except ProjectionLifecycleCorruptionError as exc:
        return {
            "ok": False,
            "error": f"held work after {after!r} could not be read ({exc}); see `menhir projections quarantined`",
        }
    return {
        "ok": True,
        "definition_id": definition_id,
        "current_version": current,
        "held": [token_dict(token) for token in page],
        "next_after": page[-1].work_key if len(page) == limit else None,
    }


def _check_by(by: str) -> str | None:
    name = by.strip()
    if not name:
        return "--by is required: the operator name is recorded as the reason"
    if len(name) > MAX_BY_LENGTH or not name.isprintable():
        return f"--by must be a printable name of at most {MAX_BY_LENGTH} characters"
    return None


def resolve_held(
    queue: ProjectionOperatorQueue,
    *,
    work_key: str,
    generation: int,
    current_version: int,
    action: str,
    by: str,
    apply: bool = True,
) -> dict[str, Any]:
    """Migrate or retire the exact held generation the operator inspected.

    ``generation`` and ``current_version`` are the values ``held`` showed. Both must still hold:
    the generation is compared here and again under the work lock, and the version under the
    definition lock. A target that changed, or a newer definition published since, is refused
    rather than resolved blind. With ``apply=False`` nothing is written: the result says what
    would be queued if the queue does not change first.
    """
    if action not in ACTIONS:
        return {"ok": False, "error": f"action must be one of {', '.join(ACTIONS)}"}
    problem = _check_by(by)
    if problem:
        return {"ok": False, "error": problem}
    if not work_key.strip():
        return {"ok": False, "error": "a work key is required"}
    try:
        token = queue.retained_token(work_key)
        if token is None:
            return {
                "ok": False,
                "error": f"no held work under {work_key!r} (already resolved, drained, quarantined or not retained)",
            }
        if token.generation != generation:
            return {
                "ok": False,
                "error": f"held work {work_key!r} is at generation {token.generation}, not {generation}; inspect it again",
                "work": token_dict(token),
            }
        shared = queue.definition_current_version(token.definition_id)
        if shared != current_version:
            return {
                "ok": False,
                "error": (
                    f"definition {token.definition_id!r} is at version {shared}, not {current_version}; "
                    "inspect it again"
                ),
                "work": token_dict(token),
            }
        if not apply:
            return {
                "ok": True, "action": action, "applied": False, "work": token_dict(token),
                "current_version": current_version,
                "note": f"dry run: rerun with --apply to {action} this generation under version {current_version}",
            }
        queued = queue.resolve_retained_work_at_version(
            token, current_version=current_version, retire=action == "retire",
            reason=f"operator_{action}:{by.strip()}",
        )
    except (ProjectionLifecycleError, ValueError) as exc:
        return {"ok": False, "error": f"not resolved: {exc}", "work_key": work_key}
    return {"ok": True, "action": action, "applied": True, "resolved": token_dict(token), "queued": token_dict(queued)}
