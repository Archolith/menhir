"""An erase that itself removed or hid derived data must not answer nothing_to_erase.

Unit tests over the fake graph adapter and a temp SQLite sidecar reused from
``tests/test_erasure_coordinator.py``; no live graph and no real telemetry database.
"""

from __future__ import annotations

import pytest

from menhir.mcp.tools.ingest.delete_memory import describe_erase
from menhir.services.erasure_coordinator import (
    ERASED,
    GRAPH_ALREADY_ABSENT,
    NOTHING_TO_ERASE,
)
from tests.test_erasure_coordinator import FakeAdapter, _coordinator, _seed_revision

pytestmark = [pytest.mark.unit]

_ABSENT_SENTENCE = (
    "Memory n-1 was already absent from the graph; data derived from it was removed or hidden."
)

#: Each derived counter on its own, as the graph side reports it when the node is already gone.
_DERIVED_ALONE = [
    ("entities_deleted", {"derived_entities_deleted_uuids": ["ent-1"]}),
    ("entities_flagged", {"derived_entities_flagged_uuids": ["ent-1"]}),
    ("edges_deleted", {"derived_edges_deleted_uuids": ["edge-1"]}),
    ("edges_flagged", {"derived_edges_flagged_uuids": ["edge-1"]}),
    ("conflicts_deleted", {"derived_conflicts_deleted": 1}),
    ("merge_audits_tombstoned", {}),
    ("leftover_views_scrubbed", {"leftover_views_scrubbed": 1}),
    ("leftover_notes_deleted", {"leftover_notes_deleted": 1}),
]


def _adapter(payload: dict, *, tombstoned: int = 0) -> FakeAdapter:
    adapter = FakeAdapter(present=False)
    adapter.delete_memory_detailed = lambda *_a, **_k: {"touched": False, **payload}
    if tombstoned:
        adapter.scrub_merge_audit_for_episodes = lambda *_a, **_k: {
            "merge_audits_tombstoned": tombstoned,
            "merge_absorbed_uuids": [],
        }
    return adapter


@pytest.mark.parametrize(
    ("counter", "payload"),
    _DERIVED_ALONE,
    ids=[counter for counter, _ in _DERIVED_ALONE],
)
def test_a_derived_counter_alone_is_erased_not_nothing_to_erase(tmp_path, counter, payload):
    tombstoned = 1 if counter == "merge_audits_tombstoned" else 0
    coord = _coordinator(tmp_path, _adapter(payload, tombstoned=tombstoned))

    out = coord.erase_memory("n-1")

    assert out["reason"] == ERASED
    assert out["graph_deleted"] == 0
    assert out["derived"][counter] == 1
    text = describe_erase("n-1", out)
    assert _ABSENT_SENTENCE in text
    assert "Erased memory" not in text
    assert "the graph node" not in text


def test_no_derived_work_and_no_graph_or_stored_content_is_nothing_to_erase(tmp_path):
    coord = _coordinator(tmp_path, _adapter({}))

    out = coord.erase_memory("n-1")

    assert out["reason"] == NOTHING_TO_ERASE
    assert out["graph_deleted"] == 0
    assert not any(
        out["derived"][key]
        for key in (
            "entities_deleted",
            "entities_flagged",
            "edges_deleted",
            "edges_flagged",
            "conflicts_deleted",
            "merge_audits_tombstoned",
            "leftover_views_scrubbed",
            "leftover_notes_deleted",
        )
    )


def test_purged_content_still_wins_over_derived_work(tmp_path):
    adapter = _adapter(
        {"derived_entities_deleted_uuids": ["ent-1"], "derived_edges_flagged_uuids": ["e-1"]}
    )
    coord = _coordinator(tmp_path, adapter)
    _seed_revision(tmp_path / "t.db", "n-1")

    out = coord.erase_memory("n-1")

    assert out["reason"] == GRAPH_ALREADY_ABSENT
    assert out["graph_deleted"] == 0
    assert sum(out["purged"].values()) > 0
    assert out["derived"]["entities_deleted"] == 1
    assert out["derived"]["edges_flagged"] == 1
