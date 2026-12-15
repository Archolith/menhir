"""Online (live Neo4j and embedded FalkorDB) contract tests for TemporalRepository writes.

Run only with --run-online. Both engines must agree on: the stored target_date spelling, a refused
invalid date, and a completion instant the existing readers can compare.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.temporal_repository import TemporalRepository

pytestmark = pytest.mark.online


@pytest.fixture(params=["neo4j", "falkor"])
def graph(request: pytest.FixtureRequest, tmp_path) -> Any:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        from menhir.infrastructure.falkor import FalkorLiteRepository

        repo = FalkorLiteRepository(tmp_path / "temporal_online.rdb")
        try:
            yield repo
        finally:
            repo.close()


def _node(graph: Any, uuid: str) -> dict[str, Any]:
    rows = graph.execute(
        "MATCH (n:Entity {uuid: $uuid}) RETURN n.target_date AS target_date, "
        "n.status AS status, n.last_accessed AS last_accessed, n.created_at AS created_at",
        {"uuid": uuid},
    )
    assert len(rows) == 1
    return rows[0]


def _as_instant(value: Any) -> datetime:
    """Neo4j returns a typed datetime; FalkorDB a canonical UTC string, decoded the shared way."""
    if isinstance(value, str):
        from menhir.infrastructure.falkor import decode_instant

        return decode_instant(value)
    return value.to_native() if hasattr(value, "to_native") else value


def test_non_canonical_target_date_is_stored_canonical(graph: Any) -> None:
    """Catches FalkorDB storing the raw spelling (string compares then misorder it)."""
    repo = TemporalRepository(graph)
    created = repo.create_temporal(
        content=f"dentist {uuid4().hex}", target_date="20270205", namespace=f"tmp-{uuid4().hex}"
    )
    assert created["target_date"] == "2027-02-05"
    assert _node(graph, created["uuid"])["target_date"] == "2027-02-05"


def test_invalid_target_date_is_refused_and_writes_nothing(graph: Any) -> None:
    """Catches a malformed date reaching the graph, where date() later fails every read."""
    repo = TemporalRepository(graph)
    marker = f"bad-date-{uuid4().hex}"
    with pytest.raises(ValueError, match="target_date must be a valid ISO date"):
        repo.create_temporal(content=marker, target_date="2027-13-45", namespace=f"tmp-{uuid4().hex}")
    rows = graph.execute("MATCH (n:Entity {content: $c}) RETURN count(n) AS n", {"c": marker})
    assert rows[0]["n"] == 0


def test_complete_temporal_stores_an_instant_the_readers_can_compare(graph: Any) -> None:
    """Catches complete_temporal writing a raw string on FalkorDB while create wrote an encoded one."""
    repo = TemporalRepository(graph)
    namespace = f"tmp-{uuid4().hex}"
    today = datetime.now(timezone.utc).date()
    created = repo.create_temporal(
        content=f"pay rent {uuid4().hex}", target_date=today.strftime("%Y%m%d"), namespace=namespace
    )
    assert [r["uuid"] for r in repo.list_in_window(window_days=1, namespace=namespace)] == [
        created["uuid"]
    ]
    before = _as_instant(_node(graph, created["uuid"])["last_accessed"])

    assert repo.complete_temporal(created["uuid"]) is True

    node = _node(graph, created["uuid"])
    after = _as_instant(node["last_accessed"])
    assert node["status"] == "completed"
    assert after.tzinfo is not None and after >= before
    assert _as_instant(node["created_at"]) <= after
    assert repo.list_in_window(window_days=1, namespace=namespace) == []
    assert repo.complete_temporal(created["uuid"]) is False
    assert date.fromisoformat(created["target_date"]) == today
