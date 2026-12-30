"""S1.2.1 P2: the per-session LLM window ledger must not grow with the number of sessions.

`IngestService._session_llm_call_times` is keyed by session, and the session key comes from the
caller, so every unique session id used to leave a permanent entry in the dict. A window only
lasts `llm_session_window_seconds`, but the ledger entry outlived it forever: distinct keys
growing without bound is a slow memory leak reachable by anyone who can name sessions.

The fix reclaims expired windows on later traffic across UNRELATED keys -- no background task, no
per-call full scan, and never dropping a debit that is still inside its window. These tests drive
the real `IngestService` against a fake monotonic clock so expiry is exact rather than timed.
"""

from __future__ import annotations

from collections import deque
from unittest.mock import MagicMock, patch

import pytest

from menhir.services import IngestService

pytestmark = [pytest.mark.unit]


class _Clock:
    """A monotonic clock under the test's control."""

    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _service(*, max_calls: int = 50, window_s: int = 60) -> IngestService:
    """A real IngestService with mock dependencies, configured for the window under test."""
    svc = IngestService(graphiti_client=MagicMock(), graph_adapter=MagicMock(), llm=MagicMock())
    svc.configure(max_llm_calls_per_session_window=max_calls, llm_session_window_seconds=window_s)
    return svc


def _ledger(svc: IngestService) -> dict[str, deque[float]]:
    return svc._session_llm_call_times


# ---------------------------------------------------------------------------
# The leak: dead sessions must not accumulate
# ---------------------------------------------------------------------------


def test_ledger_stays_bounded_across_many_expired_sessions() -> None:
    """The finding itself: many unique session keys, each long dead before the next arrives.

    Two thousand sessions a whole window apart would leave two thousand permanent entries under
    the old code. Reclamation is amortised, so the bound is a small multiple of the sweep period
    rather than one entry per session ever seen.
    """
    svc = _service(window_s=60)
    clock = _Clock(1000.0)
    sessions = 2000

    with patch("menhir.services.ingest_queue.monotonic", clock):
        for i in range(sessions):
            clock.now = 1000.0 + i * 120.0  # each session is dead before the next one appears
            assert svc.reserve_session_llm_call(f"session-{i}") is True

    assert len(_ledger(svc)) < 200, (
        f"{len(_ledger(svc))} ledger entries after {sessions} expired sessions -- "
        "the per-session ledger is growing with the number of sessions"
    )
    assert "session-0" not in _ledger(svc), "a session dead for 2000 windows is still tracked"
    assert f"session-{sessions - 1}" in _ledger(svc), "the newest session's live debit was dropped"


def test_expired_windows_are_reclaimed_by_traffic_on_unrelated_keys() -> None:
    """Reclamation is driven by OTHER tenants' traffic -- no task, no timer, no caller opt-in."""
    svc = _service(window_s=60)
    clock = _Clock(1000.0)

    with patch("menhir.services.ingest_queue.monotonic", clock):
        for i in range(300):
            clock.now = 1000.0 + i * 0.01
            assert svc.reserve_session_llm_call(f"old-session-{i}") is True
        assert len(_ledger(svc)) == 300, "all 300 windows are live at this instant"

        # Every old window ages out; now an unrelated key makes a single call.
        clock.now = 1000.0 + 60.0 + 300 * 0.01
        for i in range(400):
            assert svc.reserve_session_llm_call(f"new-session-{i}") is True

    assert not [k for k in _ledger(svc) if k.startswith("old-session-")], (
        "expired windows survived traffic on unrelated keys"
    )
    assert len([k for k in _ledger(svc) if k.startswith("new-session-")]) > 0


# ---------------------------------------------------------------------------
# The invariant reclamation must not break: live debits stay enforced
# ---------------------------------------------------------------------------


def test_a_still_active_session_keeps_its_debits_through_many_sweeps() -> None:
    """A live window is untouched by sweeps that reclaim other sessions, and still refuses."""
    svc = _service(max_calls=2, window_s=60)
    clock = _Clock(1000.0)

    with patch("menhir.services.ingest_queue.monotonic", clock):
        # 200 sessions that will be expired by the time the sweeps run.
        for i in range(200):
            clock.now = 1000.0 + i * 0.01
            assert svc.reserve_session_llm_call(f"dead-{i}") is True

        # The session we care about spends its whole budget and stays inside its window.
        clock.now = 1050.0
        assert svc.reserve_session_llm_call("session-live") is True
        assert svc.reserve_session_llm_call("session-live") is True
        assert svc.reserve_session_llm_call("session-live") is False

        # 500 unrelated sessions drive plenty of sweeps, all while session-live is live.
        clock.now = 1070.0
        for i in range(500):
            assert svc.reserve_session_llm_call(f"churn-{i}") is True

        assert "dead-0" not in _ledger(svc), "expired windows were not reclaimed"
        assert "session-live" in _ledger(svc), "a live session's ledger was reclaimed"
        assert len(_ledger(svc)["session-live"]) == 2, (
            "a live debit was discarded by reclamation"
        )
        # Enforcement is unchanged: the window is still spent, 40s of it left.
        assert svc.reserve_session_llm_call("session-live") is False
        assert svc._session_window_retry_after("session-live") == pytest.approx(40.0)


def test_a_sweep_never_discards_a_live_debit_from_a_partly_expired_window() -> None:
    """Only windows that are ENTIRELY expired are reclaimed.

    A key holding one expired call and one live call must keep the live one -- that debit is what
    the cap counts -- while the expired call stops counting.
    """
    svc = _service(max_calls=2, window_s=60)
    clock = _Clock(1000.0)

    with patch("menhir.services.ingest_queue.monotonic", clock):
        assert svc.reserve_session_llm_call("session-mixed") is True
        clock.now = 1055.0
        assert svc.reserve_session_llm_call("session-mixed") is True

        # The 1000.0 debit has aged out; the 1055.0 one has 54s left.
        clock.now = 1061.0
        for i in range(200):
            assert svc.reserve_session_llm_call(f"other-{i}") is True

        assert list(_ledger(svc)["session-mixed"]) == [1000.0, 1055.0], (
            "reclamation touched a window that still holds a live debit"
        )
        # One slot is free (the expired call), the live one still occupies the other.
        assert svc.reserve_session_llm_call("session-mixed") is True
        assert svc.reserve_session_llm_call("session-mixed") is False


# ---------------------------------------------------------------------------
# Expiry is exact, and a read never leaves state behind
# ---------------------------------------------------------------------------


def test_a_window_expires_exactly_at_the_window_length() -> None:
    """Expiry is `age >= window_s`: one tick short still refuses, the window itself releases."""
    svc = _service(max_calls=1, window_s=60)
    clock = _Clock(1000.0)

    with patch("menhir.services.ingest_queue.monotonic", clock):
        assert svc.reserve_session_llm_call("session-a") is True

        clock.now = 1059.999
        assert svc.reserve_session_llm_call("session-a") is False
        assert svc._session_window_retry_after("session-a") == pytest.approx(1.0)

        clock.now = 1060.0
        assert svc._session_window_retry_after("session-a") is None
        assert "session-a" not in _ledger(svc), "a fully expired window left residue behind"
        assert svc.reserve_session_llm_call("session-a") is True
        assert len(_ledger(svc)["session-a"]) == 1


def test_expiry_holds_for_keys_never_swept() -> None:
    """A window expires on its own schedule, whether or not a sweep has run since."""
    svc = _service(max_calls=2, window_s=30)
    clock = _Clock(500.0)

    with patch("menhir.services.ingest_queue.monotonic", clock):
        assert svc.reserve_session_llm_call("session-b") is True
        assert svc.reserve_session_llm_call("session-b") is True

        clock.now = 530.0  # exactly one window later, no other traffic in between
        assert svc._session_window_retry_after("session-b") is None
        assert svc.reserve_session_llm_call("session-b") is True
        assert list(_ledger(svc)["session-b"]) == [530.0]


@pytest.mark.asyncio
async def test_the_pre_attempt_gate_does_not_allocate_an_empty_window() -> None:
    """The other half of the leak: reading must not create the entry it is about to read.

    The gate used to `setdefault(budget_key, deque())`, so merely asking about a session left a
    permanent empty entry for it. A read of an unknown key leaves the ledger exactly as it was.
    """
    svc = _service()
    clock = _Clock(1000.0)

    with patch("menhir.services.ingest_queue.monotonic", clock):
        for i in range(500):
            assert await svc._check_session_budget(f"ep-{i}", f"never-used-{i}") is None

    assert _ledger(svc) == {}, "a read-path budget check allocated ledger entries"


@pytest.mark.asyncio
async def test_budget_diagnostics_keep_session_private_and_retryable(caplog) -> None:
    from menhir.infrastructure.observability import LLMUsageEvent
    from menhir.services.enrichment_failures import is_session_window_refusal
    from menhir.services.ingest_worker import LlmBudgetExceeded

    svc = _service(max_calls=1)
    key = "PRIVATE_SESSION_MARKER"
    assert svc.reserve_session_llm_call(key)
    assert await svc._check_session_budget("episode-a", key) is not None
    with pytest.raises(LlmBudgetExceeded) as failure:
        svc._record_episode_llm_usage(
            "episode-a", LLMUsageEvent(kind="chat", phase="started"), budget_key=key,
        )
    assert is_session_window_refusal(failure.value, error_type="LlmBudgetExceeded")
    assert key not in caplog.text
    assert key not in str(failure.value)
