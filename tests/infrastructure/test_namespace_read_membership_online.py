"""Which namespace a stored row belongs to, for the reads #899 lists, on both graph engines.

A row can carry ``namespace``, only ``group_id``, or neither, and the default namespace has two
stored spellings. Every read here must place each shape in the same namespace.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

pytestmark = pytest.mark.online

NAMED = {"named-stamped", "named-group-only"}
DEFAULT = {"default-stamped", "default-empty", "default-group-only", "default-over-group", "no-owner"}


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    with FalkorLiteRepository(tmp_path / "namespace-membership.rdb") as repo:
        yield repo


@pytest.fixture
def named(store: Any) -> str:
    """Seed one open reminder of each ownership shape; return the named namespace."""
    ns = "ns899-" + uuid4().hex
    native = build_graph_backend(store).dialect.native
    now = datetime.now(UTC)
    store.execute(
        f"""
        UNWIND $rows AS row
        CREATE (:Entity {{uuid: row.uuid, name: row.uuid, content: 'text',
                          namespace: row.namespace, group_id: row.group_id, type: 'TEMPORAL',
                          scope: 'PERSISTENT', freshness: 'ACTIVE', status: 'open',
                          target_date: $today, created_at: {"$now" if native else "datetime($now)"}}})
        """,
        {
            "today": date.today().isoformat(),
            "now": encode_instant(now) if native else now.isoformat(),
            "rows": [
                {"uuid": uuid, "namespace": stamp, "group_id": group}
                for uuid, stamp, group in (
                    ("named-stamped", ns, ns),
                    ("named-group-only", None, ns),
                    ("default-stamped", "default", ""),
                    ("default-empty", "", ""),
                    ("default-group-only", None, ""),
                    ("default-over-group", "default", ns),
                    ("no-owner", None, None),
                )
            ],
        },
    )
    return ns


READS: dict[str, Callable[[MemoryGraphAdapter, str | None], list[dict[str, Any]]]] = {
    "scope": lambda a, ns: a.fetch_memories_by_scope("PERSISTENT", limit=50, namespace=ns),
    "type": lambda a, ns: a.fetch_memories_by_type("TEMPORAL", limit=50, namespace=ns),
    "reminders": lambda a, ns: a.list_temporal_in_window(window_days=2, namespace=ns),
}


@pytest.mark.parametrize("read", list(READS))
def test_a_read_places_every_stored_shape_in_one_namespace(
    store: Any, named: str, read: str
) -> None:
    adapter = MemoryGraphAdapter(neo4j=store)

    def seen(namespace: str | None) -> set[str]:
        return {row["uuid"] for row in READS[read](adapter, namespace)}

    assert seen(named) == NAMED
    assert seen("default") == DEFAULT
    assert seen("another") == set()
    assert seen(None) == NAMED | DEFAULT


def test_the_conflict_scan_names_the_namespace_that_owns_each_row(store: Any, named: str) -> None:
    """The scan searches for conflicts in the namespace each row names, so a wrong name compares a
    memory with another namespace's memories and never with its own."""
    backend = build_graph_backend(store)

    def owners(namespace: str) -> dict[str, str]:
        rows = backend.find_conflict_scan_candidates(limit=50, cursor=None, namespace=namespace)
        return {row["uuid"]: row["namespace"] for row in rows}

    assert owners(named) == dict.fromkeys(NAMED, named)
    assert owners("default") == dict.fromkeys(DEFAULT, "default")
    assert owners("") == {**dict.fromkeys(NAMED, named), **dict.fromkeys(DEFAULT, "default")}


def test_the_overview_counts_turns_stored_without_a_namespace(store: Any) -> None:
    ns = "ns899-" + uuid4().hex
    store.execute(
        """
        UNWIND $rows AS row
        CREATE (:Episodic {uuid: row.id, namespace: row.namespace})
               -[:ADMITTED_ON]->(:TurnEvidence {turn_id: row.id, namespace: row.namespace})
        """,
        {"rows": [{"id": f"turn-{i}", "namespace": value}
                  for i, value in enumerate((ns, "default", "", None))]},
    )
    backend = build_graph_backend(store)

    def counts(namespace: str | None) -> tuple[int, int]:
        overview = backend.fetch_memory_overview(namespace=namespace)
        return overview["turn_evidence_count"], overview["admission_edge_count"]

    assert counts("default") == (3, 3)
    assert counts(ns) == (1, 1)
    assert counts(None) == (4, 4)
