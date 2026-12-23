"""Per-slot value-change history derived from the scalar fold.

Pure and offline: given the same assertion rows the fold reads, walk each
slot's distinct ``valid_at`` points in order, fold at each point with
``fold_assertions``, and report how the outcome changed over time. The fold
itself is never re-implemented here; every outcome is a reduction of a fold
result to ``value`` / ``ended`` / ``disputed`` / ``none``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from menhir.domain.assertion_operations import ends_value, is_value_claim, sets_value
from menhir.domain.scalar_state_fold import (
    AMBIGUOUS_ANCHOR,
    Expiry,
    FoldResult,
    FoldedScalarState,
    fold_assertions,
)
from menhir.domain.temporal import parse_iso8601
from menhir.domain.typed_assertion import normalize_scalar, slot_of

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class ValueChange:
    kind: str                 # changed | corrected | ended | disputed
    previous_value: Any       # None when there was none
    changed_at: str | None    # world date; only when the causing row's time_basis == "explicit"
    said_at: str | None       # valid_at when time_basis == "episode_reference"
    learned_at: str | None
    assertion_id: str         # the row that caused it


@dataclass(frozen=True)
class SlotChanges:
    since: str | None         # valid_at of the earliest point of the unbroken current run
    changes: tuple[ValueChange, ...]   # newest first
    truncated: bool
    #: ``time_basis`` of the row that caused the first point of the current run
    #: (the same row ``since`` is dated from). ``None`` when there is no run or
    #: the causing row is unknown. A value other than ``"explicit"`` means the
    #: date is only when the change was said, never when it happened.
    since_basis: str | None = None


@dataclass(frozen=True)
class EntityValues:
    result: FoldResult                       # fold_assertions over the rows with the service flags
    changes: dict[tuple, SlotChanges]        # slot_key -> SlotChanges
    rows: list[dict]                         # the materializable rows read (one read)


@dataclass(frozen=True)
class _Outcome:
    point: datetime
    category: str               # value | ended | disputed | none
    value: Any = None
    state: FoldedScalarState | None = None
    expiry: Expiry | None = None


def _parsed_valid_at(row: dict[str, Any]) -> datetime:
    return parse_iso8601(row.get("valid_at")) or _EPOCH


def _coerce_as_of(as_of: object) -> datetime | None:
    if as_of is None:
        return None
    if isinstance(as_of, str):
        return parse_iso8601(as_of)
    if isinstance(as_of, datetime):
        return as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
    return parse_iso8601(str(as_of))


def _row_map(slot_rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for row in slot_rows:
        assertion_id = str(row.get("assertion_id") or "")
        if assertion_id and assertion_id not in result:
            result[assertion_id] = row
    return result


def _outcome_at_point(
    slot_rows: list[dict[str, Any]], slot_key: tuple, point: datetime,
) -> _Outcome:
    result = fold_assertions(slot_rows, as_of=point, include_occurrences=False)
    for state in result.states:
        if state.slot_key == slot_key:
            return _Outcome(point=point, category="value", value=state.value, state=state)
    for expiry in result.expiries:
        if expiry.slot_key == slot_key:
            return _Outcome(point=point, category="ended", expiry=expiry)
    for abstention in result.abstentions:
        if abstention.slot_key == slot_key and abstention.reason == AMBIGUOUS_ANCHOR:
            return _Outcome(point=point, category="disputed")
    return _Outcome(point=point, category="none")


def _outcomes_equal(left: _Outcome, right: _Outcome) -> bool:
    if left.category != right.category:
        return False
    if left.category == "value":
        return normalize_scalar(left.value) == normalize_scalar(right.value)
    return True


def _anchor_row(outcome: _Outcome, by_id: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    if outcome.state is None or not outcome.state.anchor_id:
        return None
    return by_id.get(outcome.state.anchor_id)


def _is_correction_at_point(row: dict[str, Any] | None, point: datetime) -> bool:
    if row is None:
        return False
    semantics = str(row.get("absolute_semantics") or "ordinary")
    return semantics == "correction" and _parsed_valid_at(row) == point


def _same_date_replaced(
    outcome: _Outcome, slot_rows: list[dict[str, Any]], by_id: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    anchor = _anchor_row(outcome, by_id)
    if not _is_correction_at_point(anchor, outcome.point):
        return None
    assert anchor is not None
    anchor_id = str(anchor.get("assertion_id") or "")
    candidates = [
        row for row in slot_rows
        if sets_value(row.get("operation"))
        and str(row.get("assertion_id") or "") != anchor_id
        and _parsed_valid_at(row) == outcome.point
        and normalize_scalar(row.get("value")) != normalize_scalar(anchor.get("value"))
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda r: (str(r.get("learned_at") or ""), str(r.get("assertion_id") or "")),
    )


def _delta_causing_row(
    outcome: _Outcome, by_id: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    if outcome.state is None or not outcome.state.contributed_delta_ids:
        return None
    rows = [by_id[delta_id] for delta_id in outcome.state.contributed_delta_ids
            if delta_id in by_id]
    if not rows:
        return None
    newest = max(
        rows,
        key=lambda r: (_parsed_valid_at(r), str(r.get("assertion_id") or "")),
    )
    if _parsed_valid_at(newest) == outcome.point:
        return newest
    return None


def _expire_causing_row(
    outcome: _Outcome, by_id: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    if outcome.expiry is None:
        return None
    rows = [by_id[contributor_id] for contributor_id in outcome.expiry.contributor_ids
            if contributor_id in by_id]
    if not rows:
        return None
    return max(
        rows,
        key=lambda r: (str(r.get("learned_at") or ""), str(r.get("assertion_id") or "")),
    )


def _disputed_causing_row(
    outcome: _Outcome, slot_rows: list[dict[str, Any]],
) -> dict[str, Any] | None:
    sets_rows = [
        row for row in slot_rows
        if sets_value(row.get("operation")) and _parsed_valid_at(row) <= outcome.point
    ]
    if not sets_rows:
        return None
    latest = max(_parsed_valid_at(row) for row in sets_rows)
    tied = [row for row in sets_rows if _parsed_valid_at(row) == latest]
    return max(
        tied,
        key=lambda r: (str(r.get("learned_at") or ""), str(r.get("assertion_id") or "")),
    )


def _causing_row(
    outcome: _Outcome, slot_rows: list[dict[str, Any]], by_id: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    if outcome.category == "value":
        delta_row = _delta_causing_row(outcome, by_id)
        if delta_row is not None:
            return delta_row
        return _anchor_row(outcome, by_id)
    if outcome.category == "ended":
        return _expire_causing_row(outcome, by_id)
    if outcome.category == "disputed":
        return _disputed_causing_row(outcome, slot_rows)
    return None


def _change_dates(
    causing: dict[str, Any] | None,
) -> tuple[str | None, str | None, str | None]:
    if causing is None:
        return None, None, None
    valid_at = str(causing.get("valid_at") or "")
    basis = causing.get("time_basis")
    changed_at = valid_at if basis == "explicit" and valid_at else None
    said_at = valid_at if basis == "episode_reference" and valid_at else None
    learned_raw = causing.get("learned_at")
    learned_at = str(learned_raw) if learned_raw else None
    return changed_at, said_at, learned_at


def _make_change(
    kind: str, previous_value: object, causing: dict[str, Any] | None,
) -> ValueChange:
    changed_at, said_at, learned_at = _change_dates(causing)
    assertion_id = str(causing.get("assertion_id") or "") if causing is not None else ""
    return ValueChange(
        kind=kind,
        previous_value=previous_value,
        changed_at=changed_at,
        said_at=said_at,
        learned_at=learned_at,
        assertion_id=assertion_id,
    )


def _kind_for(
    outcome: _Outcome, by_id: dict[str, dict[str, Any]], same_date_correction: bool,
) -> str:
    if outcome.category == "ended":
        return "ended"
    if outcome.category == "disputed":
        return "disputed"
    if same_date_correction:
        return "corrected"
    if _is_correction_at_point(_anchor_row(outcome, by_id), outcome.point):
        return "corrected"
    return "changed"


def _previous_for(
    outcome: _Outcome, replaced: dict[str, Any] | None,
    has_last_value: bool, last_value: object,
) -> object:
    if replaced is not None:
        return replaced.get("value")
    if outcome.category == "ended" and not has_last_value:
        return outcome.expiry.expired_value if outcome.expiry is not None else None
    if has_last_value:
        return last_value
    return None


def _changes_for_outcomes(
    outcomes: list[_Outcome], slot_rows: list[dict[str, Any]],
    by_id: dict[str, dict[str, Any]],
) -> list[ValueChange]:
    changes: list[ValueChange] = []
    last_value: Any = None
    has_last_value = False
    for index, outcome in enumerate(outcomes):
        replaced = (
            _same_date_replaced(outcome, slot_rows, by_id)
            if outcome.category == "value" else None
        )
        is_transition = index > 0 and not _outcomes_equal(outcomes[index - 1], outcome)
        if is_transition or replaced is not None:
            kind = _kind_for(outcome, by_id, replaced is not None)
            previous = _previous_for(outcome, replaced, has_last_value, last_value)
            causing = _causing_row(outcome, slot_rows, by_id)
            changes.append(_make_change(kind, previous, causing))
        if outcome.category == "value":
            last_value = outcome.value
            has_last_value = True
    return changes


def _point_row(
    outcome: _Outcome, slot_rows: list[dict[str, Any]], by_id: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """The row that dates this point (the one ``_point_string`` reads ``valid_at`` from).

    The causing row when it dates the point, else the lowest-``assertion_id`` row
    at the point, else the causing row (its date differs from the point). ``None``
    when no row can date it.
    """
    causing = _causing_row(outcome, slot_rows, by_id)
    if causing is not None and _parsed_valid_at(causing) == outcome.point:
        return causing
    rows_at_point = [row for row in slot_rows if _parsed_valid_at(row) == outcome.point]
    if rows_at_point:
        return min(rows_at_point, key=lambda r: str(r.get("assertion_id") or ""))
    return causing


def _point_string(
    outcome: _Outcome, slot_rows: list[dict[str, Any]], by_id: dict[str, dict[str, Any]],
) -> str | None:
    row = _point_row(outcome, slot_rows, by_id)
    if row is None:
        return None
    return str(row.get("valid_at") or "")


def _point_basis(
    outcome: _Outcome, slot_rows: list[dict[str, Any]], by_id: dict[str, dict[str, Any]],
) -> str | None:
    """The ``time_basis`` of the row that dates this point (None when unknown)."""
    row = _point_row(outcome, slot_rows, by_id)
    if row is None:
        return None
    return _opt_basis(row)


def _opt_basis(row: dict[str, Any]) -> str | None:
    raw = row.get("time_basis")
    return str(raw) if raw else None


def _since_for_outcomes(
    outcomes: list[_Outcome], slot_rows: list[dict[str, Any]],
    by_id: dict[str, dict[str, Any]], points_cut: bool = False,
) -> tuple[str | None, str | None]:
    if not outcomes:
        return None, None
    last = outcomes[-1]
    start = len(outcomes) - 1
    while start > 0 and _outcomes_equal(outcomes[start - 1], last):
        start -= 1
    if points_cut and start == 0:
        # The run reaches the first retained point; earlier points were dropped,
        # so its true start is unknown.
        return None, None
    return _point_string(outcomes[start], slot_rows, by_id), _point_basis(
        outcomes[start], slot_rows, by_id)


def _slot_changes_for_slot(
    slot_key: tuple, slot_rows: list[dict[str, Any]], as_of_dt: datetime | None,
    max_changes: int, max_points: int,
) -> SlotChanges:
    points = sorted({
        _parsed_valid_at(row) for row in slot_rows
        if as_of_dt is None or _parsed_valid_at(row) <= as_of_dt
    })
    truncated = False
    points_cut = False
    if len(points) > max_points:
        truncated = True
        points_cut = True
        points = points[-max_points:] if max_points > 0 else []
    by_id = _row_map(slot_rows)
    all_outcomes = [_outcome_at_point(slot_rows, slot_key, point) for point in points]
    outcomes = [outcome for outcome in all_outcomes if outcome.category != "none"]
    since, since_basis = _since_for_outcomes(outcomes, slot_rows, by_id, points_cut)
    chronological = _changes_for_outcomes(outcomes, slot_rows, by_id)
    if len(chronological) > max_changes:
        truncated = True
        kept = chronological[-max_changes:] if max_changes > 0 else []
    else:
        kept = chronological
    return SlotChanges(
        since=since, changes=tuple(reversed(kept)), truncated=truncated,
        since_basis=since_basis,
    )


def slot_changes(
    rows: list[dict[str, Any]], *, as_of: datetime | None,
    max_changes: int = 20, max_points: int = 64,
) -> dict[tuple, SlotChanges]:
    """Walk each slot's fold outcomes over time and report its value changes.

    Only slots with at least one ``sets_value`` or ``ends_value`` row appear,
    and only ``is_value_claim`` rows of the slot are folded. The last point
    is the largest ``valid_at <= as_of``, so the fold at ``as_of`` equals the
    fold at that point for the slot.
    """
    as_of_dt = _coerce_as_of(as_of)
    slots: dict[tuple, list[dict[str, Any]]] = {}
    for row in rows:
        if not is_value_claim(row.get("operation")):
            continue
        slots.setdefault(slot_of(row), []).append(row)
    result: dict[tuple, SlotChanges] = {}
    for slot_key, slot_rows in slots.items():
        has_set_or_end = any(
            sets_value(row.get("operation")) or ends_value(row.get("operation"))
            for row in slot_rows
        )
        if not has_set_or_end:
            continue
        result[slot_key] = _slot_changes_for_slot(
            slot_key, slot_rows, as_of_dt, max_changes, max_points)
    return result
