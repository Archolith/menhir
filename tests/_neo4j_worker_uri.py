"""Pick the Neo4j URI for one pytest-xdist worker (one Neo4j per worker)."""
from __future__ import annotations

import re
from collections.abc import Mapping, MutableMapping
from typing import Any

URIS_ENV = "MENHIR_TEST_NEO4J_URIS"
URI_ENV = "MENHIR_TEST_NEO4J_URI"
WORKER_ENV = "PYTEST_XDIST_WORKER"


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


def apply_worker_uri(env: MutableMapping[str, str]) -> str | None:
    """Set ``MENHIR_TEST_NEO4J_URI`` in ``env`` from ``MENHIR_TEST_NEO4J_URIS``; no-op when unset."""
    chosen = select_worker_uri(env.get(URIS_ENV), env.get(WORKER_ENV))
    if chosen is not None:
        env[URI_ENV] = chosen
    return chosen


def forbid_worker_replacement(option: Any, env: Mapping[str, str]) -> None:
    """Stop xdist from replacing a crashed worker while each worker has its own database.

    The replacement gets the next number (gw3 of three), which wraps round to a database a live
    worker is using, and the two wipe each other. An explicit --max-worker-restart still wins.
    """
    if select_worker_uri(env.get(URIS_ENV), None) and getattr(option, "maxworkerrestart", "") is None:
        option.maxworkerrestart = "0"
