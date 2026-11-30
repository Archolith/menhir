"""Decayed mid-term baseline folds for Menhir's noticing layer.

Pure functions over sequences of observations. The same fold functions power
P0 (in-memory replay) and P1 (periodic rebuild from log), guaranteeing P0/P1
equivalence by construction.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from menhir.domain.noticing import Outcome, ensure_utc

#: Default exponential decay half-life in days.
DEFAULT_HALF_LIFE_DAYS = 3.0

#: Observations older than ``MAX_AGE_HALF_LIVES * half_life_days`` are dropped.
MAX_AGE_HALF_LIVES = 6.0

#: Default absolute spread floor per signal name.
DEFAULT_ABS_FLOORS: dict[str, float] = {
    "duration_ms": 50.0,
    "test_count": 1.0,
    "skipped_count": 1.0,
}

_MAD_TO_SIGMA = 1.4826


def abs_floor_for_signal(signal: str) -> float:
    return DEFAULT_ABS_FLOORS.get(signal, 1.0)


def decay_weight(obs_at: datetime, ref_at: datetime, half_life_days: float = DEFAULT_HALF_LIFE_DAYS) -> float:
    """Return exponential decay weight ``2^(-(ref_at - obs_at) / half_life)``.

    Returns 0.0 for observations in the future relative to ``ref_at`` or older
    than ``6 * half_life_days``.
    """
    if half_life_days <= 0:
        raise ValueError("half_life_days must be positive")
    age_s = (ensure_utc(ref_at) - ensure_utc(obs_at)).total_seconds()
    if age_s < 0.0:
        return 0.0
    age_days = age_s / 86400.0
    if age_days > MAX_AGE_HALF_LIVES * half_life_days:
        return 0.0
    return 2.0 ** (-age_days / half_life_days)


def effective_sample_size(weights: Sequence[float]) -> float:
    """Kish's effective sample size ``(sum w)^2 / sum(w^2)``."""
    total = sum(weights)
    if total <= 0.0:
        return 0.0
    sq_total = sum(w * w for w in weights)
    if sq_total <= 0.0:
        return 0.0
    return (total * total) / sq_total


def weighted_median(pairs: Sequence[tuple[float, float]]) -> float:
    """Weighted median of ``(value, weight)`` pairs with positive weights."""
    filtered = [(v, w) for v, w in pairs if w > 0.0]
    if not filtered:
        return 0.0
    filtered.sort(key=lambda item: item[0])
    total_w = sum(w for _, w in filtered)
    half = 0.5 * total_w
    acc = 0.0
    for idx, (val, w) in enumerate(filtered):
        acc += w
        if acc >= half:
            if acc == half and idx + 1 < len(filtered):
                return 0.5 * (val + filtered[idx + 1][0])
            return val
    return filtered[-1][0]


@dataclass(frozen=True)
class NumberNormal:
    median: float
    spread: float
    n_eff: float
    span_days: float


@dataclass(frozen=True)
class OutcomeNormal:
    p_fail: float
    p_retry: float
    n_eff: float


@dataclass(frozen=True)
class CategoryNormal:
    freq: dict[str, float]
    seen: frozenset[str]


@dataclass(frozen=True)
class OccurrenceNormal:
    rate_per_hour: float
    active_hours: int
    n_eff: float


def fold_number(
    obs: Sequence[tuple[datetime, float]],
    t: datetime,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    *,
    abs_floor: float = 50.0,
) -> NumberNormal:
    """Compute decayed weighted median and MAD-based spread."""
    ref = ensure_utc(t)
    weighted: list[tuple[float, float]] = []
    times: list[datetime] = []
    for at, val in obs:
        w = decay_weight(at, ref, half_life_days)
        if w > 0.0:
            weighted.append((float(val), w))
            times.append(ensure_utc(at))

    if not weighted:
        return NumberNormal(median=0.0, spread=abs_floor, n_eff=0.0, span_days=0.0)

    med = weighted_median(weighted)
    abs_devs = [(abs(v - med), w) for v, w in weighted]
    mad = weighted_median(abs_devs)
    spread = max(mad * _MAD_TO_SIGMA, 0.1 * abs(med), abs_floor)
    n_eff = effective_sample_size([w for _, w in weighted])
    span_days = (
        (max(times) - min(times)).total_seconds() / 86400.0 if len(times) >= 2 else 0.0
    )
    return NumberNormal(median=med, spread=spread, n_eff=n_eff, span_days=span_days)


def fold_outcome(
    obs: Sequence[tuple[datetime, Outcome]],
    t: datetime,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    *,
    prior_alpha: float = 1.0,
    prior_beta: float = 19.0,
) -> OutcomeNormal:
    """Compute decayed fail/retry rates with a Beta(1, 19) prior."""
    ref = ensure_utc(t)
    w_total = 0.0
    w_fail = 0.0
    w_retry = 0.0
    weights: list[float] = []
    for at, outcome in obs:
        w = decay_weight(at, ref, half_life_days)
        if w <= 0.0:
            continue
        weights.append(w)
        w_total += w
        if outcome == Outcome.FAIL:
            w_fail += w
        elif outcome == Outcome.RETRY:
            w_retry += w

    denom = w_total + prior_alpha + prior_beta
    return OutcomeNormal(
        p_fail=(w_fail + prior_alpha) / denom,
        p_retry=(w_retry + prior_alpha) / denom,
        n_eff=effective_sample_size(weights),
    )


def fold_category(
    obs: Sequence[tuple[datetime, str]],
    t: datetime,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    *,
    ever_seen: Iterable[str] = (),
    top_k: int = 50,
) -> CategoryNormal:
    """Compute decayed category frequencies (top K) and undecayed ever-seen set."""
    ref = ensure_utc(t)
    seen = set(ever_seen)
    totals: dict[str, float] = {}
    grand_total = 0.0
    for at, cat in obs:
        seen.add(cat)
        w = decay_weight(at, ref, half_life_days)
        if w <= 0.0:
            continue
        totals[cat] = totals.get(cat, 0.0) + w
        grand_total += w

    if grand_total <= 0.0:
        return CategoryNormal(freq={}, seen=frozenset(seen))

    ranked = sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))[:top_k]
    freq = {k: v / grand_total for k, v in ranked}
    return CategoryNormal(freq=freq, seen=frozenset(seen))


def hour_bucket(dt: datetime) -> datetime:
    """Floor a timestamp to the start of its UTC hour."""
    u = ensure_utc(dt)
    return u.replace(minute=0, second=0, microsecond=0, tzinfo=UTC)


def fold_occurrence(
    obs: Sequence[datetime],
    t: datetime,
    active_hours: Iterable[datetime],
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> OccurrenceNormal:
    """Compute decayed occurrence rate per *active* hour.

    Inactive hours (nights, days off where the deployment saw no traffic) are
    excluded from the denominator so quiet periods do not read as "stopped".
    """
    ref = ensure_utc(t)
    weighted_hours: dict[datetime, float] = {}
    for h in active_hours:
        hb = hour_bucket(h)
        w = decay_weight(hb, ref, half_life_days)
        if w > 0.0:
            weighted_hours[hb] = w

    if not weighted_hours:
        return OccurrenceNormal(rate_per_hour=0.0, active_hours=0, n_eff=0.0)

    total_hour_w = sum(weighted_hours.values())
    weighted_events = 0.0
    for at in obs:
        hb = hour_bucket(at)
        w = weighted_hours.get(hb)
        if w is None:
            w = decay_weight(at, ref, half_life_days)
        if w > 0.0:
            weighted_events += w

    return OccurrenceNormal(
        rate_per_hour=weighted_events / total_hour_w if total_hour_w > 0.0 else 0.0,
        active_hours=len(weighted_hours),
        n_eff=effective_sample_size(list(weighted_hours.values())),
    )


def fold_occurrence_counts(
    hour_counts: Mapping[datetime, int],
    t: datetime,
    active_hours: Iterable[datetime],
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> OccurrenceNormal:
    """Count-based variant of :func:`fold_occurrence`.

    ``hour_counts`` maps an hour bucket to the number of events in that hour.
    Numerator and denominator are taken over exactly the same hours (the
    decay-weighted ``active_hours``), so the rate per active hour is independent
    of event volume and has no partial-hour bias.
    """
    ref = ensure_utc(t)
    weighted_hours: dict[datetime, float] = {}
    for h in active_hours:
        hb = hour_bucket(h)
        w = decay_weight(hb, ref, half_life_days)
        if w > 0.0:
            weighted_hours[hb] = w

    if not weighted_hours:
        return OccurrenceNormal(rate_per_hour=0.0, active_hours=0, n_eff=0.0)

    total_hour_w = sum(weighted_hours.values())
    weighted_events = 0.0
    for hb, count in hour_counts.items():
        w = weighted_hours.get(hb)
        if w is not None and count > 0:
            weighted_events += w * count

    return OccurrenceNormal(
        rate_per_hour=weighted_events / total_hour_w if total_hour_w > 0.0 else 0.0,
        active_hours=len(weighted_hours),
        n_eff=effective_sample_size(list(weighted_hours.values())),
    )
