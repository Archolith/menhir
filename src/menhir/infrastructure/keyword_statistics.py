"""Whole-database word statistics for keyword ranking, kept in memory and refreshed on use.

Neo4j scores a row with counts over the whole database, so Menhir ranks with the same counts:
``KeywordStatistics`` reads every row of a lane (no tenant scope) in pages, tokenizes them and
keeps only counts (see ``menhir.domain.keyword_ranking``). Nothing is persisted, and no log line
or error carries a word, a count per word or stored text.

One search calls ``get``. It reads one cheap row count, then:

* nothing built yet: build and wait; a failure goes to the search;
* fresh: use the set;
* stale (the row count moved by more than 1% or the set is older than 100 times its own build
  time, 5 s at least): a lane of at most ``SMALL_LANE_ROWS`` rows rebuilds and waits, and keeps the
  old set if that fails; a larger lane starts a background refresh and answers with the old set.

A build is single flight per lane and event loop. Waiters hold a shield on the build task, so a
cancelled search never cancels the build others wait for. Finished sets are shared across loops;
a finished older build never replaces a newer one.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import weakref
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Protocol

from graphiti_core.driver.driver import GraphDriver, GraphProvider

from menhir.domain.keyword_ranking import LaneStatistics, StatisticsBuilder
from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J, CypherDialect

logger = logging.getLogger(__name__)

#: Rows read per statistics page.
PAGE_SIZE = 5000
#: A stale lane up to this size rebuilds before the search answers.
SMALL_LANE_ROWS = 5000
#: Row count change, as a share of the count at build, that makes a set stale.
STALE_CHANGE = 0.01
#: A set is stale when older than this many build times, and at least ``MIN_STALE_AGE_S``.
STALE_AGE_FACTOR = 100.0
MIN_STALE_AGE_S = 5.0
#: After a failed refresh the old set is served this long before another try.
RETRY_AFTER_FAILURE_S = 60.0
#: One page read that takes longer fails the build.
PAGE_TIMEOUT_S = 60.0


class StatisticsLane(Protocol):
    """What the statistics need to know of a keyword lane."""

    @property
    def name(self) -> str: ...

    @property
    def match(self) -> str: ...

    @property
    def variable(self) -> str: ...

    @property
    def fields(self) -> tuple[str, ...]: ...


def dialect_for_provider(provider: GraphProvider) -> CypherDialect:
    """The Cypher dialect of the provider that will run the query."""
    return FALKOR if provider == GraphProvider.FALKORDB else NEO4J


def text_field(expression: str, dialect: CypherDialect) -> str:
    """The field as text: a stored value that is not a string reads as an empty field."""
    return f"CASE WHEN {dialect.is_string_not_null(expression)} THEN {expression} ELSE '' END"


def count_query(lane: StatisticsLane) -> str:
    """The lane's rows over its bare match, with no scope."""
    return f"{lane.match} RETURN count({lane.variable}) AS total"


def page_query(lane: StatisticsLane, dialect: CypherDialect) -> str:
    """One page of rows by uuid keyset: the uuid and the lane's fields, never concatenated."""
    variable = lane.variable
    names = [f"f{position}" for position in range(1, len(lane.fields) + 1)]
    raws = ", ".join(
        f"{text_field(f'{variable}.{field}', dialect)} AS {name}"
        for field, name in zip(lane.fields, names)
    )
    return (
        f"{lane.match} WHERE {variable}.uuid > $after "
        f"WITH {variable}, {raws} "
        f"RETURN {variable}.uuid AS uuid, {', '.join(names)} "
        f"ORDER BY uuid LIMIT $page"
    )


@dataclass(frozen=True)
class _Built:
    """A finished set, the row count it was built at and when."""

    statistics: LaneStatistics
    count: int
    finished_at: float
    took: float
    sequence: int


class KeywordStatistics:
    """The whole-database statistics of each keyword lane, one set per operations instance."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        page_size: int = PAGE_SIZE,
        small_lane_rows: int = SMALL_LANE_ROWS,
        page_timeout: float = PAGE_TIMEOUT_S,
    ) -> None:
        self._page_timeout = page_timeout
        self._clock = clock
        self._page_size = page_size
        self._small_lane_rows = small_lane_rows
        self._lock = threading.Lock()
        self._built: dict[str, _Built] = {}
        self._retry_at: dict[str, float] = {}
        self._sequence = 0
        self._flights: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[str, asyncio.Task[None]]
        ] = weakref.WeakKeyDictionary()

    async def get(self, driver: GraphDriver, lane: StatisticsLane) -> LaneStatistics:
        """The lane's statistics, refreshed as the module docstring says."""
        count = await _row_count(driver, lane)
        current = self._current(lane.name)
        if current is None:
            return await self._build_and_wait(driver, lane, count)
        if not self._stale(current, count):
            return current.statistics
        with self._lock:
            paused = self._clock() < self._retry_at.get(lane.name, 0.0)
        if paused:
            return current.statistics
        if count <= self._small_lane_rows:
            try:
                return await self._build_and_wait(driver, lane, count)
            except asyncio.CancelledError:
                raise
            except Exception:
                # The flight's callback already logged the failure.
                return current.statistics
        self._flight(driver, lane, count)
        return current.statistics

    async def warm(self, driver: GraphDriver, lanes: Sequence[StatisticsLane]) -> None:
        """Build the lanes one after another."""
        for lane in lanes:
            await self.get(driver, lane)

    async def close(self) -> None:
        """Cancel this loop's unfinished builds and wait for them."""
        loop = asyncio.get_running_loop()
        with self._lock:
            flights = self._flights.pop(loop, {})
        tasks = [task for task in flights.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _current(self, name: str) -> _Built | None:
        with self._lock:
            return self._built.get(name)

    def _stale(self, built: _Built, count: int) -> bool:
        if abs(count - built.count) > STALE_CHANGE * built.count:
            return True
        age = self._clock() - built.finished_at
        return age > max(MIN_STALE_AGE_S, STALE_AGE_FACTOR * built.took)

    async def _build_and_wait(
        self, driver: GraphDriver, lane: StatisticsLane, count: int
    ) -> LaneStatistics:
        task = self._flight(driver, lane, count)
        # A cancelled search stops waiting; the build goes on for the others.
        await asyncio.shield(task)
        # The newest finished set, not necessarily the one this task built.
        current = self._current(lane.name)
        if current is None:  # pragma: no cover - a finished build always stores a set
            raise RuntimeError("keyword statistics build left no result")
        return current.statistics

    def _flight(self, driver: GraphDriver, lane: StatisticsLane, count: int) -> asyncio.Task[None]:
        """This loop's running build of the lane, started when there is none."""
        loop = asyncio.get_running_loop()
        with self._lock:
            flights = self._flights.setdefault(loop, {})
            task = flights.get(lane.name)
            if task is not None and not task.done():
                return task
            self._sequence += 1
            task = loop.create_task(self._build(driver, lane, count, self._sequence))
            flights[lane.name] = task
        task.add_done_callback(partial(self._finished, loop, lane.name))
        return task

    def _finished(
        self, loop: asyncio.AbstractEventLoop, name: str, task: asyncio.Task[None]
    ) -> None:
        """Forget the task, always retrieve its error and start the retry pause on failure."""
        with self._lock:
            flights = self._flights.get(loop)
            if flights is not None and flights.get(name) is task:
                del flights[name]
        if task.cancelled():
            return
        error = task.exception()
        if error is None:
            with self._lock:
                self._retry_at.pop(name, None)
            return
        with self._lock:
            self._retry_at[name] = self._clock() + RETRY_AFTER_FAILURE_S
            has_set = name in self._built
        # The error type only: a driver message may quote a statement.
        if has_set:
            logger.warning(
                "keyword statistics for lane %s failed (%s); the older set stays in use",
                name,
                type(error).__name__,
            )
        else:
            logger.warning(
                "keyword statistics for lane %s failed (%s); no set exists yet, searches fail",
                name,
                type(error).__name__,
            )

    async def _build(
        self, driver: GraphDriver, lane: StatisticsLane, count: int, sequence: int
    ) -> None:
        started = self._clock()
        query = page_query(lane, dialect_for_provider(driver.provider))
        builder = StatisticsBuilder(len(lane.fields))
        names = [f"f{position}" for position in range(1, len(lane.fields) + 1)]
        after = ""
        while True:
            # A reply that never comes ends the build, so the next search can start another.
            async with asyncio.timeout(self._page_timeout):
                records, _, _ = await driver.execute_query(
                    query, routing_="r", after=after, page=self._page_size
                )
            rows = [tuple([record["uuid"], *(record[name] for name in names)]) for record in records]
            if rows:
                await asyncio.to_thread(builder.add, rows)
                after = str(rows[-1][0])
            if len(rows) < self._page_size:
                break
        finished = self._clock()
        built = _Built(builder.build(), count, finished, finished - started, sequence)
        with self._lock:
            current = self._built.get(lane.name)
            # A build that started earlier never replaces one that started later.
            if current is None or current.sequence < sequence:
                self._built[lane.name] = built


async def _row_count(driver: GraphDriver, lane: StatisticsLane) -> int:
    records, _, _ = await driver.execute_query(count_query(lane), routing_="r")
    if not records:
        return 0
    return int(records[0]["total"] or 0)
