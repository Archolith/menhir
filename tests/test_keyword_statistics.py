"""Whole-database keyword statistics: paging, staleness, single flight, failure and loops.

A scripted driver answers the count and the keyset pages, so no database is needed.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from typing import Any

import pytest
from graphiti_core.driver.driver import GraphProvider

from menhir.domain.keyword_ranking import LaneStatistics
from menhir.infrastructure.graphiti_keyword_search import ENTITY_LANE, FACT_LANE
from menhir.infrastructure.keyword_statistics import (
    RETRY_AFTER_FAILURE_S,
    KeywordStatistics,
    count_query,
    page_query,
)

Row = tuple[str, str, str]


def _rows(count: int, *, text: str = "red apple") -> list[Row]:
    return [(f"u{index:04d}", f"name{index}", f"{text} pie") for index in range(count)]


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Driver:
    """Answers the count and the pages from ``rows``; records every statement."""

    provider = GraphProvider.NEO4J

    def __init__(self, rows: list[Row] | None = None) -> None:
        self.rows: dict[str, list[Row]] = {"entity": rows or [], "fact": rows or []}
        self.statements: list[str] = []
        self.afters: list[str] = []
        self.lanes: list[str] = []
        self.gate: asyncio.Event | None = None
        self.fail: Callable[[], BaseException] | None = None

    @staticmethod
    def _lane_of(query: str) -> str:
        return "fact" if "RELATES_TO" in query else "entity"

    @property
    def page_calls(self) -> int:
        return len(self.afters)

    async def execute_query(self, query: str, routing_: str = "w", **params: Any):
        self.statements.append(query)
        lane = self._lane_of(query)
        if "count(" in query:
            return [{"total": len(self.rows[lane])}], None, None
        self.afters.append(params["after"])
        self.lanes.append(lane)
        if self.gate is not None:
            await self.gate.wait()
        if self.fail is not None:
            raise self.fail()
        page = [row for row in sorted(self.rows[lane]) if row[0] > params["after"]]
        page = page[: params["page"]]
        return [{"uuid": u, "f1": a, "f2": b} for u, a, b in page], None, None


def _stats(clock: Callable[[], float] | None = None, **kwargs: Any) -> KeywordStatistics:
    return KeywordStatistics(clock=clock or _Clock(), **kwargs)


async def _until_changed(
    stats: KeywordStatistics, driver: _Driver, before: LaneStatistics, lane: Any = ENTITY_LANE
) -> LaneStatistics:
    """Poll until a background refresh has replaced ``before``."""
    for _ in range(200):
        current = await stats.get(driver, lane)  # type: ignore[arg-type]
        if current is not before:
            return current
        await asyncio.sleep(0.01)
    raise AssertionError("the refresh never finished")


@pytest.mark.unit
def test_statements_are_unscoped_and_read_only_the_lane() -> None:
    count = count_query(ENTITY_LANE)
    page = page_query(ENTITY_LANE, _dialect())
    assert count == "MATCH (n:Entity) RETURN count(n) AS total"
    assert "$tenant_namespaces" not in count + page
    assert "n.uuid > $after" in page and "ORDER BY uuid LIMIT $page" in page


def _dialect() -> Any:
    from menhir.infrastructure.cypher_dialect import NEO4J

    return NEO4J


@pytest.mark.unit
@pytest.mark.asyncio
async def test_build_pages_by_uuid_keyset_and_counts_every_row() -> None:
    driver = _Driver(_rows(5))
    stats = _stats(page_size=2)
    built = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    assert driver.afters == ["", "u0001", "u0003"]
    assert built.fields[0].documents == 5
    assert built.fields[1].documents == 5
    # "red", "apple" and "pie" are in every row; each name is in one row only and is dropped.
    assert built.frequency(1, "apple") == 5
    assert built.frequency(0, "name1") == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_full_last_page_is_followed_by_an_empty_one() -> None:
    driver = _Driver(_rows(4))
    await _stats(page_size=2).get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    assert driver.afters == ["", "u0001", "u0003"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_fresh_set_is_reused_without_another_page() -> None:
    driver = _Driver(_rows(200))
    stats = _stats()
    first = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    calls = driver.page_calls
    driver.rows["entity"] = _rows(201)  # 0.5 percent: not stale
    assert await stats.get(driver, ENTITY_LANE) is first  # type: ignore[arg-type]
    assert driver.page_calls == calls


@pytest.mark.unit
@pytest.mark.asyncio
async def test_row_count_change_over_one_percent_makes_a_small_lane_rebuild_and_wait() -> None:
    driver = _Driver(_rows(200))
    stats = _stats()
    first = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    driver.rows["entity"] = _rows(203)  # 1.5 percent
    second = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    assert second is not first
    assert second.fields[0].documents == 203


@pytest.mark.unit
@pytest.mark.asyncio
async def test_age_makes_a_set_stale_after_five_seconds_or_a_hundred_build_times() -> None:
    clock = _Clock()
    driver = _Driver(_rows(50))
    stats = _stats(clock)
    first = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    clock.now += 4.9
    assert await stats.get(driver, ENTITY_LANE) is first  # type: ignore[arg-type]
    clock.now += 0.2
    assert await stats.get(driver, ENTITY_LANE) is not first  # type: ignore[arg-type]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_slow_build_stretches_the_age_limit() -> None:
    clock = _Clock()

    class _SlowDriver(_Driver):
        async def execute_query(self, query: str, routing_: str = "w", **params: Any):
            if "count(" not in query:
                clock.now += 10.0  # the build takes 10 s: the limit becomes 1000 s
            return await super().execute_query(query, routing_, **params)

    driver = _SlowDriver(_rows(50))
    stats = _stats(clock)
    first = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    clock.now += 900.0
    assert await stats.get(driver, ENTITY_LANE) is first  # type: ignore[arg-type]
    clock.now += 200.0
    assert await stats.get(driver, ENTITY_LANE) is not first  # type: ignore[arg-type]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_large_stale_lane_serves_the_old_set_then_the_new_one() -> None:
    driver = _Driver(_rows(6))
    stats = _stats(small_lane_rows=5, page_size=100)
    first = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    driver.rows["entity"] = _rows(9)
    served = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    assert served is first  # answered at once with the old set
    refreshed = await _until_changed(stats, driver, first)
    assert refreshed.fields[0].documents == 9


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_large_stale_lane_answers_while_the_refresh_is_still_running() -> None:
    driver = _Driver(_rows(6))
    stats = _stats(small_lane_rows=5)
    first = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    driver.rows["entity"] = _rows(9)
    driver.gate = asyncio.Event()
    assert await asyncio.wait_for(stats.get(driver, ENTITY_LANE), 1.0) is first  # type: ignore[arg-type]
    assert await asyncio.wait_for(stats.get(driver, ENTITY_LANE), 1.0) is first  # type: ignore[arg-type]
    driver.gate.set()
    await _until_changed(stats, driver, first)
    await stats.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failed_first_build_raises_to_the_search_and_is_retried_next_time() -> None:
    driver = _Driver(_rows(5))
    driver.fail = lambda: RuntimeError("database down")
    stats = _stats()
    with pytest.raises(RuntimeError, match="database down"):
        await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    driver.fail = None
    built = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    assert built.fields[0].documents == 5


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failed_refresh_keeps_the_old_set_warns_and_waits_sixty_seconds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = _Clock()
    driver = _Driver(_rows(6))
    stats = _stats(clock, small_lane_rows=5)
    first = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    driver.rows["entity"] = _rows(9)
    driver.fail = lambda: RuntimeError("secret stored text")
    with caplog.at_level(logging.WARNING):
        assert await stats.get(driver, ENTITY_LANE) is first  # type: ignore[arg-type]
        for _ in range(100):
            if any("keyword statistics" in r.message for r in caplog.records):
                break
            await asyncio.sleep(0.01)
    assert any("keyword statistics" in r.message for r in caplog.records)
    assert "secret stored text" not in caplog.text
    calls = driver.page_calls
    clock.now += RETRY_AFTER_FAILURE_S - 1
    assert await stats.get(driver, ENTITY_LANE) is first  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    assert driver.page_calls == calls  # no second try inside the pause
    clock.now += 2
    driver.fail = None
    await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    refreshed = await _until_changed(stats, driver, first)
    assert refreshed.fields[0].documents == 9


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failed_small_lane_rebuild_uses_the_old_set(
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver = _Driver(_rows(50))
    stats = _stats()
    first = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    driver.rows["entity"] = _rows(80)
    driver.fail = lambda: RuntimeError("boom")
    with caplog.at_level(logging.WARNING):
        assert await stats.get(driver, ENTITY_LANE) is first  # type: ignore[arg-type]
    assert any("keyword statistics" in r.message for r in caplog.records)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_concurrent_searches_build_once() -> None:
    driver = _Driver(_rows(5))
    driver.gate = asyncio.Event()
    stats = _stats(page_size=100)
    tasks = [asyncio.create_task(stats.get(driver, ENTITY_LANE)) for _ in range(3)]  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    driver.gate.set()
    results = await asyncio.gather(*tasks)
    assert results[0] is results[1] is results[2]
    assert driver.page_calls == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancelling_one_waiter_leaves_the_other_with_its_result() -> None:
    driver = _Driver(_rows(5))
    driver.gate = asyncio.Event()
    stats = _stats(page_size=100)
    first = asyncio.create_task(stats.get(driver, ENTITY_LANE))  # type: ignore[arg-type]
    second = asyncio.create_task(stats.get(driver, ENTITY_LANE))  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    driver.gate.set()
    built = await asyncio.wait_for(second, 2.0)
    assert built.fields[0].documents == 5
    assert driver.page_calls == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_lanes_build_independently_and_warm_goes_one_after_another() -> None:
    driver = _Driver(_rows(3))
    stats = _stats(page_size=100)
    await stats.warm(driver, (ENTITY_LANE, FACT_LANE))  # type: ignore[arg-type]
    assert driver.lanes == ["entity", "fact"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_finished_older_build_never_replaces_a_newer_one() -> None:
    driver = _Driver(_rows(5))
    stats = _stats(page_size=100)
    await stats._build(driver, ENTITY_LANE, 5, 5)  # type: ignore[arg-type]
    newer = stats._current(ENTITY_LANE.name)
    driver.rows["entity"] = _rows(7)
    await stats._build(driver, ENTITY_LANE, 7, 3)  # type: ignore[arg-type]
    assert stats._current(ENTITY_LANE.name) is newer


@pytest.mark.unit
def test_two_event_loops_share_finished_sets_and_never_share_tasks() -> None:
    driver = _Driver(_rows(5))
    stats = _stats(page_size=100)
    first = asyncio.run(stats.get(driver, ENTITY_LANE))  # type: ignore[arg-type]
    calls = driver.page_calls
    second = asyncio.run(stats.get(_Driver(_rows(5)), ENTITY_LANE))  # type: ignore[arg-type]
    assert second is first  # the finished set crosses loops
    assert driver.page_calls == calls

    results: list[LaneStatistics] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)
    shared = _stats(page_size=100)

    def run() -> None:
        try:
            barrier.wait(timeout=5)
            results.append(asyncio.run(shared.get(_Driver(_rows(5)), ENTITY_LANE)))  # type: ignore[arg-type]
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors
    assert len(results) == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_close_cancels_an_unfinished_build_and_waits_for_it() -> None:
    driver = _Driver(_rows(5))
    driver.gate = asyncio.Event()
    stats = _stats()
    waiter = asyncio.create_task(stats.get(driver, ENTITY_LANE))  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    await stats.close()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not stats._flights.get(asyncio.get_running_loop())
    await stats.close()  # a second close does nothing


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hanging_first_build_times_out_removes_the_flight_and_retries() -> None:
    driver = _Driver(_rows(5))
    driver.gate = asyncio.Event()
    stats = _stats(page_timeout=0.05)
    waiters = [
        asyncio.create_task(stats.get(driver, ENTITY_LANE))  # type: ignore[arg-type]
        for _ in range(2)
    ]
    results = await asyncio.gather(*waiters, return_exceptions=True)
    assert all(isinstance(result, TimeoutError) for result in results)
    assert not stats._flights.get(asyncio.get_running_loop())
    driver.gate = None
    built = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    assert built.fields[0].documents == 5


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hanging_background_refresh_keeps_the_old_set_and_the_pause(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = _Clock()
    driver = _Driver(_rows(6))
    stats = _stats(clock, small_lane_rows=5, page_size=100, page_timeout=0.05)
    first = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    driver.rows["entity"] = _rows(9)
    driver.gate = asyncio.Event()
    with caplog.at_level(logging.WARNING):
        assert await stats.get(driver, ENTITY_LANE) is first  # type: ignore[arg-type]
        for _ in range(200):
            if any("keyword statistics" in r.message for r in caplog.records):
                break
            await asyncio.sleep(0.01)
    assert any("the older set stays in use" in r.message for r in caplog.records)
    calls = driver.page_calls
    clock.now += RETRY_AFTER_FAILURE_S - 1
    assert await stats.get(driver, ENTITY_LANE) is first  # type: ignore[arg-type]
    await asyncio.sleep(0.01)
    assert driver.page_calls == calls  # no new build inside the pause
    clock.now += 2
    driver.gate = None
    assert await stats.get(driver, ENTITY_LANE) is first  # type: ignore[arg-type]
    refreshed = await _until_changed(stats, driver, first)
    assert refreshed.fields[0].documents == 9


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hanging_small_lane_rebuild_returns_the_old_set() -> None:
    driver = _Driver(_rows(50))
    stats = _stats(page_timeout=0.05)
    first = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    driver.rows["entity"] = _rows(80)
    driver.gate = asyncio.Event()
    served = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    assert served is first
    assert served.fields[0].documents == 50


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_small_lane_stays_paused_after_a_failed_rebuild() -> None:
    clock = _Clock()
    driver = _Driver(_rows(50))
    stats = _stats(clock)
    first = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    driver.rows["entity"] = _rows(80)
    driver.fail = lambda: RuntimeError("boom")
    assert await stats.get(driver, ENTITY_LANE) is first  # type: ignore[arg-type]
    calls = driver.page_calls
    driver.fail = None
    clock.now += RETRY_AFTER_FAILURE_S - 1
    assert await stats.get(driver, ENTITY_LANE) is first  # type: ignore[arg-type]
    await asyncio.sleep(0.01)
    assert driver.page_calls == calls  # paused: no new build
    clock.now += 2
    second = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    assert second is not first
    assert second.fields[0].documents == 80


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_lane_with_no_set_retries_on_every_get_inside_the_pause() -> None:
    clock = _Clock()
    driver = _Driver(_rows(5))
    driver.fail = lambda: RuntimeError("boom")
    stats = _stats(clock)
    with pytest.raises(RuntimeError):
        await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    calls = driver.page_calls
    clock.now += 1.0  # still inside the 60 s pause
    with pytest.raises(RuntimeError):
        await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    assert driver.page_calls == calls + 1  # retried inside the pause
    driver.fail = None
    built = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    assert built.fields[0].documents == 5
    assert driver.page_calls == calls + 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failed_refresh_warning_says_the_older_set_stays_in_use(
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver = _Driver(_rows(50))
    stats = _stats()
    first = await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
    driver.rows["entity"] = _rows(80)
    driver.fail = lambda: RuntimeError("secret driver text")
    with caplog.at_level(logging.WARNING):
        assert await stats.get(driver, ENTITY_LANE) is first  # type: ignore[arg-type]
        for _ in range(100):
            if any("keyword statistics" in r.message for r in caplog.records):
                break
            await asyncio.sleep(0.01)
    warnings = [r.message for r in caplog.records if "keyword statistics" in r.message]
    assert any("the older set stays in use" in message for message in warnings)
    assert any("RuntimeError" in message for message in warnings)
    assert "secret driver text" not in caplog.text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failed_first_build_warning_says_no_set_exists_yet(
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver = _Driver(_rows(5))
    driver.fail = lambda: RuntimeError("secret driver text")
    stats = _stats()
    with caplog.at_level(logging.WARNING):
        with pytest.raises(RuntimeError):
            await stats.get(driver, ENTITY_LANE)  # type: ignore[arg-type]
        for _ in range(100):
            if any("keyword statistics" in r.message for r in caplog.records):
                break
            await asyncio.sleep(0.01)
    warnings = [r.message for r in caplog.records if "keyword statistics" in r.message]
    assert any("no set exists yet, searches fail" in message for message in warnings)
    assert any("RuntimeError" in message for message in warnings)
    assert "secret driver text" not in caplog.text
