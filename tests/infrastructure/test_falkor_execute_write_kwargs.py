"""What Graphiti 1.0.1's ``driver.execute_write`` hands to Menhir's Falkor session.

1.0.1 calls ``driver.execute_write(func, *args, timeout=..., driver=..., publish_fence=...,
fence_episode_uuid=..., previous_episode_uuids=...)``. The driver takes ``timeout`` itself, so it
must not reach ``func``, and the session must still find the fence in the keywords.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip('falkordb', reason='FalkorDB runs in WSL, not on Windows')

from graphiti_core.driver.falkordb_driver import FalkorDriver, FalkorDriverSession  # noqa: E402
from graphiti_core.publish_fence import publish_fence_kwargs  # noqa: E402

from menhir.infrastructure.falkor import (  # noqa: E402
    _build_shared_falkor_session_class,
    _extract_publish_fence,
)


class _Fence:
    claim = SimpleNamespace(namespace_key="ns", q_uuid="q-1", reserved_twin_uuid="twin-1")


class _Graph:
    async def close(self) -> None:  # the session close of the base class may look for it
        return None


def _driver(session: Any) -> FalkorDriver:
    class _Driver(FalkorDriver):
        def __init__(self) -> None:  # no server: only execute_write is under test
            pass

        def session(self, database: str | None = None) -> Any:
            return session

    return _Driver()


def _session() -> Any:
    session_cls = _build_shared_falkor_session_class(FalkorDriverSession, SimpleNamespace())
    return session_cls(_Graph())


async def test_timeout_stops_at_the_driver_and_the_other_keywords_reach_the_function() -> None:
    seen: dict[str, Any] = {}

    async def func(tx: Any, *args: Any, **kwargs: Any) -> str:
        seen["args"], seen["kwargs"] = args, kwargs
        return "done"

    driver_marker = object()
    result = await _driver(_session()).execute_write(
        func, "episode-list", timeout=30.0, driver=driver_marker
    )

    assert result == "done"
    assert seen["args"] == ("episode-list",)
    assert "timeout" not in seen["kwargs"]
    assert seen["kwargs"] == {"driver": driver_marker}


def test_the_fence_is_found_in_the_keywords_1_0_1_threads_through() -> None:
    fence = _Fence()
    kwargs = {"driver": object(), **publish_fence_kwargs(fence, "twin-1", ["prev"])}  # type: ignore[arg-type]
    assert "timeout" not in kwargs
    assert _extract_publish_fence((), kwargs) is fence


def test_no_fence_means_no_composed_publish() -> None:
    assert _extract_publish_fence((), {"driver": object()}) is None


@pytest.mark.parametrize("name", ["provider"])
def test_the_session_has_no_attribute_menhir_reads_from_the_driver(name: str) -> None:
    """1.0.1's session has no ``provider``; Menhir reads it from the driver only."""
    assert not hasattr(_session(), name)
