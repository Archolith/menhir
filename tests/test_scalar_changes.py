"""Per-slot scalar value changes (``domain.scalar_changes``) + ``entity_values``.

Pure/offline. Each test pins one rule of the change walk: first outcome is
not a change, transitions and their kinds, same-date corrections, expiry and
dispute handling, delta causation, time-basis dates, caps, and the R3
property that the last walked outcome equals the fold at ``as_of``.
"""

from __future__ import annotations

import itertools
from datetime import datetime, timezone

import pytest

from menhir.domain.scalar_changes import EntityValues, slot_changes
from menhir.domain.scalar_state_fold import AMBIGUOUS_ANCHOR, fold_assertions
from menhir.domain.temporal import parse_iso8601
from menhir.domain.typed_assertion import normalize_scalar
from menhir.services.scalar_state_service import ScalarStateService

D1 = "2026-01-01T00:00:00+00:00"
D2 = "2026-01-02T00:00:00+00:00"
D2_LATE = "2026-01-02T01:00:00+00:00"
D3 = "2026-01-03T00:00:00+00:00"
D4 = "2026-01-04T00:00:00+00:00"
D5 = "2026-01-05T00:00:00+00:00"
AS_OF = datetime(2026, 1, 10, tzinfo=timezone.utc)


def _row(**over):
    base = dict(
        assertion_id="a?", subject_uuid="ent-coins", subject_display="my coins",
        attribute="owned", scope="", value_kind="count", unit="", operation="absolute",
        value=5, valid_at=D1, learned_at=D1, evidence_tier="user", episode_uuid="ep-1",
        time_basis="explicit", absolute_semantics="ordinary",
    )
    base.update(over)
    return base


def _dt(text):
    parsed = parse_iso8601(text)
    assert parsed is not None
    return parsed


def _one_slot(rows, **kwargs):
    kwargs.setdefault("as_of", AS_OF)
    result = slot_changes(rows, **kwargs)
    assert len(result) == 1, result
    return next(iter(result.values()))


@pytest.mark.unit
def test_first_value_only_no_change():
    sc = _one_slot([_row(assertion_id="a1", value=5, valid_at=D1)])
    assert sc.changes == ()
    assert sc.since == D1
    assert sc.truncated is False


@pytest.mark.unit
def test_value_5_then_6_changed_previous_5_since_date_of_6():
    sc = _one_slot([
        _row(assertion_id="a1", value=5, valid_at=D1),
        _row(assertion_id="a2", value=6, valid_at=D2, learned_at=D2),
    ])
    assert len(sc.changes) == 1
    change = sc.changes[0]
    assert change.kind == "changed"
    assert change.previous_value == 5
    assert change.assertion_id == "a2"
    assert change.changed_at == D2
    assert change.said_at is None
    assert change.learned_at == D2
    assert sc.since == D2
    assert sc.truncated is False


@pytest.mark.unit
def test_restated_value_since_stays_at_first_6():
    sc = _one_slot([
        _row(assertion_id="a1", value=5, valid_at=D1),
        _row(assertion_id="a2", value=6, valid_at=D2, learned_at=D2),
        _row(assertion_id="a3", value=6, valid_at=D3, learned_at=D3),
    ])
    assert sc.since == D2
    assert len(sc.changes) == 1
    assert sc.changes[0].kind == "changed"
    assert sc.changes[0].previous_value == 5
    assert sc.changes[0].assertion_id == "a2"


@pytest.mark.unit
def test_later_correction_is_corrected():
    sc = _one_slot([
        _row(assertion_id="a1", value=5, valid_at=D1),
        _row(assertion_id="a2", value=6, valid_at=D2, learned_at=D2,
             absolute_semantics="correction"),
    ])
    assert len(sc.changes) == 1
    assert sc.changes[0].kind == "corrected"
    assert sc.changes[0].previous_value == 5
    assert sc.changes[0].assertion_id == "a2"
    assert sc.since == D2


@pytest.mark.unit
def test_same_date_correction_first_outcome_is_corrected():
    sc = _one_slot([
        _row(assertion_id="a1", value=5, valid_at=D1, learned_at=D1),
        _row(assertion_id="a2", value=6, valid_at=D1, learned_at="2026-01-01T01:00:00+00:00",
             absolute_semantics="correction"),
    ])
    assert len(sc.changes) == 1
    assert sc.changes[0].kind == "corrected"
    assert sc.changes[0].previous_value == 5
    assert sc.changes[0].assertion_id == "a2"
    assert sc.since == D1


@pytest.mark.unit
def test_same_date_correction_equal_to_earlier_value_is_corrected():
    sc = _one_slot([
        _row(assertion_id="a1", value=6, valid_at=D1),
        _row(assertion_id="a2", value=5, valid_at=D2, learned_at=D2),
        _row(assertion_id="a3", value=6, valid_at=D2, learned_at=D2_LATE,
             absolute_semantics="correction"),
    ])
    assert len(sc.changes) == 1
    assert sc.changes[0].kind == "corrected"
    assert sc.changes[0].previous_value == 5
    assert sc.changes[0].assertion_id == "a3"
    assert sc.since == D1


@pytest.mark.unit
def test_two_values_same_date_no_correction_is_disputed():
    sc = _one_slot([
        _row(assertion_id="a1", value=5, valid_at=D1),
        _row(assertion_id="a2", value=6, valid_at=D2, learned_at=D2),
        _row(assertion_id="a3", value=7, valid_at=D2, learned_at=D2_LATE),
    ])
    assert len(sc.changes) == 1
    assert sc.changes[0].kind == "disputed"
    assert sc.changes[0].previous_value == 5
    assert sc.changes[0].assertion_id == "a3"
    assert sc.changes[0].changed_at == D2
    assert sc.since == D2


@pytest.mark.unit
def test_expire_is_ended_with_previous():
    sc = _one_slot([
        _row(assertion_id="a1", value=5, valid_at=D1),
        _row(assertion_id="e1", operation="expire", value=5, valid_at=D2, learned_at=D2),
    ])
    assert len(sc.changes) == 1
    assert sc.changes[0].kind == "ended"
    assert sc.changes[0].previous_value == 5
    assert sc.changes[0].assertion_id == "e1"
    assert sc.since == D2


@pytest.mark.unit
def test_expire_without_earlier_value_uses_expired_value():
    sc = _one_slot([
        _row(assertion_id="a1", value=5, valid_at=D1, learned_at=D1),
        _row(assertion_id="a2", value=6, valid_at=D1, learned_at="2026-01-01T01:00:00+00:00"),
        _row(assertion_id="e1", operation="expire", value=9, valid_at=D2, learned_at=D2),
    ])
    assert len(sc.changes) == 1
    assert sc.changes[0].kind == "ended"
    assert sc.changes[0].previous_value == 9
    assert sc.changes[0].assertion_id == "e1"
    assert sc.since == D2


@pytest.mark.unit
def test_value_again_after_end_changed_previous_is_last_value():
    sc = _one_slot([
        _row(assertion_id="a1", value=5, valid_at=D1),
        _row(assertion_id="e1", operation="expire", value=5, valid_at=D2, learned_at=D2),
        _row(assertion_id="a2", value=6, valid_at=D3, learned_at=D3),
    ])
    assert len(sc.changes) == 2
    assert sc.changes[0].kind == "changed"
    assert sc.changes[0].previous_value == 5
    assert sc.changes[0].assertion_id == "a2"
    assert sc.changes[1].kind == "ended"
    assert sc.changes[1].previous_value == 5
    assert sc.changes[1].assertion_id == "e1"
    assert sc.since == D3


@pytest.mark.unit
def test_delta_changed_previous_is_pre_delta_value():
    sc = _one_slot([
        _row(assertion_id="a1", value=5, valid_at=D1),
        _row(assertion_id="d1", operation="delta", value=1, valid_at=D2, learned_at=D2),
    ])
    assert len(sc.changes) == 1
    assert sc.changes[0].kind == "changed"
    assert sc.changes[0].previous_value == 5
    assert sc.changes[0].assertion_id == "d1"
    assert sc.changes[0].changed_at == D2
    assert sc.since == D2


@pytest.mark.unit
def test_future_dated_row_ignored():
    rows = [
        _row(assertion_id="a1", value=5, valid_at=D1),
        _row(assertion_id="a2", value=6, valid_at=D5, learned_at=D5),
    ]
    sc = _one_slot(rows, as_of=_dt(D2))
    assert sc.changes == ()
    assert sc.since == D1


@pytest.mark.unit
def test_counted_only_slot_absent():
    rows = [
        _row(assertion_id="o1", operation="occurrence", value=1, valid_at=D1,
             importance="tracked"),
        _row(assertion_id="o2", operation="occurrence", value=1, valid_at=D2, learned_at=D2,
             importance="tracked"),
    ]
    assert slot_changes(rows, as_of=AS_OF) == {}


@pytest.mark.unit
def test_episode_reference_said_at_not_changed_at():
    learned = "2026-01-03T00:00:00+00:00"
    sc = _one_slot([
        _row(assertion_id="a1", value=5, valid_at=D1),
        _row(assertion_id="a2", value=6, valid_at=D2, learned_at=learned,
             time_basis="episode_reference"),
    ])
    assert len(sc.changes) == 1
    assert sc.changes[0].changed_at is None
    assert sc.changes[0].said_at == D2
    assert sc.changes[0].learned_at == learned
    assert sc.since == D2
    assert sc.since_basis == "episode_reference"


@pytest.mark.unit
def test_since_basis_is_the_causing_rows_basis():
    # Explicit causing row -> explicit basis; the run's date is a real change date.
    sc = _one_slot([
        _row(assertion_id="a1", value=5, valid_at=D1),
        _row(assertion_id="a2", value=6, valid_at=D2, learned_at=D2, time_basis="explicit"),
    ])
    assert sc.since == D2 and sc.since_basis == "explicit"


@pytest.mark.unit
def test_since_basis_missing_counts_as_not_explicit():
    row = _row(assertion_id="a1", value=5, valid_at=D1)
    row.pop("time_basis", None)
    sc = _one_slot([row])
    assert sc.since == D1 and sc.since_basis is None


@pytest.mark.unit
def test_max_changes_cap_sets_truncated():
    rows = [
        _row(assertion_id="a1", value=5, valid_at=D1),
        _row(assertion_id="a2", value=6, valid_at=D2, learned_at=D2),
        _row(assertion_id="a3", value=7, valid_at=D3, learned_at=D3),
        _row(assertion_id="a4", value=8, valid_at=D4, learned_at=D4),
    ]
    sc = _one_slot(rows, max_changes=2)
    assert sc.truncated is True
    assert len(sc.changes) == 2
    assert sc.changes[0].previous_value == 7
    assert sc.changes[0].assertion_id == "a4"
    assert sc.changes[1].previous_value == 6
    assert sc.changes[1].assertion_id == "a3"


@pytest.mark.unit
def test_max_points_cap_sets_truncated():
    rows = [
        _row(assertion_id="a1", value=5, valid_at=D1),
        _row(assertion_id="a2", value=6, valid_at=D2, learned_at=D2),
        _row(assertion_id="a3", value=7, valid_at=D3, learned_at=D3),
        _row(assertion_id="a4", value=8, valid_at=D4, learned_at=D4),
    ]
    sc = _one_slot(rows, max_points=2)
    assert sc.truncated is True
    assert len(sc.changes) == 1
    assert sc.changes[0].previous_value == 7
    assert sc.changes[0].assertion_id == "a4"
    assert sc.since == D4


@pytest.mark.unit
def test_since_unknown_when_cut_points_hide_the_start_of_the_run():
    rows = [
        _row(assertion_id="a1", value=5, valid_at=D1),
        _row(assertion_id="a2", value=5, valid_at=D2, learned_at=D2),
        _row(assertion_id="a3", value=5, valid_at=D3, learned_at=D3),
        _row(assertion_id="a4", value=5, valid_at=D4, learned_at=D4),
    ]
    sc = _one_slot(rows, max_points=2)
    assert sc.truncated is True
    assert sc.since is None
    # Without the cut the true start is known.
    assert _one_slot(rows).since == D1


def _fold_outcome(rows, as_of_dt):
    result = fold_assertions(rows, as_of=as_of_dt, include_occurrences=False)
    if result.states:
        return ("value", result.states[0].value)
    if result.expiries:
        return ("ended", result.expiries[0].expired_value)
    if result.abstentions and result.abstentions[0].reason == AMBIGUOUS_ANCHOR:
        return ("disputed", None)
    return ("none", None)


def _outcomes_match(left, right):
    if left[0] != right[0]:
        return False
    if left[0] == "value":
        return normalize_scalar(left[1]) == normalize_scalar(right[1])
    return True


def _point_outcomes(rows, as_of_dt):
    points = sorted({
        parsed for parsed in (parse_iso8601(row.get("valid_at")) for row in rows)
        if parsed is not None and parsed <= as_of_dt
    })
    outcomes = []
    for point in points:
        outcome = _fold_outcome(rows, point)
        if outcome[0] != "none":
            outcomes.append((point, outcome))
    return outcomes


def _expected_since(rows, outcomes):
    start = len(outcomes) - 1
    while start > 0 and _outcomes_match(outcomes[start - 1][1], outcomes[-1][1]):
        start -= 1
    point = outcomes[start][0]
    return next(row["valid_at"] for row in rows if parse_iso8601(row["valid_at"]) == point)


def _expected_transitions(outcomes):
    expected = []
    last_value = None
    has_last_value = False
    for index, (_point, outcome) in enumerate(outcomes):
        if index > 0 and not _outcomes_match(outcomes[index - 1][1], outcome):
            if outcome[0] == "ended":
                kind = "ended"
                previous = last_value if has_last_value else outcome[1]
            elif outcome[0] == "disputed":
                kind = "disputed"
                previous = last_value if has_last_value else None
            else:
                kind = "changed"
                previous = last_value if has_last_value else None
            expected.append((kind, previous))
        if outcome[0] == "value":
            last_value = outcome[1]
            has_last_value = True
    return expected


def _assert_r3(rows, as_of_dt, check_transitions):
    expected_fold = _fold_outcome(rows, as_of_dt)
    outcomes = _point_outcomes(rows, as_of_dt)
    last_outcome = outcomes[-1][1] if outcomes else ("none", None)
    assert _outcomes_match(last_outcome, expected_fold), (rows, as_of_dt, last_outcome, expected_fold)
    changes_map = slot_changes(rows, as_of=as_of_dt)
    has_set_or_end = any(
        row.get("operation") in ("absolute", "expire") for row in rows
    )
    if not has_set_or_end:
        assert changes_map == {}
        return
    assert len(changes_map) == 1
    sc = next(iter(changes_map.values()))
    if not outcomes:
        assert sc.since is None
        assert sc.changes == ()
        return
    assert sc.since == _expected_since(rows, outcomes), (rows, as_of_dt, sc)
    if check_transitions:
        expected = _expected_transitions(outcomes)
        assert [(c.kind, c.previous_value) for c in sc.changes] == list(reversed(expected)), (
            rows, as_of_dt, sc, expected)


@pytest.mark.unit
def test_last_outcome_matches_fold_property():
    templates = [
        ("absolute", 5), ("absolute", 6), ("delta", 1), ("delta", -1), ("expire", 5),
    ]
    dates = [D1, D2, D3]
    for combo in itertools.product(templates, repeat=3):
        rows = [
            _row(assertion_id=f"a{i}", operation=op, value=value, valid_at=date, learned_at=date)
            for i, ((op, value), date) in enumerate(zip(combo, dates))
        ]
        for as_of_dt in (_dt(D2), _dt(D3)):
            _assert_r3(rows, as_of_dt, check_transitions=True)
    # Same-date pairs: ties (disputed) and corrections at one point.
    for first_value in (5, 6):
        for correction in (False, True):
            for with_later in (False, True):
                rows = [
                    _row(assertion_id="a1", value=first_value, valid_at=D1),
                    _row(assertion_id="a2", value=5, valid_at=D2, learned_at=D2),
                    _row(assertion_id="a3", value=6, valid_at=D2, learned_at=D2_LATE,
                         absolute_semantics="correction" if correction else "ordinary"),
                ]
                if with_later:
                    rows.append(_row(assertion_id="a4", value=6, valid_at=D3, learned_at=D3))
                _assert_r3(rows, _dt(D3), check_transitions=False)


class _StubSource:
    def __init__(self, rows):
        self._rows = rows
        self.calls = []

    def materializable_assertions_for_entity(
        self, subject_uuid, *, namespace=None, read_guarded=False,
    ):
        assert read_guarded  # the profile serves these rows to a caller
        self.calls.append((subject_uuid, namespace))
        return list(self._rows)


class _RaisingViews:
    def __getattr__(self, name):
        raise AssertionError(f"views must not be accessed: {name}")


@pytest.mark.unit
def test_entity_values_one_read_and_no_views_access():
    rows = [
        _row(assertion_id="a1", value=5, valid_at=D1),
        _row(assertion_id="a2", value=6, valid_at=D2, learned_at=D2),
    ]
    source = _StubSource(rows)
    service = ScalarStateService(source, _RaisingViews())
    result = service.entity_values("ent-coins", namespace="ns-1", as_of=AS_OF)
    assert source.calls == [("ent-coins", "ns-1")]
    assert isinstance(result, EntityValues)
    assert result.rows == rows
    assert len(result.result.states) == 1
    assert result.result.states[0].value == 6
    assert len(result.changes) == 1
    sc = next(iter(result.changes.values()))
    assert len(sc.changes) == 1
    assert sc.changes[0].kind == "changed"
    assert sc.changes[0].previous_value == 5
    assert sc.changes[0].assertion_id == "a2"
