"""Record which fact ended a stored fact edge, on the ended edge itself.

When Graphiti ends a stored ``RELATES_TO`` edge, three properties are written on
that ended edge: ``ended_by_reason`` (``newer_candidate`` | ``contradiction`` |
``own_end``), ``ended_by_episode`` (the episode whose publish ended it) and
``ended_by_edge`` (the stored fact that ended it, or absent/null when it cannot
be proven).

Safety: a link is written only when the stored graph, read inside the publish
transaction after the edge save, proves it. For every written
``ended_by_edge``: that edge is stored, is not the target, and its ``valid_at``
equals the target's ``invalid_at``. When in doubt ``ended_by_edge`` is omitted;
it is never guessed. An ``INVALIDATE`` answer from the hook is not proof: the
fork re-checks dates after the ask and may skip the write, so the planner
re-reads the stored edges and checks the dates itself.

Fork facts (``graphiti_core.edge_invalidation`` and
``utils/maintenance/edge_operations._apply_temporal_invalidation`` /
``resolve_edge_contradictions``):

- ``NEWER_CANDIDATE``: the cause is a stored candidate; the target gets
  ``invalid_at = candidate.valid_at``. Exception: an undated target with a
  world end is expired with no date copied, so no date equality can prove it.
- ``CONTRADICTION``: the cause is this call's extracted edge. If it resolved
  onto a stored duplicate, its uuid is never stored, and the end date written
  is the stored duplicate's ``valid_at``, not the cause's. The target may
  already be expired; then only its ``invalid_at`` moves earlier.
- ``OWN_END``: asked only for a stored duplicate with a well-formed window.
  A new edge with its own end is expired without asking the hook.
- Every other expiry asks the hook; a hook error answers ``KEEP``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from menhir.infrastructure.graphiti_edge_invalidation import AllowedEnding, _as_utc

ENDED_BY_EDGE_ATTRIBUTES = ("ended_by_reason", "ended_by_episode", "ended_by_edge")

ENDED_BY_READ_CYPHER = (
    "UNWIND $uuids AS u MATCH (a)-[r:RELATES_TO {uuid: u}]->(b) "
    "RETURN r.uuid AS uuid, a.uuid AS source_uuid, b.uuid AS target_uuid, "
    "r.valid_at AS valid_at, r.invalid_at AS invalid_at, r.expired_at AS expired_at, "
    "r.episodes AS episodes, r.ended_by_reason AS ended_by_reason, "
    "r.ended_by_episode AS ended_by_episode, r.ended_by_edge AS ended_by_edge"
)

ENDED_BY_WRITE_CYPHER = (
    "UNWIND $rows AS row MATCH (a)-[r:RELATES_TO {uuid: row.uuid}]->(b) "
    "SET r.ended_by_reason = row.ended_by_reason, "
    "r.ended_by_episode = row.ended_by_episode, r.ended_by_edge = row.ended_by_edge"
)


def ended_by_preserved_kwargs(base: dict) -> dict:
    """``preserved_edge_attributes`` plus the ended-by names, order kept, no duplicates."""
    names: list[str] = []
    for name in base.get("preserved_edge_attributes", ()) or ():
        text = str(name)
        if text not in names:
            names.append(text)
    for name in ENDED_BY_EDGE_ATTRIBUTES:
        if name not in names:
            names.append(name)
    return {"preserved_edge_attributes": tuple(names)}


def _text(value: Any) -> str:
    return str(value) if value is not None else ""


def _same_unordered_pair(
    first_source: Any, first_target: Any, second_source: Any, second_target: Any
) -> bool:
    a_source, a_target = _text(first_source), _text(first_target)
    b_source, b_target = _text(second_source), _text(second_target)
    return (a_source == b_source and a_target == b_target) or (
        a_source == b_target and a_target == b_source
    )


def _dates_equal(first: Any, second: Any) -> bool:
    first_utc = _as_utc(first)
    second_utc = _as_utc(second)
    return first_utc is not None and second_utc is not None and first_utc == second_utc


def _proven_cause(
    entry: Any,
    target_uuid: str,
    target_row: dict[str, Any],
    stored: dict[str, dict[str, Any]],
    *,
    episode_uuid: str,
    published_edge_uuids: Sequence[str],
) -> str | None:
    reason = _text(getattr(entry, "reason", ""))
    cause_uuid = _text(getattr(entry, "cause_edge_uuid", ""))
    if reason == "newer_candidate":
        cause_row = stored.get(cause_uuid)
        if cause_row is None or cause_uuid == target_uuid:
            return None
        if _dates_equal(cause_row.get("valid_at"), target_row.get("invalid_at")):
            return cause_uuid
        return None
    if reason == "contradiction":
        if cause_uuid in stored:
            cause_row = stored[cause_uuid]
            if cause_uuid == target_uuid:
                return None
            if _dates_equal(cause_row.get("valid_at"), target_row.get("invalid_at")):
                return cause_uuid
            return None
        candidates: list[str] = []
        seen: set[str] = set()
        for published in published_edge_uuids:
            published_uuid = _text(published)
            if not published_uuid or published_uuid in seen:
                continue
            seen.add(published_uuid)
            if published_uuid == target_uuid:
                continue
            candidate_row = stored.get(published_uuid)
            if candidate_row is None:
                continue
            if not _same_unordered_pair(
                getattr(entry, "cause_source_uuid", ""),
                getattr(entry, "cause_target_uuid", ""),
                candidate_row.get("source_uuid"),
                candidate_row.get("target_uuid"),
            ):
                continue
            episodes = [_text(item) for item in (candidate_row.get("episodes") or [])]
            if _text(episode_uuid) not in episodes:
                continue
            if not _dates_equal(candidate_row.get("valid_at"), target_row.get("invalid_at")):
                continue
            candidates.append(published_uuid)
        if len(candidates) == 1:
            return candidates[0]
        return None
    return None


def plan_ended_by(
    allowed: Sequence[AllowedEnding],
    stored: dict[str, dict[str, Any]],
    *,
    episode_uuid: str,
    published_edge_uuids: Sequence[str],
) -> list[dict]:
    """Plan ended-by writes from the hook's allowed endings and the stored graph.

    Pure: ``stored`` maps edge uuid to a row with keys ``uuid``, ``source_uuid``,
    ``target_uuid``, ``valid_at``, ``invalid_at``, ``expired_at``, ``episodes``,
    ``ended_by_reason``, ``ended_by_episode`` and ``ended_by_edge``. Dates may be
    datetimes, ISO strings or other-offset datetimes; all comparisons go through
    ``_as_utc``. Returns rows with ``uuid``, ``ended_by_reason``,
    ``ended_by_episode`` and ``ended_by_edge`` (the edge may be None).
    """
    stored_by_uuid: dict[str, dict[str, Any]] = {}
    for key, row in (stored or {}).items():
        stored_by_uuid[_text(key)] = row

    published = [_text(uuid) for uuid in (published_edge_uuids or []) if _text(uuid)]

    entries_by_target: dict[str, list[Any]] = {}
    target_order: list[str] = []
    for entry in allowed or []:
        target_uuid = _text(getattr(entry, "target_edge_uuid", ""))
        if not target_uuid:
            continue
        if target_uuid not in entries_by_target:
            entries_by_target[target_uuid] = []
            target_order.append(target_uuid)
        entries_by_target[target_uuid].append(entry)

    rows: list[dict] = []
    for target_uuid in target_order:
        entries = entries_by_target[target_uuid]
        target_row = stored_by_uuid.get(target_uuid)
        if target_row is None or target_row.get("expired_at") is None:
            continue
        first = entries[0]
        was_expired = bool(getattr(first, "target_was_expired", False))
        changed = not was_expired or _as_utc(target_row.get("invalid_at")) != _as_utc(
            getattr(first, "target_invalid_at_before", None)
        )
        if not changed:
            continue
        proven_uuid: str | None = None
        proven_entry: Any = None
        for entry in entries:
            found = _proven_cause(
                entry,
                target_uuid,
                target_row,
                stored_by_uuid,
                episode_uuid=episode_uuid,
                published_edge_uuids=published,
            )
            if found is not None:
                proven_uuid = found
                proven_entry = entry
                break
        if proven_uuid is not None:
            if _text(target_row.get("ended_by_edge")) == proven_uuid and target_row.get(
                "ended_by_edge"
            ) is not None:
                continue
            rows.append(
                {
                    "uuid": target_uuid,
                    "ended_by_reason": _text(getattr(proven_entry, "reason", "")),
                    "ended_by_episode": episode_uuid,
                    "ended_by_edge": proven_uuid,
                }
            )
        else:
            reason = (
                "own_end"
                if any(_text(getattr(entry, "reason", "")) == "own_end" for entry in entries)
                else _text(getattr(first, "reason", ""))
            )
            rows.append(
                {
                    "uuid": target_uuid,
                    "ended_by_reason": reason,
                    "ended_by_episode": episode_uuid,
                    "ended_by_edge": None,
                }
            )

    allowed_targets = set(target_order)
    seen_published: set[str] = set()
    for published_uuid in published:
        if published_uuid in seen_published:
            continue
        seen_published.add(published_uuid)
        if published_uuid in allowed_targets:
            continue
        row = stored_by_uuid.get(published_uuid)
        if row is None:
            continue
        if row.get("expired_at") is None or row.get("invalid_at") is None:
            continue
        episodes = [_text(item) for item in (row.get("episodes") or [])]
        if episodes != [_text(episode_uuid)]:
            continue
        if row.get("ended_by_reason"):
            continue
        rows.append(
            {
                "uuid": published_uuid,
                "ended_by_reason": "own_end",
                "ended_by_episode": episode_uuid,
                "ended_by_edge": None,
            }
        )
    return rows


def ended_by_after_write_extra(state: Any) -> Any:
    """Build an after-write extra that writes ended-by properties in the publish transaction.

    ``state`` is the invalidation guard state; its ``allowed`` list is collected
    at call time, because the extra runs after the edge save and the state has
    been mutated by then. One read covers the union of target uuids, cause
    uuids and published edge uuids; one ``UNWIND`` write follows when the plan
    is non-empty. A Cypher error propagates.
    """

    async def extra(tx: Any, *, episode_uuid: str, entity_edge_uuids: Sequence[str]) -> None:
        from menhir.infrastructure.publish_fence import _tx_run

        allowed = list(getattr(state, "allowed", None) or [])
        published = [_text(uuid) for uuid in (entity_edge_uuids or []) if _text(uuid)]
        if not allowed and not published:
            return
        uuids: list[str] = []
        seen: set[str] = set()
        for entry in allowed:
            for value in (
                getattr(entry, "target_edge_uuid", ""),
                getattr(entry, "cause_edge_uuid", ""),
            ):
                text = _text(value)
                if text and text not in seen:
                    seen.add(text)
                    uuids.append(text)
        for text in published:
            if text not in seen:
                seen.add(text)
                uuids.append(text)
        if not uuids:
            return
        read_rows = await _tx_run(tx, ENDED_BY_READ_CYPHER, {"uuids": uuids})
        stored: dict[str, dict[str, Any]] = {}
        for read_row in read_rows or []:
            row_uuid = _text(read_row.get("uuid"))
            if row_uuid:
                stored[row_uuid] = dict(read_row)
        rows = plan_ended_by(
            allowed,
            stored,
            episode_uuid=episode_uuid,
            published_edge_uuids=published,
        )
        if not rows:
            return
        await _tx_run(tx, ENDED_BY_WRITE_CYPHER, {"rows": rows})

    return extra
