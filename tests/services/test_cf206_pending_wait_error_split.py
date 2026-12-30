"""CF-206: the pending-memory count handler must re-raise programming errors.

The degradation is deliberate: a slow or unavailable graph must not fail recall. But a
`TypeError`/`AttributeError`/`NameError`/`KeyError` from a call whose signature we control is a
bug, not an outage -- a stale `StubMemoryGraphAdapter` signature once got swallowed into
`assert 0 == 1` instead of surfacing the real cause. These pin the split: programming errors
propagate, everything else still degrades to no note.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from menhir.services.recall_support_pending import pending_memories_note

pytestmark = pytest.mark.unit


def _adapter(raises: Exception | None = None, count: int = 0) -> SimpleNamespace:
    def count_waiting_episodes(**_kwargs: object) -> int:
        if raises is not None:
            raise raises
        return count

    return SimpleNamespace(count_waiting_episodes=count_waiting_episodes)


@pytest.mark.asyncio
async def test_programming_error_propagates() -> None:
    """A TypeError from the count seam is a bug, not an outage, so it must NOT be swallowed."""
    with pytest.raises(TypeError, match="stale stub signature"):
        await pending_memories_note(
            _adapter(TypeError("stale stub signature")),
            namespace=None, include_session=True, session_id=None)


@pytest.mark.asyncio
async def test_infrastructure_failure_still_degrades(caplog) -> None:
    """POSITIVE CONTROL: a non-programming failure keeps the degradation -- no note, error logged."""
    with caplog.at_level(logging.ERROR, logger="menhir.services.recall_support_pending"):
        note = await pending_memories_note(
            _adapter(RuntimeError("graph timeout")),
            namespace=None, include_session=True, session_id=None)
    assert note is None
    assert "continuing without a note" in caplog.text
    assert "graph timeout" not in caplog.text
