"""Pick the Neo4j URI for one pytest-xdist worker (one Neo4j per worker)."""
from __future__ import annotations

import re
from collections.abc import MutableMapping
from typing import Any

import pytest

URIS_ENV = "MENHIR_TEST_NEO4J_URIS"
URI_ENV = "MENHIR_TEST_NEO4J_URI"
WORKER_ENV = "PYTEST_XDIST_WORKER"
SLOT_KEY = "menhir_neo4j_slot"


def select_worker_uri(uris: str | None, worker: str | None) -> str | None:
    """Return the comma-separated entry for ``worker`` ("gw2" -> index 2, modulo the list).

    No worker (controller or serial run) uses index 0. An unset, empty or all-blank list returns None.
    """
    entries = [part.strip() for part in (uris or "").split(",") if part.strip()]
    if not entries:
        return None
    digits = re.search(r"\d+", worker or "")
    index = int(digits.group()) if digits else 0
    return entries[index % len(entries)]


def apply_worker_uri(env: MutableMapping[str, str], slot: int | None = None) -> str | None:
    """Set ``MENHIR_TEST_NEO4J_URI`` in ``env`` from ``MENHIR_TEST_NEO4J_URIS``; no-op when unset.

    ``slot`` is the entry :class:`WorkerDatabases` gave this worker; without one its number decides.
    """
    worker = env.get(WORKER_ENV) if slot is None else str(slot)
    chosen = select_worker_uri(env.get(URIS_ENV), worker)
    if chosen is not None:
        env[URI_ENV] = chosen
    return chosen


class WorkerDatabases:
    """Controller plugin: a replacement for a crashed worker takes over the dead one's database.

    xdist gives the replacement the next number (gw3 of three). Picking by number would wrap round
    to a database a live worker is using, and the two would wipe each other.
    """

    def __init__(self) -> None:
        self._slots: dict[str, int] = {}

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node: Any) -> None:
        slot = 0
        while slot in self._slots.values():
            slot += 1
        self._slots[node.gateway.id] = node.workerinput[SLOT_KEY] = slot

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any) -> None:
        # Runs before xdist starts the replacement.
        self._slots.pop(node.gateway.id, None)


def configure_worker_database(config: pytest.Config, env: MutableMapping[str, str]) -> None:
    """Give this process its database, and in the controller hand databases out to workers."""
    workerinput = getattr(config, "workerinput", None)
    if workerinput is None:
        config.pluginmanager.register(WorkerDatabases())
    apply_worker_uri(env, (workerinput or {}).get(SLOT_KEY))
