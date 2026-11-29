"""Surprise detectors, habituation state machine, and streaming noticing engine.

Precision over recall is the guiding rule: thresholds are conservative so
doubtful cases stay quiet. All baselines are strictly causal (computed only
from observations strictly before the recent evaluation window).
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Literal

from menhir.domain.noticing import (
    Notice,
    Observation,
    Outcome,
    ValueKind,
    ensure_utc,
    make_notice_id,
)
from menhir.services.noticing_baseline import (
    DEFAULT_HALF_LIFE_DAYS,
    MAX_AGE_HALF_LIVES,
    CategoryNormal,
    NumberNormal,
    OccurrenceNormal,
    OutcomeNormal,
    abs_floor_for_signal,
    fold_category,
    fold_number,
    fold_occurrence_counts,
    fold_outcome,
    hour_bucket,
    weighted_median,
)

#: Maximum in-memory history kept per (namespace, subject, signal).
MAX_HISTORY_PER_KEY = 2000

#: Inter-arrival samples (hours) kept per OCCURRENCE key for the `stopped` gap rule.
MAX_INTERARRIVAL_SAMPLES = 200

#: Extra retention (days) beyond the decay window for per-hour structures.
HOUR_RETENTION_MARGIN_DAYS = 1.0


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])

#: Maximum evidence references attached to a single Notice.
MAX_EVIDENCE_REFS = 20

#: Thresholds for the repetition detector (occurrences within 7 days).
REPEAT_THRESHOLDS: tuple[int, ...] = (3, 5, 10, 20)

#: Only error/failure/revision category signals trigger repetition alerts (not nominal metadata like service_tier).
REPEAT_ELIGIBLE_SIGNALS: frozenset[str] = frozenset(
    {"error_code", "error_kind", "conclusion", "revisions"}
)

#: Maximum lookback for count-based recent windows so idle gaps cannot drag onset_at days into the past.
MAX_RECENT_WINDOW_SPAN = timedelta(hours=12)

#: Window after a server restart during which notices get an ``after_event`` tag.
AFTER_EVENT_WINDOW = timedelta(hours=2)

#: Habituation timing constants.
ADAPT_AFTER_DURATION = timedelta(hours=24)
ADAPT_AFTER_OBS = 50
CLEAR_CONSECUTIVE_WINDOWS = 6
COOLDOWN_DURATION = timedelta(hours=12)

DetectorMode = Literal["shift", "cusum", "both"]


def binomial_upper_tail(k: int, n: int, p: float) -> float:
    """Exact upper tail ``P(X >= k)`` for ``X ~ Binomial(n, p)``."""
    if k <= 0:
        return 1.0
    if k > n:
        return 0.0
    if p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    log_p = math.log(p)
    log_q = math.log(1.0 - p)
    lg_n1 = math.lgamma(n + 1)
    total = 0.0
    for i in range(k, n + 1):
        log_pmf = lg_n1 - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * log_p + (n - i) * log_q
        total += math.exp(log_pmf)
    return min(1.0, max(0.0, total))


def poisson_upper_tail(k: int, lam: float) -> float:
    """Exact upper tail ``P(X >= k)`` for ``X ~ Poisson(lam)``."""
    if k <= 0:
        return 1.0
    if lam <= 0.0:
        return 0.0
    # Compute 1 - P(X <= k - 1) using log-space terms for numerical stability.
    log_lam = math.log(lam)
    cdf = 0.0
    for i in range(k):
        cdf += math.exp(-lam + i * log_lam - math.lgamma(i + 1))
    return min(1.0, max(0.0, 1.0 - cdf))


@dataclass(frozen=True)
class Candidate:
    """A raw detector hit before habituation filtering."""

    kind: str  # novel | shift_up | shift_down | rate_up | burst | stopped | repeat
    detector: str
    alert_key: str
    magnitude: float
    observed: dict[str, Any]
    expected: dict[str, Any]
    onset_at: datetime
    evidence: list[tuple[str, str]]


def detect_novel(normal: CategoryNormal, obs: Observation) -> Candidate | None:
    """Fire when a CATEGORY value has never been seen before."""
    if obs.kind != ValueKind.CATEGORY or not isinstance(obs.value, str):
        return None
    if obs.value in normal.seen:
        return None
    return Candidate(
        kind="novel",
        detector="novel",
        alert_key=obs.value,
        magnitude=1.0,
        observed={"value": obs.value},
        expected={"seen_count": len(normal.seen)},
        onset_at=ensure_utc(obs.at),
        evidence=[obs.evidence_ref],
    )


def detect_shift(
    normal: NumberNormal,
    recent: Sequence[tuple[datetime, float, tuple[str, str]]],
    *,
    abs_floor: float,
    min_n_eff: float = 20.0,
    min_span_days: float = 2.0,
) -> Candidate | None:
    """Robust median-shift detector on NUMBER signals."""
    if normal.n_eff < min_n_eff or normal.span_days < min_span_days:
        return None
    if not recent:
        return None

    vals = [v for _, v, _ in recent]
    ev = [ref for _, _, ref in recent][-MAX_EVIDENCE_REFS:]
    onset = ensure_utc(recent[0][0])

    # Single extreme outlier (> 8 spreads) requires both relative and abs_floor checks too.
    if len(vals) < 5:
        latest_at, latest_val, latest_ref = recent[-1]
        diff = latest_val - normal.median
        abs_diff = abs(diff)
        rel_diff = abs_diff / max(abs(normal.median), abs_floor)
        z = abs_diff / normal.spread
        if z > 8.0 and rel_diff > 0.5 and abs_diff > abs_floor:
            kind = "shift_up" if diff > 0 else "shift_down"
            return Candidate(
                kind=kind,
                detector="shift",
                alert_key=kind,
                magnitude=z,
                observed={"value": round(latest_val, 2), "n": 1, "z": round(z, 2)},
                expected={
                    "median": round(normal.median, 2),
                    "spread": round(normal.spread, 2),
                    "n_eff": round(normal.n_eff, 1),
                },
                onset_at=ensure_utc(latest_at),
                evidence=[latest_ref],
            )
        return None

    rec_med = weighted_median([(v, 1.0) for v in vals])
    diff = rec_med - normal.median
    abs_diff = abs(diff)
    rel_diff = abs_diff / max(abs(normal.median), abs_floor)
    z = abs_diff / normal.spread
    if z > 3.0 and rel_diff > 0.5 and abs_diff > abs_floor:
        kind = "shift_up" if diff > 0 else "shift_down"
        return Candidate(
            kind=kind,
            detector="shift",
            alert_key=kind,
            magnitude=z,
            observed={"median": round(rec_med, 2), "n": len(vals), "z": round(z, 2)},
            expected={
                "median": round(normal.median, 2),
                "spread": round(normal.spread, 2),
                "n_eff": round(normal.n_eff, 1),
            },
            onset_at=onset,
            evidence=ev,
        )
    return None


def detect_cusum(
    normal: NumberNormal,
    recent: Sequence[tuple[datetime, float, tuple[str, str]]],
    *,
    abs_floor: float,
    k: float = 0.5,
    h: float = 5.0,
    min_n_eff: float = 20.0,
    min_span_days: float = 2.0,
) -> Candidate | None:
    """Two-sided standardized CUSUM detector (comparison arm to ``shift``)."""
    if normal.n_eff < min_n_eff or normal.span_days < min_span_days:
        return None
    if len(recent) < 3:
        return None

    s_pos = 0.0
    s_neg = 0.0
    for _, val, _ in recent:
        z = (val - normal.median) / normal.spread
        s_pos = max(0.0, s_pos + z - k)
        s_neg = max(0.0, s_neg - z - k)

    peak = max(s_pos, s_neg)
    if peak <= h:
        return None

    rec_med = weighted_median([(v, 1.0) for _, v, _ in recent])
    abs_diff = abs(rec_med - normal.median)
    if abs_diff <= abs_floor:
        return None

    kind = "shift_up" if s_pos >= s_neg else "shift_down"
    return Candidate(
        kind=kind,
        detector="cusum",
        alert_key=kind,
        magnitude=peak,
        observed={"median": round(rec_med, 2), "n": len(recent), "cusum": round(peak, 2)},
        expected={
            "median": round(normal.median, 2),
            "spread": round(normal.spread, 2),
            "n_eff": round(normal.n_eff, 1),
        },
        onset_at=ensure_utc(recent[0][0]),
        evidence=[ref for _, _, ref in recent][-MAX_EVIDENCE_REFS:],
    )


def detect_rate(
    normal: OutcomeNormal,
    recent: Sequence[tuple[datetime, Outcome, tuple[str, str]]],
    *,
    min_n_eff: float = 20.0,
    min_count: int = 3,
    p_threshold: float = 1e-3,
) -> Candidate | None:
    """Binomial upper-tail detector on OUTCOME failure/retry rates."""
    if normal.n_eff < min_n_eff or not recent:
        return None

    n = len(recent)
    for target, p_expected, label in (
        (Outcome.FAIL, normal.p_fail, "fail"),
        (Outcome.RETRY, normal.p_retry, "retry"),
    ):
        hits = [(at, ref) for at, out, ref in recent if out == target]
        k = len(hits)
        if k < min_count:
            continue
        p_val = binomial_upper_tail(k, n, p_expected)
        if p_val < p_threshold:
            obs_rate = k / n
            mag = obs_rate / max(p_expected, 1e-4)
            return Candidate(
                kind="rate_up",
                detector="rate",
                alert_key=label,
                magnitude=mag,
                observed={"rate": round(obs_rate, 4), "k": k, "n": n, "p_value": round(p_val, 6)},
                expected={"p_expected": round(p_expected, 4), "n_eff": round(normal.n_eff, 1)},
                onset_at=ensure_utc(hits[0][0]),
                evidence=[ref for _, ref in hits][-MAX_EVIDENCE_REFS:],
            )
    return None


#: Routine/non-incident (signal, value) pairs that should not emit `novel` notices.
NOVEL_EXCLUDED_VALUES: frozenset[tuple[str, str]] = frozenset(
    {
        ("conclusion", "cancelled"),
        ("service_tier", "default"),
    }
)


def _step_category_novel_excluded(signal: str, value: str) -> bool:
    return (signal, value) in NOVEL_EXCLUDED_VALUES


def detect_burst(
    normal: OccurrenceNormal,
    recent_hour: Sequence[tuple[datetime, tuple[str, str]]],
    *,
    min_active_hours: int = 24,
    min_count: int = 3,
    p_threshold: float = 1e-3,
    count: int | None = None,
    onset: datetime | None = None,
) -> Candidate | None:
    """Poisson upper-tail burst detector over the last hour.

    ``count``/``onset`` let the caller pass the true last-hour event count and first
    event time when ``recent_hour`` only carries a bounded sample of evidence refs.
    """
    if normal.active_hours < min_active_hours:
        return None
    k = count if count is not None else len(recent_hour)
    if k < min_count:
        return None
    lam = max(normal.rate_per_hour, 1e-6)
    if k <= lam:
        # P(X >= k) is at least ~0.5 here; skip the O(k) tail sum on high-volume streams.
        return None
    if lam >= 50.0 and k < lam + 3.0 * math.sqrt(lam):
        # Within 3 sigma on a high-volume stream: the (right-skewed) tail is far above p_threshold.
        return None
    p_val = poisson_upper_tail(k, lam)
    if p_val < p_threshold:
        return Candidate(
            kind="rate_up",
            detector="burst",
            alert_key="burst",
            magnitude=k / lam,
            observed={"count_1h": k, "p_value": round(p_val, 6)},
            expected={"rate_per_hour": round(normal.rate_per_hour, 3), "active_hours": normal.active_hours},
            onset_at=ensure_utc(onset if onset is not None else recent_hour[0][0]),
            evidence=[ref for _, ref in recent_hour][-MAX_EVIDENCE_REFS:],
        )
    return None


def detect_stopped(
    normal: OccurrenceNormal,
    observed_in_3_active_hours: int,
    t: datetime,
    *,
    deployment_active: bool,
    evidence: Sequence[tuple[str, str]] = (),
    min_active_hours: int = 72,
    min_expected_count: float = 3.0,
    gap_active_hours: int = 3,
) -> Candidate | None:
    """Detect when a regularly active stream is silent over a gap of active hours.

    The caller guarantees the gap already exceeds max(3 active hours, 4x the median
    inter-arrival); here the expected count over the gap must be at least ``min_expected_count``.
    """
    if not deployment_active or normal.active_hours < min_active_hours:
        return None
    expected_gap = normal.rate_per_hour * float(gap_active_hours)
    if expected_gap < min_expected_count:
        return None
    if observed_in_3_active_hours != 0:
        return None
    expected_3h = normal.rate_per_hour * 3.0
    return Candidate(
        kind="stopped",
        detector="stopped",
        alert_key="stopped",
        magnitude=expected_3h,
        observed={"count_3_active_h": 0, "gap_active_h": gap_active_hours},
        expected={
            "expected_3_active_h": round(expected_3h, 2),
            "expected_gap": round(expected_gap, 2),
            "active_hours": normal.active_hours,
        },
        onset_at=ensure_utc(t),
        evidence=list(evidence)[-MAX_EVIDENCE_REFS:],
    )


def detect_repeat(
    recent_7d: Sequence[tuple[datetime, tuple[str, str]]],
    *,
    alert_key: str,
    fired_thresholds: set[int],
) -> tuple[Candidate | None, int | None]:
    """Fire when the same (subject, category) crosses 3, 5, 10, or 20 in 7 days."""
    count = len(recent_7d)
    eligible = [th for th in REPEAT_THRESHOLDS if count >= th and th not in fired_thresholds]
    if not eligible:
        return None, None
    threshold = max(eligible)
    return (
        Candidate(
            kind="repeat",
            detector="repeat",
            alert_key=alert_key,
            magnitude=float(count),
            observed={"count_7d": count, "threshold": threshold},
            expected={"window_days": 7},
            onset_at=ensure_utc(recent_7d[0][0]),
            evidence=[ref for _, ref in recent_7d][-MAX_EVIDENCE_REFS:],
        ),
        threshold,
    )


@dataclass
class HabituationEntry:
    state: str = "NORMAL"  # NORMAL | ALERTED | ADAPTED
    onset_at: datetime | None = None
    last_notice_id: str | None = None
    last_notice_at: datetime | None = None
    magnitude: float = 0.0
    obs_since_onset: int = 0
    clear_streak: int = 0
    cooldown_until: datetime | None = None
    baseline_reset_at: datetime | None = None
    alerted_expected: dict[str, Any] = field(default_factory=dict)
    #: Hour window of the last candidate or counted clear window (clears count windows, not observations).
    last_window: datetime | None = None
    #: Snapshot used to build a ``cleared`` notice when ``finish`` flushes a pending clear.
    pending: dict[str, Any] | None = None


class HabituationState:
    """Per-key habituation state machine."""

    def __init__(self) -> None:
        self.entries: dict[str, HabituationEntry] = {}

    def entry(self, key: str) -> HabituationEntry:
        ent = self.entries.get(key)
        if ent is None:
            ent = HabituationEntry()
            self.entries[key] = ent
        return ent

    def baseline_reset_at(self, key: str) -> datetime | None:
        ent = self.entries.get(key)
        return ent.baseline_reset_at if ent is not None else None

    def clear_baseline_reset(self, key: str) -> None:
        ent = self.entries.get(key)
        if ent is not None:
            ent.baseline_reset_at = None

    def process_candidate(
        self,
        *,
        key: str,
        namespace: str,
        subject: str,
        signal: str,
        candidate: Candidate,
        now: datetime,
        after_event: str | None,
    ) -> list[Notice]:
        ent = self.entry(key)
        now_utc = ensure_utc(now)
        ent.clear_streak = 0
        ent.last_window = hour_bucket(now_utc)
        ent.pending = {
            "namespace": namespace,
            "subject": subject,
            "signal": signal,
            "detector": candidate.detector,
            "alert_key": candidate.alert_key,
            "observed": dict(candidate.observed),
            "expected": dict(candidate.expected),
            "evidence": list(candidate.evidence),
        }

        if ent.state == "NORMAL":
            if ent.cooldown_until is not None and now_utc < ent.cooldown_until:
                return []
            nid = make_notice_id(
                namespace=namespace,
                subject=subject,
                signal=signal,
                detector=candidate.detector,
                alert_key=candidate.alert_key,
                onset_at=candidate.onset_at,
            )
            ent.state = "ALERTED"
            ent.onset_at = candidate.onset_at
            ent.last_notice_id = nid
            ent.last_notice_at = now_utc
            ent.magnitude = candidate.magnitude
            ent.obs_since_onset = 1
            ent.alerted_expected = dict(candidate.expected)
            return [
                Notice(
                    notice_id=nid,
                    kind=candidate.kind,
                    subject=subject,
                    signal=signal,
                    namespace=namespace,
                    detector=candidate.detector,
                    onset_at=candidate.onset_at,
                    noticed_at=now_utc,
                    observed=dict(candidate.observed),
                    expected=dict(candidate.expected),
                    evidence=list(candidate.evidence),
                    after_event=after_event,
                )
            ]

        if ent.state == "ALERTED":
            ent.obs_since_onset += 1
            notices: list[Notice] = []
            # Re-emit only if magnitude escalated >= 2x the alerted magnitude.
            if ent.magnitude > 0.0 and candidate.magnitude >= 2.0 * ent.magnitude:
                nid = make_notice_id(
                    namespace=namespace,
                    subject=subject,
                    signal=signal,
                    detector=candidate.detector,
                    alert_key=f"{candidate.alert_key}:escalated",
                    onset_at=now_utc,
                )
                ent.last_notice_id = nid
                ent.last_notice_at = now_utc
                ent.magnitude = candidate.magnitude
                notices.append(
                    Notice(
                        notice_id=nid,
                        kind=candidate.kind,
                        subject=subject,
                        signal=signal,
                        namespace=namespace,
                        detector=candidate.detector,
                        onset_at=ent.onset_at or candidate.onset_at,
                        noticed_at=now_utc,
                        observed=dict(candidate.observed),
                        expected=dict(candidate.expected),
                        evidence=list(candidate.evidence),
                        after_event=after_event,
                    )
                )

            # Check adaptation: still shifted after 24h or 50 obs since onset.
            assert ent.onset_at is not None
            if (now_utc - ent.onset_at) >= ADAPT_AFTER_DURATION or ent.obs_since_onset >= ADAPT_AFTER_OBS:
                ent.state = "ADAPTED"
                ent.baseline_reset_at = ent.onset_at
                nid = make_notice_id(
                    namespace=namespace,
                    subject=subject,
                    signal=signal,
                    detector=candidate.detector,
                    alert_key=f"{candidate.alert_key}:adapted",
                    onset_at=now_utc,
                )
                ent.last_notice_id = nid
                ent.last_notice_at = now_utc
                notices.append(
                    Notice(
                        notice_id=nid,
                        kind="adapted",
                        subject=subject,
                        signal=signal,
                        namespace=namespace,
                        detector=candidate.detector,
                        onset_at=ent.onset_at,
                        noticed_at=now_utc,
                        observed=dict(candidate.observed),
                        expected=dict(ent.alerted_expected),
                        evidence=list(candidate.evidence),
                        after_event=after_event,
                    )
                )
            return notices

        # ADAPTED: suppress further alerts while shifted.
        return []

    def process_clear(
        self,
        *,
        key: str,
        namespace: str,
        subject: str,
        signal: str,
        detector: str,
        alert_key: str,
        now: datetime,
        observed: dict[str, Any],
        expected: dict[str, Any],
        evidence: Sequence[tuple[str, str]] = (),
        force: bool = False,
    ) -> list[Notice]:
        ent = self.entries.get(key)
        if ent is None or ent.state == "NORMAL":
            return []
        now_utc = ensure_utc(now)
        window = hour_bucket(now_utc)
        ent.pending = {
            "namespace": namespace,
            "subject": subject,
            "signal": signal,
            "detector": detector,
            "alert_key": alert_key,
            "observed": dict(observed),
            "expected": dict(expected),
            "evidence": list(evidence),
        }
        if force:
            ent.clear_streak = CLEAR_CONSECUTIVE_WINDOWS
        elif ent.last_window is None or window > ent.last_window:
            # One count per consecutive scoring window (hour), not per observation.
            ent.clear_streak += 1
            ent.last_window = window
        if ent.clear_streak < CLEAR_CONSECUTIVE_WINDOWS:
            return []
        return self._finish_clear(
            ent,
            namespace=namespace,
            subject=subject,
            signal=signal,
            detector=detector,
            alert_key=alert_key,
            now_utc=now_utc,
            observed=observed,
            expected=expected,
            evidence=evidence,
        )

    def flush_clears(self, now: datetime) -> list[Notice]:
        """Emit ``cleared`` for keys whose quiet windows have elapsed by ``now`` (end of replay)."""
        now_utc = ensure_utc(now)
        now_window = hour_bucket(now_utc)
        notices: list[Notice] = []
        for key in sorted(self.entries):
            ent = self.entries[key]
            pend = ent.pending
            if ent.state == "NORMAL" or pend is None or ent.last_window is None:
                continue
            # `stopped` clears only when the stream returns.
            if pend["detector"] == "stopped":
                continue
            idle = max(0, int((now_window - ent.last_window).total_seconds() // 3600))
            if ent.clear_streak + idle < CLEAR_CONSECUTIVE_WINDOWS:
                continue
            # Stamp the clear at the hour the quiet threshold was crossed, never at `now`: a
            # rebuild re-runs this replay at a moving clock and must reproduce the same notice id.
            remaining = max(0, CLEAR_CONSECUTIVE_WINDOWS - ent.clear_streak)
            clear_at = min(ent.last_window + timedelta(hours=remaining), now_utc)
            notices.extend(
                self._finish_clear(
                    ent,
                    namespace=pend["namespace"],
                    subject=pend["subject"],
                    signal=pend["signal"],
                    detector=pend["detector"],
                    alert_key=pend["alert_key"],
                    now_utc=clear_at,
                    observed=pend["observed"],
                    expected=pend["expected"],
                    evidence=pend["evidence"],
                )
            )
        return notices

    def _finish_clear(
        self,
        ent: HabituationEntry,
        *,
        namespace: str,
        subject: str,
        signal: str,
        detector: str,
        alert_key: str,
        now_utc: datetime,
        observed: dict[str, Any],
        expected: dict[str, Any],
        evidence: Sequence[tuple[str, str]],
    ) -> list[Notice]:
        prev_state = ent.state
        prev_onset = ent.onset_at or now_utc
        ent.state = "NORMAL"
        ent.clear_streak = 0
        ent.obs_since_onset = 0
        ent.magnitude = 0.0
        ent.cooldown_until = now_utc + COOLDOWN_DURATION

        if prev_state == "ALERTED":
            nid = make_notice_id(
                namespace=namespace,
                subject=subject,
                signal=signal,
                detector=detector,
                alert_key=f"{alert_key}:cleared",
                onset_at=now_utc,
            )
            ent.last_notice_id = nid
            ent.last_notice_at = now_utc
            return [
                Notice(
                    notice_id=nid,
                    kind="cleared",
                    subject=subject,
                    signal=signal,
                    namespace=namespace,
                    detector=detector,
                    onset_at=prev_onset,
                    noticed_at=now_utc,
                    observed=dict(observed),
                    expected=dict(expected),
                    evidence=list(evidence)[-MAX_EVIDENCE_REFS:],
                    after_event=None,
                )
            ]
        return []


class NoticingEngine:
    """Streaming causal noticing engine used by P0 replay and P1 equivalence tests."""

    def __init__(
        self,
        *,
        detector_mode: DetectorMode = "shift",
        half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
        restart_markers: Sequence[datetime] = (),
        score_since: datetime | None = None,
    ) -> None:
        self.detector_mode: DetectorMode = detector_mode
        self.half_life_days = half_life_days
        self.restart_markers = sorted(ensure_utc(m) for m in restart_markers)
        self.score_since = ensure_utc(score_since) if score_since is not None else None

        self.habituation = HabituationState()
        self._num_history: dict[tuple[str, str, str], deque[tuple[datetime, float, tuple[str, str]]]] = {}
        self._out_history: dict[tuple[str, str, str], deque[tuple[datetime, Outcome, tuple[str, str]]]] = {}
        self._cat_history: dict[tuple[str, str, str], deque[tuple[datetime, str, tuple[str, str]]]] = {}
        self._cat_ever_seen: dict[tuple[str, str, str], set[str]] = {}
        self._num_first_seen: dict[tuple[str, str, str], datetime] = {}
        self._num_evicted: set[tuple[str, str, str]] = set()
        # OCCURRENCE: per-hour counts (pruned to the decay window), a trailing-hour timestamp window,
        # a small evidence-ref deque, last arrival, and recent inter-arrival gaps in hours.
        self._occ_counts: dict[tuple[str, str, str], dict[datetime, int]] = {}
        self._occ_window: dict[tuple[str, str, str], deque[datetime]] = {}
        self._occ_refs: dict[tuple[str, str, str], deque[tuple[datetime, tuple[str, str]]]] = {}
        self._occ_last: dict[tuple[str, str, str], datetime] = {}
        self._occ_interarrival: dict[tuple[str, str, str], deque[float]] = {}
        self._occ_floor: dict[tuple[str, str, str], datetime] = {}
        self._repeat_fired: dict[tuple[str, str, str, str], set[int]] = {}
        self._domain_ns_hour_evidence: dict[tuple[str, str], dict[datetime, list[tuple[str, str]]]] = {}
        self._last_hour_checked: datetime | None = None

        # Coverage diagnostics: keys where a detector skipped due to insufficient history.
        self.suppressed_below_min_history: dict[tuple[str, str, str], int] = {}

    @staticmethod
    def _activity_domain(subject: str) -> str:
        prefix = subject.split("/", 1)[0]
        if prefix in {"ci", "test"}:
            return prefix
        return "menhir"

    def _after_event(self, onset_at: datetime, *, subject: str) -> str | None:
        if self._activity_domain(subject) != "menhir":
            return None
        onset = ensure_utc(onset_at)
        best: datetime | None = None
        for marker in self.restart_markers:
            if marker <= onset and (onset - marker) <= AFTER_EVENT_WINDOW:
                best = marker
            elif marker > onset:
                break
        if best is None:
            return None
        return f"restart at {best.strftime('%Y-%m-%d %H:%M UTC')}"

    def _is_scoring(self, t: datetime) -> bool:
        if self.score_since is None:
            return True
        return ensure_utc(t) >= self.score_since

    def _record_below_min(self, key: tuple[str, str, str]) -> None:
        self.suppressed_below_min_history[key] = self.suppressed_below_min_history.get(key, 0) + 1

    def _occ_floor_for(self, skey: tuple[str, str, str], hkey: str) -> datetime | None:
        """Earliest active hour usable for an OCCURRENCE baseline (post-adaptation reset aware)."""
        floor = self._occ_floor.get(skey)
        reset = self.habituation.baseline_reset_at(hkey)
        if reset is not None:
            boundary = hour_bucket(reset) + timedelta(hours=1)
            floor = boundary if floor is None else max(floor, boundary)
        return floor

    def _maybe_finish_reset(self, skey: tuple[str, str, str], hkey: str) -> None:
        """New OCCURRENCE baseline has min history: make the reset floor permanent, clear the marker."""
        reset = self.habituation.baseline_reset_at(hkey)
        if reset is None:
            return
        boundary = hour_bucket(reset) + timedelta(hours=1)
        prev = self._occ_floor.get(skey)
        self._occ_floor[skey] = boundary if prev is None else max(prev, boundary)
        counts = self._occ_counts.get(skey)
        if counts is not None:
            for h in [h for h in counts if h < boundary]:
                del counts[h]
        self.habituation.clear_baseline_reset(hkey)

    def _prune_hours(self, cur_hour: datetime) -> None:
        """Drop per-hour state older than the decay window (such hours carry zero weight)."""
        cutoff = cur_hour - timedelta(
            days=MAX_AGE_HALF_LIVES * self.half_life_days + HOUR_RETENTION_MARGIN_DAYS
        )
        for counts in self._occ_counts.values():
            for h in [h for h in counts if h < cutoff]:
                del counts[h]
        for ev_map in self._domain_ns_hour_evidence.values():
            for h in [h for h in ev_map if h < cutoff]:
                del ev_map[h]

    def step(self, obs: Observation) -> list[Notice]:
        """Ingest one observation in time order and return any emitted notices."""
        at = ensure_utc(obs.at)
        cur_hour = hour_bucket(at)
        notices: list[Notice] = []

        # Evaluate `stopped` over completed prior active hours BEFORE marking `cur_hour` active,
        # so a returning tool's own arriving call never triggers a false `stopped` alert.
        if self._last_hour_checked is None:
            self._last_hour_checked = cur_hour
        elif cur_hour > self._last_hour_checked:
            if self._is_scoring(at):
                notices.extend(self._check_stopped_all(at, include_current_hour=False))
            self._last_hour_checked = cur_hour
            self._prune_hours(cur_hour)

        domain = self._activity_domain(obs.subject)
        hour_refs = self._domain_ns_hour_evidence.setdefault((domain, obs.namespace), {}).setdefault(
            cur_hour, []
        )
        if len(hour_refs) < 5 and obs.evidence_ref not in hour_refs:
            hour_refs.append(obs.evidence_ref)

        skey = (obs.namespace, obs.subject, obs.signal)

        if obs.kind == ValueKind.NUMBER and isinstance(obs.value, (int, float)):
            notices.extend(self._step_number(skey, obs, at, float(obs.value)))
        elif obs.kind == ValueKind.OUTCOME and isinstance(obs.value, Outcome):
            notices.extend(self._step_outcome(skey, obs, at, obs.value))
        elif obs.kind == ValueKind.CATEGORY and isinstance(obs.value, str):
            notices.extend(self._step_category(skey, obs, at, obs.value))
        elif obs.kind == ValueKind.OCCURRENCE:
            notices.extend(self._step_occurrence(skey, obs, at))

        return notices

    def finish(self, t: datetime) -> list[Notice]:
        """Flush end-of-window checks (e.g. ``stopped``)."""
        ref = ensure_utc(t)
        if not self._is_scoring(ref):
            return []
        notices = self._check_stopped_all(ref, include_current_hour=True)
        notices.extend(self.habituation.flush_clears(ref))
        return notices

    def _step_number(
        self,
        skey: tuple[str, str, str],
        obs: Observation,
        at: datetime,
        val: float,
    ) -> list[Notice]:
        hist = self._num_history.setdefault(skey, deque(maxlen=MAX_HISTORY_PER_KEY))
        # first_seen is tracked apart from the capped deque so busy streams keep a true span.
        if skey not in self._num_first_seen:
            self._num_first_seen[skey] = at
        if len(hist) == hist.maxlen:
            self._num_evicted.add(skey)
        hist.append((at, val, obs.evidence_ref))
        if not self._is_scoring(at):
            return []

        # Recent window: last 5 obs (bounded to MAX_RECENT_WINDOW_SPAN) OR last 1 hour, whichever has more.
        hour_ago = at - timedelta(hours=1)
        span_floor = at - MAX_RECENT_WINDOW_SPAN
        by_time = [item for item in hist if item[0] >= hour_ago]
        by_count = [item for item in list(hist)[-5:] if item[0] >= span_floor]
        recent = by_time if len(by_time) >= len(by_count) else by_count
        recent_start = recent[0][0]

        detectors = ("shift", "cusum") if self.detector_mode == "both" else (self.detector_mode,)
        floor = abs_floor_for_signal(obs.signal)
        notices: list[Notice] = []

        for det_name in detectors:
            # Causal baseline: strictly before recent window (and after any adaptation reset).
            hkey_up = f"{obs.namespace}|{obs.subject}|{obs.signal}|{det_name}|shift_up"
            hkey_dn = f"{obs.namespace}|{obs.subject}|{obs.signal}|{det_name}|shift_down"
            reset_candidates = [
                ts for ts in (self.habituation.baseline_reset_at(hkey_up), self.habituation.baseline_reset_at(hkey_dn))
                if ts is not None
            ]
            reset_floor = max(reset_candidates) if reset_candidates else None
            prior = [
                (t_i, v_i)
                for t_i, v_i, _ in hist
                if t_i < recent_start and (reset_floor is None or t_i >= reset_floor)
            ]
            normal = fold_number(prior, recent_start, self.half_life_days, abs_floor=floor)
            if prior and skey in self._num_evicted:
                # The deque dropped old observations: measure the span from first_seen instead.
                span_start = max(
                    self._num_first_seen[skey],
                    recent_start - timedelta(days=MAX_AGE_HALF_LIVES * self.half_life_days),
                )
                if reset_floor is not None:
                    span_start = max(span_start, reset_floor)
                span_days = (prior[-1][0] - span_start).total_seconds() / 86400.0
                if span_days > normal.span_days:
                    normal = replace(normal, span_days=span_days)
            if normal.n_eff < 20.0 or normal.span_days < 2.0:
                self._record_below_min(skey)
                continue
            if reset_floor is not None:
                # New baseline has min history: drop pre-reset history and clear the reset markers.
                while hist and hist[0][0] < reset_floor:
                    hist.popleft()
                self.habituation.clear_baseline_reset(hkey_up)
                self.habituation.clear_baseline_reset(hkey_dn)
                reset_floor = None

            if det_name == "shift":
                cand = detect_shift(normal, recent, abs_floor=floor)
            else:
                cand = detect_cusum(normal, recent, abs_floor=floor)

            if cand is not None:
                hkey = f"{obs.namespace}|{obs.subject}|{obs.signal}|{det_name}|{cand.alert_key}"
                notices.extend(
                    self.habituation.process_candidate(
                        key=hkey,
                        namespace=obs.namespace,
                        subject=obs.subject,
                        signal=obs.signal,
                        candidate=cand,
                        now=at,
                        after_event=self._after_event(cand.onset_at, subject=obs.subject),
                    )
                )
            else:
                rec_med = weighted_median([(v, 1.0) for _, v, _ in recent])
                rec_ev = [ref for _, _, ref in recent][-MAX_EVIDENCE_REFS:]
                for direction, hkey in (("shift_up", hkey_up), ("shift_down", hkey_dn)):
                    notices.extend(
                        self.habituation.process_clear(
                            key=hkey,
                            namespace=obs.namespace,
                            subject=obs.subject,
                            signal=obs.signal,
                            detector=det_name,
                            alert_key=direction,
                            now=at,
                            observed={"median": round(rec_med, 2), "n": len(recent)},
                            expected={"median": round(normal.median, 2), "spread": round(normal.spread, 2)},
                            evidence=rec_ev,
                        )
                    )
        return notices

    def _step_outcome(
        self,
        skey: tuple[str, str, str],
        obs: Observation,
        at: datetime,
        outcome: Outcome,
    ) -> list[Notice]:
        hist = self._out_history.setdefault(skey, deque(maxlen=MAX_HISTORY_PER_KEY))
        hist.append((at, outcome, obs.evidence_ref))
        if not self._is_scoring(at):
            return []

        hour_ago = at - timedelta(hours=1)
        span_floor = at - MAX_RECENT_WINDOW_SPAN
        by_time = [item for item in hist if item[0] >= hour_ago]
        by_count = [item for item in list(hist)[-20:] if item[0] >= span_floor]
        recent = by_time if len(by_time) >= len(by_count) else by_count
        recent_start = recent[0][0]

        rate_keys = [f"{obs.namespace}|{obs.subject}|{obs.signal}|rate|{label}" for label in ("fail", "retry")]
        reset_candidates = [ts for ts in (self.habituation.baseline_reset_at(k) for k in rate_keys) if ts is not None]
        reset_floor = max(reset_candidates) if reset_candidates else None
        prior = [
            (t_i, o_i)
            for t_i, o_i, _ in hist
            if t_i < recent_start and (reset_floor is None or t_i >= reset_floor)
        ]
        normal = fold_outcome(prior, recent_start, self.half_life_days)
        if normal.n_eff < 20.0:
            self._record_below_min(skey)
            return []
        if reset_floor is not None:
            # New baseline has min history: drop pre-reset history and clear the reset marker.
            while hist and hist[0][0] < reset_floor:
                hist.popleft()
            for k in rate_keys:
                self.habituation.clear_baseline_reset(k)

        cand = detect_rate(normal, recent)
        notices: list[Notice] = []
        if cand is not None:
            hkey = f"{obs.namespace}|{obs.subject}|{obs.signal}|rate|{cand.alert_key}"
            notices.extend(
                self.habituation.process_candidate(
                    key=hkey,
                    namespace=obs.namespace,
                    subject=obs.subject,
                    signal=obs.signal,
                    candidate=cand,
                    now=at,
                    after_event=self._after_event(cand.onset_at, subject=obs.subject),
                )
            )
        else:
            rec_ev = [ref for _, _, ref in recent][-MAX_EVIDENCE_REFS:]
            for label in ("fail", "retry"):
                hkey = f"{obs.namespace}|{obs.subject}|{obs.signal}|rate|{label}"
                notices.extend(
                    self.habituation.process_clear(
                        key=hkey,
                        namespace=obs.namespace,
                        subject=obs.subject,
                        signal=obs.signal,
                        detector="rate",
                        alert_key=label,
                        now=at,
                        observed={"n": len(recent)},
                        expected={"p_fail": round(normal.p_fail, 4), "p_retry": round(normal.p_retry, 4)},
                        evidence=rec_ev,
                    )
                )
        return notices

    def _step_category(
        self,
        skey: tuple[str, str, str],
        obs: Observation,
        at: datetime,
        value: str,
    ) -> list[Notice]:
        repeat_only = obs.context.get("repeat_only") == "1"
        ever = self._cat_ever_seen.setdefault(skey, set())
        hist = self._cat_history.setdefault(skey, deque(maxlen=MAX_HISTORY_PER_KEY))
        notices: list[Notice] = []

        # Novel detector (not used for repeat-only streams or routine non-incident values).
        if not repeat_only:
            normal = fold_category([(t_i, v_i) for t_i, v_i, _ in hist], at, self.half_life_days, ever_seen=ever)
            cand = None if _step_category_novel_excluded(obs.signal, value) else detect_novel(normal, obs)
            ever.add(value)
            if cand is not None and self._is_scoring(at):
                nid = make_notice_id(
                    namespace=obs.namespace,
                    subject=obs.subject,
                    signal=obs.signal,
                    detector="novel",
                    alert_key=value,
                    onset_at=at,
                )
                notices.append(
                    Notice(
                        notice_id=nid,
                        kind="novel",
                        subject=obs.subject,
                        signal=obs.signal,
                        namespace=obs.namespace,
                        detector="novel",
                        onset_at=at,
                        noticed_at=at,
                        observed=dict(cand.observed),
                        expected=dict(cand.expected),
                        evidence=list(cand.evidence),
                        after_event=self._after_event(at, subject=obs.subject),
                    )
                )

        hist.append((at, value, obs.evidence_ref))

        # Repeat detector: only on error/failure/revision categories (not nominal metadata like service_tier).
        if not repeat_only and obs.signal not in REPEAT_ELIGIBLE_SIGNALS:
            return notices
        # Routine values (e.g. cancelled CI conclusions) are excluded from repeat as well as novel.
        if _step_category_novel_excluded(obs.signal, value):
            return notices

        seven_days_ago = at - timedelta(days=7)
        same_7d = [(t_i, ref_i) for t_i, v_i, ref_i in hist if v_i == value and t_i >= seven_days_ago]
        rkey = (obs.namespace, obs.subject, obs.signal, value)
        fired = self._repeat_fired.setdefault(rkey, set())
        # Re-arm once the rolling 7-day count falls below the first threshold.
        if len(same_7d) < REPEAT_THRESHOLDS[0]:
            fired.clear()
        rcand, threshold = detect_repeat(same_7d, alert_key=value, fired_thresholds=fired)
        if rcand is not None and threshold is not None:
            fired.add(threshold)
            if self._is_scoring(at):
                nid = make_notice_id(
                    namespace=obs.namespace,
                    subject=obs.subject,
                    signal=obs.signal,
                    detector="repeat",
                    alert_key=f"{value}:{threshold}",
                    onset_at=at,
                )
                notices.append(
                    Notice(
                        notice_id=nid,
                        kind="repeat",
                        subject=obs.subject,
                        signal=obs.signal,
                        namespace=obs.namespace,
                        detector="repeat",
                        onset_at=rcand.onset_at,
                        noticed_at=at,
                        observed=dict(rcand.observed),
                        expected=dict(rcand.expected),
                        evidence=list(rcand.evidence),
                        after_event=self._after_event(rcand.onset_at, subject=obs.subject),
                    )
                )
        return notices

    def _step_occurrence(
        self,
        skey: tuple[str, str, str],
        obs: Observation,
        at: datetime,
    ) -> list[Notice]:
        # Per-hour counts (bounded by the decay window) replace raw event history so the
        # rate fold's numerator and denominator cover the same hours at any event volume.
        counts = self._occ_counts.setdefault(skey, {})
        at_hour = hour_bucket(at)
        counts[at_hour] = counts.get(at_hour, 0) + 1
        hour_ago = at - timedelta(hours=1)
        window = self._occ_window.setdefault(skey, deque())
        window.append(at)
        while window and window[0] < hour_ago:
            window.popleft()
        refs = self._occ_refs.setdefault(skey, deque(maxlen=MAX_EVIDENCE_REFS))
        refs.append((at, obs.evidence_ref))
        last_at = self._occ_last.get(skey)
        if last_at is not None:
            inter = self._occ_interarrival.setdefault(skey, deque(maxlen=MAX_INTERARRIVAL_SAMPLES))
            inter.append(max(0.0, (at - last_at).total_seconds() / 3600.0))
        self._occ_last[skey] = at
        if not self._is_scoring(at):
            return []

        count_1h = len(window)
        recent_hour = [(t_i, ref_i) for t_i, ref_i in refs if t_i >= hour_ago]
        activity_key = (self._activity_domain(obs.subject), obs.namespace)
        domain_hours = self._domain_ns_hour_evidence.get(activity_key, {})
        burst_hkey = f"{obs.namespace}|{obs.subject}|{obs.signal}|burst|burst"
        floor = self._occ_floor_for(skey, burst_hkey)
        prior_active_hours = [
            h for h in domain_hours if h < hour_bucket(hour_ago) and (floor is None or h >= floor)
        ]
        normal = fold_occurrence_counts(counts, hour_ago, prior_active_hours, self.half_life_days)

        notices: list[Notice] = []
        recent_ev = [ref for _, ref in recent_hour][-MAX_EVIDENCE_REFS:]
        # Any new occurrence clears a `stopped` alarm immediately.
        stopped_hkey = f"{obs.namespace}|{obs.subject}|{obs.signal}|stopped|stopped"
        if stopped_hkey in self.habituation.entries and self.habituation.entries[stopped_hkey].state != "NORMAL":
            notices.extend(
                self.habituation.process_clear(
                    key=stopped_hkey,
                    namespace=obs.namespace,
                    subject=obs.subject,
                    signal=obs.signal,
                    detector="stopped",
                    alert_key="stopped",
                    now=at,
                    observed={"count_1h": count_1h},
                    expected={"rate_per_hour": round(normal.rate_per_hour, 3)},
                    evidence=recent_ev,
                    force=True,
                )
            )

        if normal.active_hours < 24:
            self._record_below_min(skey)
            return notices
        self._maybe_finish_reset(skey, burst_hkey)

        cand = detect_burst(normal, recent_hour, count=count_1h, onset=window[0])
        if cand is not None:
            notices.extend(
                self.habituation.process_candidate(
                    key=burst_hkey,
                    namespace=obs.namespace,
                    subject=obs.subject,
                    signal=obs.signal,
                    candidate=cand,
                    now=at,
                    after_event=self._after_event(cand.onset_at, subject=obs.subject),
                )
            )
        else:
            notices.extend(
                self.habituation.process_clear(
                    key=burst_hkey,
                    namespace=obs.namespace,
                    subject=obs.subject,
                    signal=obs.signal,
                    detector="burst",
                    alert_key="burst",
                    now=at,
                    observed={"count_1h": count_1h},
                    expected={"rate_per_hour": round(normal.rate_per_hour, 3)},
                    evidence=recent_ev,
                )
            )
        return notices

    def _check_stopped_all(self, t: datetime, *, include_current_hour: bool = True) -> list[Notice]:
        """Evaluate ``stopped`` across all tracked OCCURRENCE streams."""
        cur_hour = hour_bucket(t)
        notices: list[Notice] = []
        for skey, counts in self._occ_counts.items():
            ns, subject, signal = skey
            domain = self._activity_domain(subject)
            ev_map = self._domain_ns_hour_evidence.get((domain, ns), {})
            if include_current_hour:
                sorted_hours = sorted(h for h in ev_map if h <= cur_hour)
            else:
                sorted_hours = sorted(h for h in ev_map if h < cur_hour)
            if len(sorted_hours) < 3:
                continue
            recent_3_list = sorted_hours[-3:]
            deployment_active = (cur_hour - sorted_hours[-1]) <= timedelta(hours=2)
            if not deployment_active:
                continue
            last_at = self._occ_last.get(skey)
            if last_at is None:
                continue
            # Gap = completed-or-current active hours after the stream's last event.
            last_hour = hour_bucket(last_at)
            gap_hours = [h for h in sorted_hours if h > last_hour]
            if len(gap_hours) < 3:
                continue
            gap_start = gap_hours[0]
            inter = self._occ_interarrival.get(skey)
            median_inter_h = _median(list(inter)) if inter else 0.0
            wall_gap_h = (ensure_utc(t) - last_at).total_seconds() / 3600.0
            if wall_gap_h < 4.0 * median_inter_h:
                continue
            stopped_hkey = f"{ns}|{subject}|{signal}|stopped|stopped"
            floor = self._occ_floor_for(skey, stopped_hkey)
            prior_active_hours = [h for h in sorted_hours if h < gap_start and (floor is None or h >= floor)]
            normal = fold_occurrence_counts(counts, gap_start, prior_active_hours, self.half_life_days)
            if normal.active_hours < 72:
                continue
            self._maybe_finish_reset(skey, stopped_hkey)
            activity_refs: list[tuple[str, str]] = []
            for h_ts in recent_3_list:
                for ref in ev_map.get(h_ts, ()):
                    if ref not in activity_refs:
                        activity_refs.append(ref)
            cand = detect_stopped(
                normal,
                0,
                t,
                deployment_active=deployment_active,
                evidence=activity_refs,
                gap_active_hours=len(gap_hours),
            )
            if cand is not None:
                hkey = stopped_hkey
                notices.extend(
                    self.habituation.process_candidate(
                        key=hkey,
                        namespace=ns,
                        subject=subject,
                        signal=signal,
                        candidate=cand,
                        now=t,
                        after_event=self._after_event(t, subject=subject),
                    )
                )
        return notices
