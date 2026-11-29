"""Offline unit tests for menhir.services.noticing_baseline."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from menhir.domain.noticing import Outcome
from menhir.services.noticing_baseline import (
    decay_weight,
    fold_category,
    fold_number,
    fold_occurrence,
    fold_outcome,
)


def _utc(day: int, hour: int = 12) -> datetime:
    return datetime(2026, 11, day, hour, 0, tzinfo=timezone.utc)


def test_decay_weight_halves_at_half_life_and_drops_beyond_6h() -> None:
    ref = _utc(20)
    assert decay_weight(ref, ref, half_life_days=3.0) == pytest.approx(1.0)
    assert decay_weight(ref - timedelta(days=3), ref, half_life_days=3.0) == pytest.approx(0.5)
    assert decay_weight(ref - timedelta(days=6), ref, half_life_days=3.0) == pytest.approx(0.25)
    assert decay_weight(ref - timedelta(days=19), ref, half_life_days=3.0) == 0.0
    assert decay_weight(ref + timedelta(minutes=1), ref, half_life_days=3.0) == 0.0


def test_fold_number_weighted_median_mad_and_floor() -> None:
    ref = _utc(20)
    # 5 observations all at ref -> equal weight, median=3000, MAD=100 -> 148.26, 10% floor=300
    obs = [(ref, v) for v in (2800.0, 2900.0, 3000.0, 3100.0, 3200.0)]
    normal = fold_number(obs, ref, half_life_days=3.0, abs_floor=50.0)
    assert normal.median == pytest.approx(3000.0)
    assert normal.spread == pytest.approx(300.0)  # max(148.26, 0.1*3000, 50)
    assert normal.n_eff == pytest.approx(5.0)
    assert normal.span_days == pytest.approx(0.0)

    # Tiny values hit abs_floor
    tiny = fold_number([(ref, 10.0), (ref - timedelta(days=2), 10.0)], ref, abs_floor=50.0)
    assert tiny.spread == pytest.approx(50.0)
    assert tiny.span_days == pytest.approx(2.0)


def test_fold_outcome_beta_prior_on_empty_history() -> None:
    ref = _utc(20)
    empty = fold_outcome([], ref)
    assert empty.p_fail == pytest.approx(1.0 / 20.0)
    assert empty.p_retry == pytest.approx(1.0 / 20.0)
    assert empty.n_eff == 0.0

    # 19 OK + 1 FAIL at ref -> (1+1)/(20+20) = 0.05
    obs = [(ref, Outcome.OK)] * 19 + [(ref, Outcome.FAIL)]
    n = fold_outcome(obs, ref)
    assert n.p_fail == pytest.approx(2.0 / 40.0)
    assert n.n_eff == pytest.approx(20.0)


def test_fold_category_ever_seen_is_undecayed() -> None:
    ref = _utc(25)
    # One observation older than 6*half_life (dropped from freq, retained in seen)
    old = ref - timedelta(days=25)
    normal = fold_category(
        [(old, "ancient_err"), (ref, "recent_err")],
        ref,
        half_life_days=3.0,
        ever_seen=("seed_err",),
    )
    assert "ancient_err" in normal.seen
    assert "seed_err" in normal.seen
    assert "recent_err" in normal.seen
    assert "ancient_err" not in normal.freq
    assert normal.freq["recent_err"] == pytest.approx(1.0)


def test_fold_occurrence_ignores_inactive_hours() -> None:
    ref = _utc(20, 12)
    # 4 active hours, 2 events per active hour; inactive hours in between do not dilute rate.
    active = [ref - timedelta(hours=h) for h in (0, 1, 24, 25)]
    events = [h + timedelta(minutes=m) for h in active for m in (10, 40)]
    normal = fold_occurrence(events, ref, active_hours=active, half_life_days=3.0)
    assert normal.active_hours == 4
    assert normal.rate_per_hour == pytest.approx(2.0)
