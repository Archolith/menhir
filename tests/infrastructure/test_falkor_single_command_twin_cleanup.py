"""Offline contract of the twin-link cleanup as one composed Falkor command (no rollback)."""

from __future__ import annotations

import pytest

from menhir.infrastructure.falkor_atomic import FalkorCommandOutcomeUnknown
from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
    clear_uncompleted_twin_link_falkor,
)

pytestmark = pytest.mark.unit

_EPISODE = "episode-1"
_RESOLVED = "twin-1"
_REMOVED = (
    "n.resolved_episode_uuid",
    "n.resolved_extraction_outcome",
    "n.resolved_policy_empty_reason",
    "n.resolved_self_bound",
)


class _FakeExecutor:
    """Records every dispatch and answers the one composed command."""

    def __init__(
        self,
        rows: list[dict[str, object]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.rows = rows if rows is not None else [{"veto": None, "mx_s0": 1, "mx_s1": 0, "mx_ok": 1}]
        self.error = error
        self.calls: list[tuple[str, dict[str, object]]] = []

    def execute(self, query: str, params: dict[str, object] | None = None) -> list[dict[str, object]]:
        self.calls.append((query, dict(params or {})))
        if self.error is not None:
            raise self.error
        return [dict(row) for row in self.rows]


def _clear(executor: _FakeExecutor) -> bool:
    return clear_uncompleted_twin_link_falkor(executor, _EPISODE, _RESOLVED)


def test_the_unlink_and_the_twin_delete_are_one_command() -> None:
    executor = _FakeExecutor()

    assert _clear(executor) is True

    assert len(executor.calls) == 1
    query, params = executor.calls[0]
    assert "mx_seed" in query
    for prop in _REMOVED:
        assert prop in query
    assert "DELETE d" in query
    assert params["mx_g0"]["episode_uuid"] == _EPISODE
    assert params["mx_g0"]["resolved"] == _RESOLVED
    assert params["mx_g0"]["completion_outcomes"] == ["extracted", "empty", "policy_empty"]
    assert "empty_by_policy" not in query and "empty_by_llm" not in query


@pytest.mark.parametrize("veto", ["not_linked", "completed"])
def test_a_veto_reports_nothing_cleared(veto: str) -> None:
    executor = _FakeExecutor(rows=[{"veto": veto, "mx_s0": 0, "mx_s1": 0, "mx_ok": 1}])

    assert _clear(executor) is False
    assert len(executor.calls) == 1


def test_an_executor_error_propagates_as_the_same_object() -> None:
    error = RuntimeError("server rejected the command")
    executor = _FakeExecutor(error=error)

    with pytest.raises(RuntimeError) as raised:
        _clear(executor)

    assert raised.value is error
    assert len(executor.calls) == 1


def test_an_empty_reply_raises_instead_of_reporting_false() -> None:
    executor = _FakeExecutor(rows=[])

    with pytest.raises(FalkorCommandOutcomeUnknown):
        _clear(executor)

    assert len(executor.calls) == 1
