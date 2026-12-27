"""``FalkorCommandPlan`` on FalkorDBLite: a vetoed command writes nothing, whatever its steps do.

A step gated only by ``WHERE mx_veto IS NULL`` used to write through a veto when it aggregated
before its first write: ``WITH count(x) AS c CREATE ...`` gets one row back from the aggregation
even when no row reached it. A vetoed command now takes a branch that has no steps at all.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.falkor_atomic import (
    FalkorCommandPlan,
    is_postcondition_abort,
)

pytestmark = pytest.mark.online

_AGGREGATING_WRITE = "OPTIONAL MATCH (x:Missing) WITH count(x) AS c CREATE (:Leak {c: c})"


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[Any]:
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    store = FalkorLiteRepository(tmp_path / "plan.rdb")
    try:
        yield store
    finally:
        store.close()


def _leaks(repo: Any) -> int:
    return int(repo.execute("MATCH (n:Leak) RETURN count(n) AS n")[0]["n"])


def _plan(veto: str | None) -> FalkorCommandPlan:
    plan = FalkorCommandPlan()
    plan.guard("RETURN $veto AS veto", {"veto": veto})
    plan.write(_AGGREGATING_WRITE, label="leak")
    plan.write("MERGE (t:Touched {k: 1}) SET t.n = coalesce(t.n, 0) + 1", label="touch", exactly=1, failure="touch")
    return plan


def test_a_vetoed_command_writes_nothing_even_through_an_aggregation(repo: Any) -> None:
    plan = _plan("refused")
    outcome = plan.interpret(repo.execute(*plan.compose()))
    assert outcome.veto == "refused"
    assert outcome.counts == {"leak": 0, "touch": 0}
    assert _leaks(repo) == 0
    assert repo.execute("MATCH (t:Touched) RETURN count(t) AS n")[0]["n"] == 0


def test_an_unvetoed_command_runs_every_step_and_reports_its_counts(repo: Any) -> None:
    plan = _plan(None)
    outcome = plan.interpret(repo.execute(*plan.compose()))
    assert outcome.committed
    assert outcome.counts == {"leak": 1, "touch": 1}
    assert _leaks(repo) == 1


def test_a_failed_postcondition_still_rolls_every_write_back(repo: Any) -> None:
    plan = FalkorCommandPlan()
    plan.write(_AGGREGATING_WRITE, label="leak")
    plan.write("MATCH (n:Absent) SET n.x = 1", label="miss", at_least=1, failure="miss")
    with pytest.raises(Exception) as raised:
        repo.execute(*plan.compose())
    assert is_postcondition_abort(raised.value)
    assert _leaks(repo) == 0


def test_the_reading_branch_runs_before_the_writing_one(repo) -> None:
    """The guard reads what the step writes: a second answer would make two rows."""
    guard = (
        "OPTIONAL MATCH (m:OrderMarker {k: $k}) "
        "RETURN CASE WHEN m IS NULL THEN null ELSE 'exists' END AS veto"
    )

    def plan() -> FalkorCommandPlan:
        command = FalkorCommandPlan()
        command.guard(guard, {"k": "one"})
        command.write("CREATE (:OrderMarker {k: $k})", {"k": "one"}, label="mark", exactly=1, failure="mark")
        return command

    first = plan()
    rows = repo.execute(*first.compose())
    assert len(rows) == 1 and first.interpret(rows).committed
    second = plan()
    assert second.interpret(repo.execute(*second.compose())).veto == "exists"
    assert repo.execute("MATCH (m:OrderMarker) RETURN count(m) AS n")[0]["n"] == 1


_SUBQUERY_WRITE = (
    "MERGE (s:Src {k: 1}) WITH s "
    "CALL { WITH s RETURN 1 AS v UNION WITH s RETURN 2 AS v } "
    "CREATE (s)-[:TO {v: v}]->(:Tgt)"
)


@pytest.mark.parametrize("veto", ["refused", None])
def test_a_subquery_step_is_gated_by_the_veto_and_runs_without_one(repo: Any, veto: str | None) -> None:
    plan = FalkorCommandPlan()
    plan.guard("RETURN $veto AS veto", {"veto": veto})
    plan.write(_SUBQUERY_WRITE, label="nested", exactly=2, failure="nested", subqueries=True)
    outcome = plan.interpret(repo.execute(*plan.compose()))
    edges = repo.execute("MATCH (:Src)-[r:TO]->(:Tgt) RETURN count(r) AS n")[0]["n"]
    if veto:
        assert outcome.veto == veto and edges == 0
        assert repo.execute("MATCH (n) RETURN count(n) AS n")[0]["n"] == 0
    else:
        assert outcome.committed and outcome.counts == {"nested": 2} and edges == 2
