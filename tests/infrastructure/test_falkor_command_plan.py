"""Offline contract of ``falkor_atomic.FalkorCommandPlan`` (#1483): what it composes and refuses."""

from __future__ import annotations

import pytest

from menhir.infrastructure.falkor_atomic import (
    POSTCONDITION_ABORT_TEXT,
    RETRYABLE_ABORT_TEXT,
    CommandLimits,
    FalkorAtomicWriteRolledBack,
    FalkorAtomicWriteUnsupported,
    FalkorCommandAborted,
    FalkorCommandOutcomeUnknown,
    FalkorCommandPlan,
    FalkorCommandTooLarge,
    command_body,
    is_postcondition_abort,
)

_GUARD = "OPTIONAL MATCH (q:Q {uuid: $q}) RETURN CASE WHEN q IS NULL THEN 'missing' ELSE null END AS veto"


def test_command_body_drops_a_final_plain_projection_only() -> None:
    assert command_body("MATCH (n {uuid: $u}) SET n.x = 1 RETURN count(n) AS c") == "MATCH (n {uuid: $u}) SET n.x = 1 "
    assert command_body("CREATE (:A {name: 'RETURN me'})") == "CREATE (:A {name: 'RETURN me'})"
    # A RETURN inside a string literal or a comment is not the statement's projection.
    assert command_body("MERGE (a:A) SET a.t = 'x RETURN y' // RETURN z\n RETURN a.t AS t").endswith("RETURN z\n ")


@pytest.mark.parametrize(
    "query",
    [
        "MATCH (n) RETURN n",  # a read
        "MATCH (n) SET n.x = 1 RETURN DISTINCT n.x AS x",
        "MATCH (n) SET n.x = 1 RETURN n.x AS x ORDER BY x",
        "MATCH (n) SET n.x = 1 RETURN n.x AS x LIMIT 1",
        "MATCH (n) SET n.x = 1 RETURN n AS n UNION MATCH (m) RETURN m AS n",
        "CALL { CREATE (:A) } RETURN 1 AS x",
        "CREATE (:A); CREATE (:B)",
        "MATCH (n) SET n.x = 1 RETURN n AS n WITH n RETURN n AS m",
    ],
)
def test_command_body_refuses_what_cannot_nest(query: str) -> None:
    with pytest.raises(FalkorAtomicWriteUnsupported):
        command_body(query)


def test_compose_gates_every_write_on_the_guards_and_checks_counts() -> None:
    plan = FalkorCommandPlan()
    plan.guard(_GUARD, {"q": "q-1"})
    plan.guard(_GUARD.replace("'missing'", "'second'"), {"q": "q-1"})
    plan.write("MERGE (t:T {uuid: $u}) RETURN t.uuid AS uuid", {"u": "t-1"}, label="twin")
    plan.write(
        "MATCH (q:Q {uuid: $q}) SET q.t = $u", {"q": "q-1", "u": "t-1"},
        label="commit", at_least=1, failure="link_target_missing", outputs={"seen": "1"},
    )
    query, params = plan.compose()

    assert params == {
        "mx_g0": {"q": "q-1"}, "mx_g1": {"q": "q-1"},
        "mx_p0": {"u": "t-1"}, "mx_p1": {"q": "q-1", "u": "t-1"},
    }
    assert "$mx_p0.u" in query and "$mx_p1.q" in query and "$u" not in query
    assert "WITH coalesce(mx_seed[0], mx_seed[1]) AS mx_veto" in query
    assert query.count("WHERE mx_veto IS NULL") == 1  # the branch gate
    assert query.count("WHERE mx_acc[0] IS NULL") == 2  # one per step
    assert "mx_veto IS NOT NULL OR (mx_ran = 1 AND mx_s1 >= 1)" in query
    assert "sum(mx_i1_seen) AS mx_o1_seen" in query
    # A guard that yields other than one row fails closed instead of letting writes through.
    assert "ELSE 'guard_cardinality'" in query
    # Two branches re-ask the guards: the vetoed one writes nothing, the other runs the steps.
    vetoed, unvetoed = query.split("\nUNION ALL\n")
    assert "WITH mx_veto WHERE mx_veto IS NOT NULL" in vetoed and "MERGE (t:T" not in vetoed
    assert vetoed.endswith("RETURN mx_veto AS veto, 0 AS mx_s0, 0 AS mx_s1, 0 AS mx_o1_seen, 1 AS mx_ok")
    gate = unvetoed.index("WITH mx_veto WHERE mx_veto IS NULL\n")
    assert unvetoed.index("CALL { WITH mx_seed") < gate < unvetoed.index("MERGE (t:T")


def test_interpret_reads_the_veto_counts_and_outputs() -> None:
    plan = FalkorCommandPlan()
    plan.write("CREATE (:A)", label="a", outputs={"n": "1"})
    plan.write("CREATE (:B)", label="b")
    outcome = plan.interpret([{"veto": None, "mx_s0": 2, "mx_o0_n": 2, "mx_s1": 1, "mx_ok": 1}])
    assert outcome.committed and outcome.counts == {"a": 2, "b": 1}
    assert outcome.outputs == {"a": {"n": 2}, "b": {}}
    vetoed = plan.interpret([{"veto": "epoch_moved", "mx_s0": 0, "mx_o0_n": 0, "mx_s1": 0, "mx_ok": 1}])
    assert vetoed.veto == "epoch_moved" and not vetoed.committed
    # No single row: the command may have committed, so the outcome is unknown, not rolled back.
    for rows in ([], [{"veto": None}, {"veto": "x"}]):
        with pytest.raises(FalkorCommandOutcomeUnknown) as unknown:
            plan.interpret(rows)
        assert not isinstance(unknown.value, FalkorAtomicWriteRolledBack)


def test_plan_refuses_bad_steps_and_guards() -> None:
    plan = FalkorCommandPlan()
    with pytest.raises(FalkorAtomicWriteUnsupported):
        plan.guard("MATCH (q) SET q.x = 1 RETURN null AS veto")
    with pytest.raises(FalkorAtomicWriteUnsupported):
        plan.guard("MATCH (q) RETURN q.reason AS reason")
    with pytest.raises(ValueError, match="failure"):
        plan.write("CREATE (:A)", label="a", at_least=1)
    plan.write("CREATE (:A)", label="a")
    with pytest.raises(ValueError, match="unique"):
        plan.write("CREATE (:B)", label="a")
    with pytest.raises(ValueError, match="missing atomic write parameter"):
        plan.write("CREATE (:C {u: $missing})", label="c")
        plan.compose()
    with pytest.raises(ValueError, match="at least one"):
        FalkorCommandPlan().compose()


def test_limits_refuse_before_anything_is_sent() -> None:
    plan = FalkorCommandPlan(CommandLimits(max_steps=2))
    plan.write("CREATE (:A)", label="a")
    plan.write("CREATE (:B)", label="b")
    with pytest.raises(FalkorCommandTooLarge) as refused:
        plan.write("CREATE (:C)", label="c")
    # The failure classifier greps persisted text, where digits can read as an HTTP 429 or 503.
    assert not any(ch.isdigit() for ch in str(refused.value))

    big = FalkorCommandPlan(CommandLimits(max_bytes=2048))
    big.write("UNWIND $rows AS row CREATE (:A {v: row})", {"rows": ["x" * 100] * 30}, label="a")
    with pytest.raises(FalkorCommandTooLarge) as refused:
        big.compose()
    assert not any(ch.isdigit() for ch in str(refused.value))


def test_postcondition_abort_is_recognised_only_from_the_server_error() -> None:
    class ResponseError(Exception):
        pass

    assert is_postcondition_abort(ResponseError(f"ArgumentError: {POSTCONDITION_ABORT_TEXT}"))
    assert not is_postcondition_abort(ResponseError("Division by zero"))
    assert not is_postcondition_abort(RuntimeError(POSTCONDITION_ABORT_TEXT))

    plan = FalkorCommandPlan()
    plan.write("CREATE (:A)", label="a", at_least=1, failure="link_target_missing")
    plan.write("CREATE (:B)", label="b", exactly=1, failure="link_target_missing")
    aborted = plan.aborted()
    assert isinstance(aborted, FalkorCommandAborted)
    assert aborted.failures == frozenset({"link_target_missing"})


def test_a_plan_without_retryable_checks_composes_the_same_text() -> None:
    plan = FalkorCommandPlan()
    plan.write("CREATE (:A)", label="a", at_least=1, failure="link_target_missing")
    plan.write("CREATE (:B)", label="b", exactly=1, failure="link_target_missing")
    query, _ = plan.compose()
    assert "mx_ok2" not in query
    assert "substring(" not in query


def test_a_retryable_check_uses_an_mx_ok2_substring_column_after_mx_ok() -> None:
    plan = FalkorCommandPlan()
    plan.write("CREATE (:A)", label="a", at_least=1, failure="link_target_missing")
    plan.write("CREATE (:B)", label="b", exactly=1, failure="retry_later", retryable=True)
    query, _ = plan.compose()
    # The retryable check is a negative substring start in its own column, exempt from a veto.
    assert (
        "size(substring('a',CASE WHEN mx_veto IS NOT NULL OR (mx_s1 = 1) THEN 0 ELSE -1 END,0)) AS mx_ok2"
        in query
    )
    assert query.index("AS mx_ok") < query.index("AS mx_ok2")
    # The range column keeps only the ordinary check, so its error wins when both fail.
    assert "mx_veto IS NOT NULL OR (mx_ran = 1 AND mx_s0 >= 1) THEN 1 ELSE 0 END)) AS mx_ok" in query


def test_a_plan_of_only_retryable_checks_keeps_only_the_steps_ran_check_in_the_range_guard() -> None:
    plan = FalkorCommandPlan()
    plan.write("CREATE (:A)", label="a", at_least=1, failure="retry_later", retryable=True)
    query, _ = plan.compose()
    assert "CASE WHEN mx_veto IS NOT NULL OR (mx_ran = 1) THEN 1 ELSE 0 END)) AS mx_ok" in query
    assert "CASE WHEN mx_veto IS NOT NULL OR (mx_s0 >= 1) THEN 0 ELSE -1 END,0)) AS mx_ok2" in query


def test_retryable_needs_a_count_postcondition_and_a_failure_name() -> None:
    plan = FalkorCommandPlan()
    with pytest.raises(ValueError, match="at_least or exactly"):
        plan.write("CREATE (:A)", label="a", failure="retry_later", retryable=True)
    with pytest.raises(ValueError, match="failure"):
        plan.write("CREATE (:A)", label="a", at_least=1, retryable=True)
    assert plan.steps == []


def test_abort_for_tells_a_range_abort_from_a_retryable_abort() -> None:
    class ResponseError(Exception):
        pass

    plan = FalkorCommandPlan()
    plan.write("CREATE (:A)", label="a", at_least=1, failure="link_target_missing")
    plan.write("CREATE (:B)", label="b", exactly=1, failure="retry_later", retryable=True)

    range_abort = plan.abort_for(ResponseError(f"ArgumentError: {POSTCONDITION_ABORT_TEXT}"))
    assert isinstance(range_abort, FalkorCommandAborted)
    assert range_abort.failures == frozenset({"link_target_missing"})

    retryable_abort = plan.abort_for(ResponseError(RETRYABLE_ABORT_TEXT))
    assert isinstance(retryable_abort, FalkorCommandAborted)
    assert retryable_abort.failures == frozenset({"retry_later"})
    # A division error is a statement's own failure, even in a plan with retryable checks.
    assert plan.abort_for(ResponseError("Division by zero")) is None


def test_abort_for_ignores_errors_that_report_no_check_of_this_plan() -> None:
    class ResponseError(Exception):
        pass

    retryable = FalkorCommandPlan()
    retryable.write("CREATE (:A)", label="a", at_least=1, failure="retry_later", retryable=True)
    ordinary = FalkorCommandPlan()
    ordinary.write("CREATE (:A)", label="a", at_least=1, failure="link_target_missing")

    # The retryable text reports retryable checks only, so a plan without them has no abort.
    assert ordinary.abort_for(ResponseError(RETRYABLE_ABORT_TEXT)) is None
    # Not the server error type, another server error, or a longer text that merely names it.
    assert retryable.abort_for(RuntimeError(RETRYABLE_ABORT_TEXT)) is None
    assert retryable.abort_for(ResponseError("Syntax error")) is None
    assert retryable.abort_for(ResponseError(f"boom: {RETRYABLE_ABORT_TEXT}")) is None


def test_aborted_names_only_the_ordinary_failures() -> None:
    plan = FalkorCommandPlan()
    plan.write("CREATE (:A)", label="a", at_least=1, failure="link_target_missing")
    plan.write("CREATE (:B)", label="b", exactly=1, failure="retry_later", retryable=True)
    assert plan.aborted().failures == frozenset({"link_target_missing"})


@pytest.mark.parametrize(
    "call",
    [
        "timestamp()",
        "rand()",
        "randomUUID()",
        "datetime( )",
        "datetime({timezone: 'UTC'}).epochSeconds",
        "`rand`()",
        "toInteger(rand() * 10)",
    ],
)
def test_a_guard_that_reads_the_clock_or_a_random_value_is_refused(call) -> None:
    plan = FalkorCommandPlan()
    with pytest.raises(FalkorAtomicWriteUnsupported, match="clock or a random value"):
        plan.guard(f"RETURN CASE WHEN {call} > 0 THEN null ELSE 'x' END AS veto")


def test_a_guard_may_compare_a_clock_parameter() -> None:
    plan = FalkorCommandPlan()
    plan.guard("RETURN CASE WHEN $now > 0 THEN null ELSE 'x' END AS veto", {"now": 1})
    plan.guard(
        "RETURN CASE WHEN datetime($at).epochSeconds > 0 THEN null ELSE 'x' END AS veto",
        {"at": "2026-01-01T00:00:00Z"},
    )


_SUBQUERY_STEP = (
    "MATCH (s:S {k: $k}) "
    "CALL { WITH s WITH s WHERE s.a IS NULL RETURN s AS t UNION WITH s MERGE (t:T {k: s.k}) RETURN t } "
    "MERGE (s)-[:TO]->(t) RETURN count(*) AS n"
)


def test_command_body_takes_a_whole_subquery_only_when_asked() -> None:
    with pytest.raises(FalkorAtomicWriteUnsupported):
        command_body(_SUBQUERY_STEP)
    body = command_body(_SUBQUERY_STEP, subqueries=True)
    # The RETURNs inside the subquery stay; only the statement's own projection goes.
    assert body.endswith("MERGE (s)-[:TO]->(t) ")
    assert "RETURN s AS t UNION" in body


@pytest.mark.parametrize(
    "query",
    [
        "MATCH (n) SET n.x = 1 RETURN n AS n UNION MATCH (m) RETURN m AS n",  # UNION outside a CALL
        "MATCH (n) CALL { WITH n SET n.x = 1 RETURN n AS m ",  # an unclosed CALL
        "CALL { CREATE (:A) RETURN 1 AS a }; CREATE (:B)",  # a second statement
        "MATCH (n) CALL { WITH n RETURN n AS m } RETURN m AS m",  # no write anywhere
    ],
)
def test_subqueries_still_refuse_what_cannot_nest(query: str) -> None:
    with pytest.raises(FalkorAtomicWriteUnsupported):
        command_body(query, subqueries=True)


def test_plan_write_passes_subqueries_through() -> None:
    plan = FalkorCommandPlan()
    plan.write(_SUBQUERY_STEP, {"k": 1}, label="nested", subqueries=True)
    query, _ = plan.compose()
    assert "UNION WITH s MERGE (t:T {k: s.k})" in query
