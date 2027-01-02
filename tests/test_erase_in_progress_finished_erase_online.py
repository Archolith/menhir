"""Online test: an erase that starts and finishes between a View's read and its recheck.

The erase blanks the View and keeps its uuid, so only the namespace's erase epoch shows it.
Runs a real memory erase on Neo4j and FalkorDB.
"""

# ruff: noqa: F811

from __future__ import annotations

from types import SimpleNamespace

import pytest

from menhir.infrastructure.withheld_memory import fetch_readable_ids
from menhir.services.erasure_coordinator import ERASED
from tests.test_view_erase_fence_online import (  # noqa: F401 - fixtures
    _counted_views,
    _view_props,
    case,
    store,
)

pytestmark = pytest.mark.online


def test_recheck_drops_a_view_that_a_finished_erase_blanked(case: SimpleNamespace) -> None:
    seeded = _counted_views(case)
    read = _view_props(case, seeded.subject)
    ids = [props["uuid"] for props in read]
    assert all("my coins" in str(props) for props in read)
    before = dict(case.adapter.namespace_erasure_epochs())
    assert fetch_readable_ids(case.store, ids, since=before) == set(ids)

    assert case.eraser.erase_memory(seeded.subject)["reason"] == ERASED

    assert all("my coins" not in str(props) for props in _view_props(case, seeded.subject))
    assert fetch_readable_ids(case.store, ids, since=before) == set()
