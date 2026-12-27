"""The unguarded Falkor turn-evidence purge holds exactly its own namespace key.

``purge_namespace_falkor`` takes ``repo.fence_locks.hold([namespace_key])`` when no attempt is
passed. Handing ``hold`` the bare string made it iterate the characters, so a purge of
``team-a`` locked ``-``, ``a``, ``e``, ``m`` and ``t`` and left the namespace itself open to
concurrent writes. These tests drive the real ``NamespaceFenceLocks`` through a minimal fake
repository and prove, from inside the purge body, that the namespace key is held and that a
different namespace is not.
"""

from __future__ import annotations

from time import monotonic
from typing import Any

import pytest

from menhir.infrastructure.falkor import NamespaceFenceLocks
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_purge import (
    purge_namespace_falkor,
)

pytestmark = pytest.mark.unit

NS = "team-a"
OTHER_NS = "team-b"
#: long enough that a free lock is always acquired, short enough to keep the test quick
DEADLINE_S = 0.2


class _PurgeStore:
    """A fake Falkor repository: a real ``NamespaceFenceLocks`` plus canned purge answers.

    ``execute`` answers the purge's reads with empty rows (so the body walks its whole statement
    list and returns 0) and calls ``on_execute`` once, from inside the hold, so a test can probe
    the locks while the purge body is running.
    """

    cypher_engine = "falkor"

    def __init__(self, on_execute: Any = None) -> None:
        self.fence_locks = NamespaceFenceLocks()
        self.statements: list[str] = []
        self._on_execute = on_execute
        self._probed = False

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.statements.append(query)
        if not self._probed and self._on_execute is not None:
            self._probed = True
            self._on_execute(self.fence_locks)
        if "RETURN f.generation AS generation" in query:
            return [{"generation": 1}]
        return []


def _hold_times_out(locks: NamespaceFenceLocks, key: str) -> bool:
    """True when ``key`` cannot be taken before a short deadline expires."""
    try:
        with locks.hold([key], deadline=monotonic() + DEADLINE_S):
            return False
    except TimeoutError:
        return True


def test_unguarded_purge_holds_exactly_its_namespace_key() -> None:
    observed: dict[str, bool] = {}

    def probe(locks: NamespaceFenceLocks) -> None:
        observed["same_namespace_blocked"] = _hold_times_out(locks, NS)
        observed["other_namespace_free"] = not _hold_times_out(locks, OTHER_NS)

    store = _PurgeStore(on_execute=probe)
    assert purge_namespace_falkor(store, NS) == 0
    assert observed == {"same_namespace_blocked": True, "other_namespace_free": True}
    # the hold is released once the purge returns
    with store.fence_locks.hold([NS], deadline=monotonic() + DEADLINE_S):
        pass


def test_unguarded_purge_does_not_lock_the_namespace_characters() -> None:
    """The old bug locked one key per character of the namespace, not the namespace itself."""
    observed: dict[str, bool] = {}

    def probe(locks: NamespaceFenceLocks) -> None:
        observed["char_blocked"] = _hold_times_out(locks, "m")

    store = _PurgeStore(on_execute=probe)
    assert purge_namespace_falkor(store, NS) == 0
    assert observed == {"char_blocked": False}
