"""Live checks that FalkorLiteRepository.close actually stops the embedded redis-server.

redislite shuts its server down only when the client counts at most one connection, so extra
clients (the thread pool, the Graphiti async driver) keep the server alive after close and the
file lock is released while the process still runs. Each test makes such connections, records
the server pid, closes the store, and waits for that pid to disappear; the reopened store must
still read the node back, which proves the save survived the shutdown.
"""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository

pytestmark = pytest.mark.online

_DATABASE = "menhir_test"
_NODE = "CREATE (:CloseProbe {name: 'kept'})"
_COUNT = "MATCH (n:CloseProbe) RETURN count(n) AS c"

#: Seconds to wait for the embedded server process to exit.
_EXIT_WAIT_S = 10.0

#: Threads that hold their own connection to the server before close.
_THREADS = 6

#: Queries each thread sends.
_QUERIES_PER_THREAD = 3


def _count_nodes(repo: FalkorLiteRepository) -> int:
    rows = repo.execute(_COUNT)
    return int(rows[0]["c"])


def _run_several_queries(repo: FalkorLiteRepository) -> int:
    total = 0
    for _ in range(_QUERIES_PER_THREAD):
        total += _count_nodes(repo)
    return total


def _use_from_several_threads(repo: FalkorLiteRepository) -> None:
    with ThreadPoolExecutor(max_workers=_THREADS) as pool:
        assert list(pool.map(_run_several_queries, [repo] * _THREADS)) == [_QUERIES_PER_THREAD] * _THREADS


def _server_pid(repo: FalkorLiteRepository) -> int:
    return int(repo._get_db().client.pid)


def _process_is_gone(psutil: Any, pid: int, *, timeout_s: float = _EXIT_WAIT_S) -> bool:
    """Wait for *pid* to vanish; a zombie no longer holds the socket or the data file."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _assert_reopens_with_the_node(path: Path) -> None:
    reopened = FalkorLiteRepository(path, database=_DATABASE)
    try:
        assert _count_nodes(reopened) == 1
    finally:
        reopened.close(force=True)


def test_close_stops_the_embedded_server_after_a_threaded_use(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    psutil = pytest.importorskip("psutil")
    path = tmp_path / "threads.rdb"
    repo = FalkorLiteRepository(path, database=_DATABASE)
    try:
        repo.execute(_NODE)
        _use_from_several_threads(repo)
        pid = _server_pid(repo)

        repo.close(force=True)

        assert _process_is_gone(psutil, pid), f"the embedded server {pid} survived close"
    finally:
        repo.close(force=True)
    _assert_reopens_with_the_node(path)


def test_close_stops_the_embedded_server_after_a_graphiti_driver_query(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    psutil = pytest.importorskip("psutil")
    path = tmp_path / "driver.rdb"
    repo = FalkorLiteRepository(path, database=_DATABASE)
    try:
        repo.execute(_NODE)
        pid = _server_pid(repo)

        async def query_through_driver() -> None:
            driver = repo.graphiti_driver()
            task = getattr(driver, "_init_task", None)
            if task is not None:
                await task
            # The driver is deliberately left open: close must drop its connection itself.
            await driver.execute_query(_COUNT)

        asyncio.run(query_through_driver())
        repo.close(force=True)

        assert _process_is_gone(psutil, pid), f"the embedded server {pid} survived close"
    finally:
        repo.close(force=True)
    _assert_reopens_with_the_node(path)
