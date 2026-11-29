"""Offline unit tests for menhir.services.noticing_detectors."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from menhir.domain.noticing import Observation, Outcome, ValueKind
from menhir.services.noticing_detectors import NoticingEngine


def _t(day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


def _num_obs(at: datetime, val: float, idx: int, subject: str = "ci/archolith_menhir/tests/offline") -> Observation:
    return Observation(
        subject=subject,
        signal="duration_ms",
        kind=ValueKind.NUMBER,
        value=val,
        at=at,
        namespace="_deployment",
        evidence_ref=("ci_runs", f"r{idx}"),
    )


def test_shift_suppressed_below_min_history() -> None:
    eng = NoticingEngine(detector_mode="shift")
    notices = []
    # Only 10 baseline observations over 1 day -> below n_eff>=20 and span>=2d.
    for i in range(10):
        notices.extend(eng.step(_num_obs(_t(1, i), 1000.0, i)))
    for i in range(6):
        notices.extend(eng.step(_num_obs(_t(2, i), 5000.0, 100 + i)))
    assert notices == []
    assert eng.suppressed_below_min_history


def test_single_moderate_outlier_is_not_a_notice() -> None:
    eng = NoticingEngine(detector_mode="shift")
    notices = []
    # Build 4 days of steady 1000ms (48 obs)
    idx = 0
    for day in range(1, 5):
        for h in range(0, 24, 2):
            notices.extend(eng.step(_num_obs(_t(day, h), 1000.0 + (idx % 3) * 10.0, idx)))
            idx += 1
    assert notices == []
    # Single 1600ms spike (~6 spreads, below >8 single-point threshold; median of last 5 stays ~1010)
    notices.extend(eng.step(_num_obs(_t(5, 0), 1600.0, idx)))
    assert notices == []


def test_persistent_shift_emits_alerted_then_adapted_then_quiet() -> None:
    eng = NoticingEngine(detector_mode="shift")
    idx = 0
    for day in range(1, 5):
        for h in range(0, 24, 2):
            eng.step(_num_obs(_t(day, h), 3000.0, idx))
            idx += 1

    emitted = []
    # Shift to 9500ms for 30 hours (every hour)
    for h in range(30):
        t = _t(5, 0) + timedelta(hours=h)
        emitted.extend(eng.step(_num_obs(t, 9500.0, idx)))
        idx += 1

    kinds = [n.kind for n in emitted]
    assert kinds.count("shift_up") == 1
    assert kinds.count("adapted") == 1
    assert kinds.index("shift_up") < kinds.index("adapted")


def test_cleared_shift_and_cooldown_block_immediate_realert() -> None:
    eng = NoticingEngine(detector_mode="shift")
    idx = 0
    for day in range(1, 5):
        for h in range(0, 24, 2):
            eng.step(_num_obs(_t(day, h), 3000.0, idx))
            idx += 1

    emitted = []
    # Brief shift (6 obs over 60 min) -> ALERTED
    for m in range(6):
        emitted.extend(eng.step(_num_obs(_t(5, 0, m * 10), 9500.0, idx)))
        idx += 1
    assert [n.kind for n in emitted] == ["shift_up"]

    # Return to normal across 8 hourly steps -> cleared once after 6 consecutive clean windows
    cleared = []
    for h in range(1, 10):
        cleared.extend(eng.step(_num_obs(_t(5, h), 3000.0, idx)))
        idx += 1
    assert [n.kind for n in cleared] == ["cleared"]

    # Immediately spike again within 12h cooldown -> blocked
    re_alert = []
    for m in range(6):
        re_alert.extend(eng.step(_num_obs(_t(5, 11, m * 5), 9500.0, idx)))
        idx += 1
    assert re_alert == []


def test_novel_fires_once_and_repeat_fires_at_3_5_10() -> None:
    eng = NoticingEngine()
    emitted = []
    for i in range(12):
        obs = Observation(
            subject="llm/chat/extract/gpt_4o/openai/run=live",
            signal="error_code",
            kind=ValueKind.CATEGORY,
            value="rate_limit_error",
            at=_t(5, i),
            namespace="_deployment",
            evidence_ref=("llm_usage_events", f"c{i}"),
        )
        emitted.extend(eng.step(obs))

    novels = [n for n in emitted if n.kind == "novel"]
    repeats = [n for n in emitted if n.kind == "repeat"]
    assert len(novels) == 1
    assert [n.observed["threshold"] for n in repeats] == [3, 5, 10]


def test_repeat_ignores_nominal_metadata_signals() -> None:
    eng = NoticingEngine()
    emitted = []
    for i in range(12):
        emitted.extend(
            eng.step(
                Observation(
                    subject="llm/chat/extract/gpt_4o/openai/run=live",
                    signal="service_tier",
                    kind=ValueKind.CATEGORY,
                    value="default",
                    at=_t(5, i),
                    namespace="_deployment",
                    evidence_ref=("llm_usage_events", f"tier{i}"),
                )
            )
        )
    assert [n.kind for n in emitted] == ["novel"]


def test_idle_gap_does_not_trigger_premature_adapted() -> None:
    eng = NoticingEngine(detector_mode="shift")
    idx = 0
    for day in range(1, 5):
        for h in range(0, 24, 2):
            eng.step(_num_obs(_t(day, h), 1000.0, idx))
            idx += 1

    # 15-day idle gap, then 6 slow observations within 10 minutes
    emitted = []
    gap_start = _t(20, 12, 0)
    for m in range(6):
        emitted.extend(eng.step(_num_obs(gap_start + timedelta(minutes=m * 2), 9000.0, idx)))
        idx += 1

    kinds = [n.kind for n in emitted]
    assert kinds == ["shift_up"]
    assert emitted[0].onset_at >= gap_start


def test_rate_detector_catches_failure_spike() -> None:
    eng = NoticingEngine()
    idx = 0
    for day in range(1, 4):
        for h in range(0, 24, 2):
            eng.step(
                Observation(
                    subject="test/menhir/test_noticing_domain",
                    signal="outcome",
                    kind=ValueKind.OUTCOME,
                    value=Outcome.OK,
                    at=_t(day, h),
                    namespace="_deployment",
                    evidence_ref=("test_runs", f"ok{idx}"),
                )
            )
            idx += 1

    emitted = []
    for m in range(5):
        emitted.extend(
            eng.step(
                Observation(
                    subject="test/menhir/test_noticing_domain",
                    signal="outcome",
                    kind=ValueKind.OUTCOME,
                    value=Outcome.FAIL,
                    at=_t(4, 0, m * 5),
                    namespace="_deployment",
                    evidence_ref=("test_runs", f"fail{m}"),
                )
            )
        )
    assert any(n.kind == "rate_up" and n.detector == "rate" for n in emitted)


def test_stopped_fires_when_deployment_active_and_not_overnight() -> None:
    eng = NoticingEngine()
    # 80 active hours where tool/a runs 3x/hour and tool/b runs 1x/hour
    base = _t(1, 0)
    for h in range(80):
        ts = base + timedelta(hours=h)
        for m in (5, 25, 45):
            eng.step(
                Observation(
                    subject="tool/recall_memories",
                    signal="calls",
                    kind=ValueKind.OCCURRENCE,
                    value=None,
                    at=ts + timedelta(minutes=m),
                    namespace="default",
                    evidence_ref=("mcp_events", f"a{h}_{m}"),
                )
            )
        eng.step(
            Observation(
                subject="tool/add_memory",
                signal="calls",
                kind=ValueKind.OCCURRENCE,
                value=None,
                at=ts + timedelta(minutes=10),
                namespace="default",
                evidence_ref=("mcp_events", f"b{h}"),
            )
        )

    # Overnight quiet gap (12 hours with zero traffic anywhere) -> finish() must NOT fire stopped
    quiet_end = base + timedelta(hours=92)
    assert eng.finish(quiet_end) == []

    # Now deployment is active (tool/b runs for 4 consecutive hours), while tool/a is silent
    stopped_notices = []
    for h in range(93, 98):
        ts = base + timedelta(hours=h)
        stopped_notices.extend(
            eng.step(
                Observation(
                    subject="tool/add_memory",
                    signal="calls",
                    kind=ValueKind.OCCURRENCE,
                    value=None,
                    at=ts + timedelta(minutes=10),
                    namespace="default",
                    evidence_ref=("mcp_events", f"b_post_{h}"),
                )
            )
        )
    assert any(n.kind == "stopped" and n.subject == "tool/recall_memories" for n in stopped_notices)
    stopped_notice = next(n for n in stopped_notices if n.kind == "stopped")
    assert stopped_notice.evidence, "stopped notice must cite activity rows establishing the window"


def test_returning_call_does_not_trigger_own_stopped_alert() -> None:
    eng = NoticingEngine()
    base = _t(1, 0)
    for h in range(80):
        ts = base + timedelta(hours=h)
        for m in (5, 25, 45):
            eng.step(
                Observation(
                    subject="tool/recall_memories",
                    signal="calls",
                    kind=ValueKind.OCCURRENCE,
                    value=None,
                    at=ts + timedelta(minutes=m),
                    namespace="default",
                    evidence_ref=("mcp_events", f"a{h}_{m}"),
                )
            )
        eng.step(
            Observation(
                subject="tool/add_memory",
                signal="calls",
                kind=ValueKind.OCCURRENCE,
                value=None,
                at=ts + timedelta(minutes=10),
                namespace="default",
                evidence_ref=("mcp_events", f"b{h}"),
            )
        )

    # 2 hours of other-tool activity only
    for h in (80, 81):
        ts = base + timedelta(hours=h)
        emitted = eng.step(
            Observation(
                subject="tool/add_memory",
                signal="calls",
                kind=ValueKind.OCCURRENCE,
                value=None,
                at=ts + timedelta(minutes=10),
                namespace="default",
                evidence_ref=("mcp_events", f"b{h}"),
            )
        )
        assert not any(n.kind == "stopped" for n in emitted)

    # Hour 82: primary tool returns as the FIRST row of the hour -> must NOT emit stopped
    returning = eng.step(
        Observation(
            subject="tool/recall_memories",
            signal="calls",
            kind=ValueKind.OCCURRENCE,
            value=None,
            at=base + timedelta(hours=82, minutes=1),
            namespace="default",
            evidence_ref=("mcp_events", "a82_return"),
        )
    )
    assert not any(n.kind == "stopped" for n in returning)


def test_cleared_notice_carries_recovery_evidence() -> None:
    eng = NoticingEngine(detector_mode="shift")
    idx = 0
    for day in range(1, 5):
        for h in range(0, 24, 2):
            eng.step(_num_obs(_t(day, h), 3000.0, idx))
            idx += 1

    for m in range(6):
        eng.step(_num_obs(_t(5, 0, m * 10), 9500.0, idx))
        idx += 1

    cleared = []
    for h in range(1, 10):
        cleared.extend(eng.step(_num_obs(_t(5, h), 3000.0, idx)))
        idx += 1
    assert len(cleared) == 1 and cleared[0].kind == "cleared"
    assert cleared[0].evidence, "cleared notice must carry recovery evidence refs"


def test_restart_marker_only_annotates_menhir_domain() -> None:
    restart_at = _t(5, 10, 0)
    eng = NoticingEngine(restart_markers=[restart_at])

    local_notices = eng.step(
        Observation(
            subject="tool/query_structure",
            signal="error_kind",
            kind=ValueKind.CATEGORY,
            value="timeout",
            at=_t(5, 10, 20),
            namespace="default",
            evidence_ref=("mcp_events", "m1"),
        )
    )
    ci_notices = eng.step(
        Observation(
            subject="ci/archolith_menhir/tests/offline_tests",
            signal="conclusion",
            kind=ValueKind.CATEGORY,
            value="failure",
            at=_t(5, 10, 25),
            namespace="_deployment",
            evidence_ref=("ci_runs", "1:2"),
        )
    )
    assert len(local_notices) == 1 and local_notices[0].after_event is not None
    assert len(ci_notices) == 1 and ci_notices[0].after_event is None
