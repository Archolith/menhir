"""The durable "graph step finished" record for an EXPLICIT_ERASURE op (PR #1591 review).

A quarantined namespace erase may already have opened its write fence, so a later replay that
runs the whole-namespace graph delete again would remove memories stored since. Nothing durable
said the graph step had finished. This module holds the record's pure vocabulary -- the closed
reason set, parse, and merge -- so the journal write path stays small.

The record is fixed reason codes, a count and a timestamp only: never ids, names or text
(invariant F). It is bound to the op, not to any owner: "this op's graph delete returned" stays
true whoever holds the row.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping

from menhir.infrastructure.graph_operations_model import GraphOperationError
from menhir.infrastructure.telemetry.erasure_purge import NAMESPACE_BOUND_RULES, NamespaceBounds

#: An operator finished the erase over a damaged record, so the reasons it held are unknown.
RECORD_INVALID_REASON = "graph_step_record_invalid"

#: The only reason codes a record may carry (invariant F). A caller that passes anything else is
#: a bug, so the write path rejects it rather than persisting free-form text.
GRAPH_STEP_REASONS = frozenset(
    {
        "unfenced_inflight",
        "unknown_provenance",
        "merge_audits_unscrubbed",
        "twin_missing",
        RECORD_INVALID_REASON,
    }
)


class InvalidGraphStepRecordError(GraphOperationError):
    """A stored record exists but cannot be read, so whether the graph delete ran is unknown."""

    def __init__(self) -> None:
        super().__init__("the stored graph-step record is damaged")


def validate_graph_step_reasons(reasons: Iterable[str]) -> list[str]:
    """Return the deduplicated, sorted reasons, raising on any code outside the closed set."""
    out: set[str] = set()
    for reason in reasons:
        code = str(reason)
        if code not in GRAPH_STEP_REASONS:
            raise ValueError(f"unknown graph-step reason {code!r}")
        out.add(code)
    return sorted(out)


def parse_graph_step_record(raw: object) -> dict[str, object] | None:
    """Parse a stored record. ``None`` means NULL only: the step was never recorded.

    A namespace replay deletes the whole partition again on ``None``, so a value that is present
    but unreadable raises :class:`InvalidGraphStepRecordError` instead.
    """
    if raw is None:
        return None
    obj = _record_object(raw)
    if obj is None:
        raise InvalidGraphStepRecordError
    finished_at = _parse_finished_at(obj)
    deleted = _parse_graph_deleted(obj)
    reasons = _parse_reasons(obj)
    bounds = parse_bounds(obj.get("bounds"))
    if finished_at is None or deleted is None or reasons is None or bounds is None:
        raise InvalidGraphStepRecordError
    return {
        "finished_at": finished_at,
        "graph_deleted": deleted,
        "incomplete_reasons": reasons,
        "bounds": bounds,
    }


def graph_step_record_is_invalid(raw: object) -> bool:
    """True when a record is stored but cannot be read."""
    try:
        parse_graph_step_record(raw)
    except InvalidGraphStepRecordError:
        return True
    return False


def _record_object(raw: object) -> dict[str, object] | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            return None
    return raw if isinstance(raw, dict) else None


def _parse_finished_at(obj: dict[str, object]) -> str | None:
    finished_at = obj.get("finished_at")
    return finished_at if isinstance(finished_at, str) and finished_at else None


def _parse_graph_deleted(obj: dict[str, object]) -> int | None:
    deleted = obj.get("graph_deleted")
    if isinstance(deleted, bool) or not isinstance(deleted, int) or deleted < 0:
        return None
    return deleted


def parse_bounds(raw: object) -> dict[str, object] | None:
    """Parse a stored ``bounds`` block, or ``None`` when it is absent or malformed.

    The shape is ``{"ids": {"<table>": <int>=0, ...}, "sealed_epoch": <int>=0}``. A record
    without valid bounds is damaged as a whole. A table name outside ``NAMESPACE_BOUND_RULES`` is
    malformed. ``bool`` is not accepted as an int.
    """
    if not isinstance(raw, dict):
        return None
    ids = raw.get("ids")
    sealed_epoch = raw.get("sealed_epoch")
    if not isinstance(ids, dict) or _as_nonneg_int(sealed_epoch) is None:
        return None
    parsed_ids: dict[str, int] = {}
    for table, value in ids.items():
        if not isinstance(table, str) or table not in NAMESPACE_BOUND_RULES:
            return None
        bound = _as_nonneg_int(value)
        if bound is None:
            return None
        parsed_ids[table] = bound
    return {"ids": parsed_ids, "sealed_epoch": int(sealed_epoch)}


#: A larger bound cannot be passed to SQLite.
_SQLITE_MAX_INT = 2**63 - 1


def _as_nonneg_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _SQLITE_MAX_INT:
        return None
    return int(value)


def bounds_from_record(record: Mapping[str, object]) -> NamespaceBounds:
    """Turn a parsed record's ``bounds`` block into a :class:`NamespaceBounds`."""
    bounds = parse_bounds(record.get("bounds"))
    if bounds is None:
        raise ValueError("record has no valid bounds")
    ids = bounds["ids"]
    assert isinstance(ids, dict)
    return NamespaceBounds(id_bounds=dict(ids), sealed_epoch=int(bounds["sealed_epoch"]))


def _parse_reasons(obj: dict[str, object]) -> list[str] | None:
    reasons = obj.get("incomplete_reasons")
    if not isinstance(reasons, list):
        return None
    for reason in reasons:
        if not isinstance(reason, str) or reason not in GRAPH_STEP_REASONS:
            return None
    return sorted(set(reasons))


def merge_graph_step_record(
    existing: dict[str, object] | None,
    *,
    finished_at: str,
    graph_deleted: int,
    reasons: Iterable[str],
    bounds: Mapping[str, object],
) -> dict[str, object]:
    """Fold a new finish observation into an existing record.

    The first ``finished_at`` is kept (the step finished once), ``graph_deleted`` takes the max
    (an op that deleted in two passes really deleted the larger count), and the reasons are
    unioned and sorted.

    ``bounds`` are FROZEN: an existing record's valid bounds are kept unchanged and never advanced,
    because the fence was sealed against the state the first record captured. Only when there is no
    existing record (or its bounds are invalid) are the new bounds stored.
    """
    new_reasons = set(reasons)
    if existing is None:
        kept_finished = finished_at
        kept_deleted = max(0, int(graph_deleted))
        union = new_reasons
        kept_bounds = parse_bounds(bounds)
    else:
        kept_finished = str(existing["finished_at"])
        kept_deleted = max(int(existing["graph_deleted"]), int(graph_deleted))
        union = set(existing["incomplete_reasons"]) | new_reasons
        kept_bounds = parse_bounds(existing.get("bounds")) or parse_bounds(bounds)
    return {
        "finished_at": kept_finished,
        "graph_deleted": kept_deleted,
        "incomplete_reasons": sorted(union),
        "bounds": kept_bounds,
    }


def encode_graph_step_record(record: dict[str, object]) -> str:
    """Canonical JSON for the column; fixed keys, no caller text."""
    return json.dumps(record, sort_keys=True, separators=(",", ":"))
