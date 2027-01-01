"""Online (live Neo4j and embedded FalkorDB) tests for reminders whose stored day cannot be read.

Run only with --run-online. Before #1979 ``add_todo`` stored any text as the due date. On Neo4j one such
reminder made ``date()`` raise, so the reminder window, recall metadata, decay and the retire scan failed
for every namespace. On FalkorDB a text compare took "01/05/2027" for a day long past.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

pytestmark = pytest.mark.online

#: The spelling FalkorDB stores, which its readers compare as text. Neo4j reads it too.
_OLD = "2024-01-01T00:00:00+00:00"

#: Texts that name no day. None may count as past while the reminder is open: a passed day lets decay
#: delete it.
UNREADABLE: list[Any] = [
    "next friday", "tomorrow", "", "x", "01/05/2027", "1 Jan 2020", "12-05-2020", "12052020",
    "2020-13-01", "2020-00-10", "2020-01-32", "2020-1-5", "2020", "2020-01", "abcd-ef-gh",
    "2020 9 5", "2020- 9- 5", "2020-+1-+5", "0000-00-00",
    True, ["2020-01-05"],
]
#: Texts that do name a past day, and were or could be stored before the check.
PAST: list[Any] = ["2020-01-05", "20200105", "2020-01-05T10:00:00Z", "2020-01-05 10:00", "2020-02-30", 20200105]


@pytest.fixture(params=["neo4j", "falkor"])
def graph(request: pytest.FixtureRequest, tmp_path) -> Any:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "unreadable_dates.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _seed(graph: Any, target_date: Any, **props: Any) -> str:
    """A reminder as an older release stored it: the to-do path wrote ``due_date`` unchanged."""
    uid = str(uuid4())
    base = {
        "uuid": uid, "name": "n", "group_id": "other", "namespace": "other", "scope": "PERSISTENT",
        "freshness": "ACTIVE", "content": "the body", "summary": "", "type": "TEMPORAL",
        "status": "open", "source": "claude-code", "edge_count": 0, "sharpness": 0.05,
        "last_accessed": _OLD, "created_at": _OLD, "target_date": target_date,
    }
    graph.execute("CREATE (n:Entity) SET n = $p", params={"p": {**base, **props}})
    return uid


def _seed_all(graph: Any, **props: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    unreadable = {_seed(graph, value, **props): value for value in UNREADABLE}
    return unreadable, {_seed(graph, value, **props): value for value in PAST}


def _today(offset: int = 0) -> str:
    return (datetime.now(timezone.utc).date() + timedelta(days=offset)).isoformat()


@pytest.mark.parametrize("due_date", ["next friday", "2027-01-05T10:00:00Z"])
def test_a_bad_due_date_is_refused_and_stores_nothing(graph: Any, due_date: str) -> None:
    with pytest.raises(ValueError, match="due_date must be a valid ISO date"):
        MemoryGraphAdapter(neo4j=graph).create_todo(
            content="call the bank", code_ref="src/a.py:3", due_date=due_date, namespace="tmp"
        )

    assert graph.execute("MATCH (n) WHERE n.content = 'call the bank' RETURN count(n) AS n")[0]["n"] == 0


def test_the_reminder_window_answers_with_unreadable_days_stored(graph: Any) -> None:
    """Fails on base (Neo4j): one client's bad row raised for every client."""
    adapter = MemoryGraphAdapter(neo4j=graph)
    _seed_all(graph)
    mine = adapter.create_todo(content="mine", due_date=_today(1), namespace="mine")["reminder_uuid"]
    compact = _seed(graph, _today().replace("-", ""))
    instant = _seed(graph, f"{_today(2)}T10:00:00Z")
    last_day = _seed(graph, f"{_today(7)}T10:00:00Z")
    _seed(graph, _today(8))

    def listed(**kwargs: Any) -> list[str]:
        return [row["uuid"] for row in adapter.list_temporal_in_window(window_days=7, **kwargs)]

    assert listed(namespace="mine") == [mine]
    # Ordered by day, however the day was spelled.
    assert listed() == [compact, mine, instant, last_day]
    assert listed(limit=2) == [compact, mine]


def test_recall_metadata_reads_a_passed_day_only_from_a_day(graph: Any) -> None:
    """Fails on base: Neo4j raised, and FalkorDB read "01/05/2027" as passed."""
    unreadable, past = _seed_all(graph)
    ahead = _seed(graph, _today(1))
    today = _seed(graph, _today())

    rows = MemoryGraphAdapter(neo4j=graph).fetch_candidate_metadata(
        [*unreadable, *past, ahead, today]
    )

    assert len(rows) == len(unreadable) + len(past) + 2
    passed = {row["uuid"]: row["target_date_passed"] for row in rows}
    assert {repr(value) for uid, value in unreadable.items() if passed[uid] is not False} == set()
    assert {repr(value) for uid, value in past.items() if passed[uid] is not True} == set()
    assert passed[ahead] is False and passed[today] is False


def test_a_completed_reminder_with_an_unreadable_day_can_still_decay(graph: Any) -> None:
    """Otherwise closing a bad to-do and adding it again leaves the old reminder in recall for good."""
    unreadable, _ = _seed_all(graph, status="completed")
    ahead = _seed(graph, _today(1), status="completed")

    rows = MemoryGraphAdapter(neo4j=graph).fetch_candidate_metadata([*unreadable, ahead])

    passed = {row["uuid"]: row["target_date_passed"] for row in rows}
    assert passed == {**dict.fromkeys(unreadable, True), ahead: False}


def test_decay_reads_a_passed_day_only_from_a_day(graph: Any) -> None:
    """Fails on base: Neo4j stopped decay for the whole graph."""
    adapter = MemoryGraphAdapter(neo4j=graph)
    unreadable, past = _seed_all(graph, freshness="COMPRESSED")

    rows = adapter.fetch_decay_candidates("COMPRESSED", min_days_since_accessed=30, max_edge_count=3)
    passed = {row["uuid"]: row["target_date_passed"] for row in rows}
    assert passed == {**dict.fromkeys(unreadable, False), **dict.fromkeys(past, True)}

    recency = {row["uuid"]: row["recency"] for row in rows}

    def gate(uid: str) -> dict[str, Any]:
        return {
            "min_days": 30.0, "max_edge_count": 3, "max_sharpness": 0.1, "read_type": "TEMPORAL",
            "read_edge_count": 0, "read_sharpness": 0.05, "read_recency": recency[uid],
            "requires_target_date": True, "read_rel_count": 0, "read_rel_signatures": [],
        }

    allowed = {uid for uid in passed if adapter.decay_delete_gate_passes(uid, **gate(uid))}
    assert {repr(value) for uid, value in unreadable.items() if uid in allowed} == set()
    assert {repr(value) for uid, value in past.items() if uid not in allowed} == set()
    kept, gone = next(iter(unreadable)), next(iter(past))
    assert adapter.bridge_and_delete(kept, **gate(kept))["deleted"] == 0
    assert adapter.bridge_and_delete(gone, **gate(gone))["deleted"] == 1


def test_the_retire_scan_reads_a_passed_day_only_from_a_day(graph: Any) -> None:
    unreadable, past = _seed_all(graph)

    rows = build_graph_backend(graph).nominate_retire_candidates(
        namespace="other", idle_days=90, max_edge_count=3, scan_cap=1000
    )
    passed = {row["uuid"]: row["target_date_passed"] for row in rows}
    assert passed == {**dict.fromkeys(unreadable, False), **dict.fromkeys(past, True)}
