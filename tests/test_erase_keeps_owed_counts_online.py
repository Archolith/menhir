"""An erase resets counting cursors but keeps the subjects whose counts are still owed (#1656).

Both engines. The owed list sits on the counting watermark, and nothing else remembers it.
"""

# ruff: noqa: F811

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.turn_evidence_repository import CountingFenceLost
from menhir.services.counting_consolidation_rebuild import _rebuild_owed_namespaces
from tests.test_erase_blanks_view_text_online import (  # noqa: F401
    PATHS,
    _attach_to_erased_turn,
    _create_subject_entity,
    _create_turn,
    _erase,
    _record_assertion,
    _seed_two_versions,
    case,
    engine,
    store,
    views,
)

pytestmark = pytest.mark.online

_AT = "2026-07-20T00:00:00+00:00"


def _claim(case: SimpleNamespace, namespace: str, run_id: str = "run-1") -> dict[str, Any]:
    claim = case.adapter.claim_counting_namespace(
        namespace, run_id=run_id, lease_seconds=600, now=_AT
    )
    assert claim is not None
    return dict(claim)


def _owe(case: SimpleNamespace, namespace: str, subjects: list[str]) -> dict[str, Any]:
    """A run that holds the namespace, has read some turns, and still owes these rebuilds."""
    claim = _claim(case, namespace)
    _advance(case, namespace, claim)
    case.store.execute(
        "MATCH (w:CountingConsolidationWatermark {group_id: $ns}) SET w.rebuild_subjects = $s",
        params={"ns": namespace, "s": subjects},
    )
    return claim


def _advance(case: SimpleNamespace, namespace: str, claim: dict[str, Any]) -> None:
    case.adapter.advance_counting_cursor(
        namespace, cursor_at=_AT, cursor_uuid="turn-read", perceiver_version="v1", at=_AT,
        run_id="run-1", incarnation=claim["incarnation"], epoch=claim["epoch"],
    )


def _marks(case: SimpleNamespace) -> dict[str, dict[str, Any]]:
    rows = case.store.execute(
        "MATCH (w:CountingConsolidationWatermark) RETURN properties(w) AS p"
    )
    marks = {str(row["p"]["group_id"]): dict(row["p"]) for row in rows}
    assert len(marks) == len(rows)
    return marks


def _claimed_turn(case: SimpleNamespace) -> None:
    """The message to erase, with one claim read from it, so the erase resets the cursors."""
    _create_subject_entity(case, case.erased_ns)
    _create_turn(case, case.erased_ns, case.erased_turn, text="I own 37 coins")
    _record_assertion(
        case, namespace=case.erased_ns, anchor=case.erased_turn, value=37,
        valid_at=_AT, stated_span="I own 37 coins",
    )


@pytest.mark.parametrize("path", PATHS)
def test_each_erase_keeps_what_surviving_namespaces_owe(case: SimpleNamespace, path: str) -> None:
    _claimed_turn(case)
    versions = _seed_two_versions(case, "counter", case.sentinel)
    _attach_to_erased_turn(case, [v["uuid"] for v in versions], case.erased_turn)
    for namespace in (case.erased_ns, case.view_ns, case.keep_ns):
        _owe(case, namespace, [f"owed-in-{namespace}"])

    _erase(case, path)

    marks = _marks(case)
    assert marks[case.view_ns]["rebuild_subjects"] == [f"owed-in-{case.view_ns}"]
    assert marks[case.view_ns].get("cursor_at") is None
    assert marks[case.view_ns].get("owner") is None
    if path == "memory":
        assert marks[case.erased_ns]["rebuild_subjects"] == [f"owed-in-{case.erased_ns}"]
        assert marks[case.erased_ns].get("cursor_at") is None
    else:
        assert case.erased_ns not in marks
    # A namespace the erase does not touch keeps its run and its place.
    assert marks[case.keep_ns]["owner"] == "run-1"
    assert marks[case.keep_ns].get("cursor_at") is not None


def test_the_run_that_was_counting_is_stopped_and_cannot_settle_the_debt(
    case: SimpleNamespace,
) -> None:
    _claimed_turn(case)
    old = _owe(case, case.erased_ns, ["still-owed"])

    _erase(case, "memory")

    with pytest.raises(CountingFenceLost):
        _advance(case, case.erased_ns, old)
    with pytest.raises(CountingFenceLost):
        case.adapter.retire_prior_version_occurrences(
            case.erased_ns, [case.erased_turn], perceiver_version="v2", run_id="run-1",
            incarnation=old["incarnation"], epoch=old["epoch"],
        )
    new = _claim(case, case.erased_ns)  # the same run id
    assert new["incarnation"] not in ("", "None", old["incarnation"])
    assert new["rebuild_subjects"] == ["still-owed"]
    case.adapter.release_counting_claim(
        case.erased_ns, run_id="run-1", incarnation=old["incarnation"],
        rebuilt_subjects=["still-owed"],
    )
    assert _marks(case)[case.erased_ns]["rebuild_subjects"] == ["still-owed"]


def test_the_owed_rebuild_runs_after_the_erase(case: SimpleNamespace) -> None:
    """Also settles a subject that is no longer in the graph, so it cannot stay owed for good."""
    _claimed_turn(case)
    _owe(case, case.erased_ns, [case.subject_uuid, "not-in-the-graph"])

    _erase(case, "memory")

    assert case.adapter.list_counting_owed_namespaces(limit=10) == [case.erased_ns]
    failed: set[tuple[str, str]] = set()
    _rebuild_owed_namespaces(
        case.adapter, case.adapter.scalar_state_service(), run_id="run-2", limit=10,
        lease_seconds=600, history=False, failed=failed,
    )
    assert failed == set()
    assert case.adapter.list_counting_owed_namespaces(limit=10) == []


def test_erased_subjects_leave_every_owed_list(case: SimpleNamespace) -> None:
    """The erased message's own subject goes with it; one that another message names stays."""
    _create_subject_entity(case, case.erased_ns)
    case.store.execute(
        "CREATE (t:Episodic {uuid: $t, name: 'm', content: 'c', group_id: $ns, namespace: $ns}) "
        "CREATE (o:Episodic {uuid: 'other', name: 'm', content: 'c', group_id: $ns, namespace: $ns})"
        "CREATE (a:Entity {uuid: 'only-here', name: 'a', group_id: $ns, namespace: $ns}) "
        "CREATE (b:Entity {uuid: 'shared', name: 'b', group_id: $ns, namespace: $ns}) "
        "CREATE (t)-[:MENTIONS]->(a) CREATE (t)-[:MENTIONS]->(b) CREATE (o)-[:MENTIONS]->(b)",
        params={"t": case.erased_turn, "ns": case.erased_ns},
    )
    for namespace in (case.erased_ns, case.keep_ns):
        _owe(case, namespace, ["only-here", "shared", "unrelated"])

    result = case.adapter.delete_memory_detailed(case.erased_turn, scope_namespace=case.erased_ns)

    gone = {row["uuid"] for row in case.store.execute("MATCH (n:Entity) RETURN n.uuid AS uuid")}
    assert result["touched"] is True and "only-here" not in gone and "shared" in gone
    marks = _marks(case)
    for namespace in (case.erased_ns, case.keep_ns):
        assert marks[namespace]["rebuild_subjects"] == ["shared", "unrelated"]
        assert "owed_lock" not in marks[namespace]
    assert marks[case.keep_ns]["owner"] == "run-1"


def test_erasing_an_owed_subject_itself(case: SimpleNamespace) -> None:
    _claimed_turn(case)
    _owe(case, case.erased_ns, [case.subject_uuid, "unrelated"])

    case.adapter.delete_memory_detailed(case.subject_uuid, scope_namespace=case.erased_ns)

    assert _marks(case)[case.erased_ns]["rebuild_subjects"] == ["unrelated"]


@pytest.mark.parametrize("scoped", [True, False])
def test_erasing_a_subject_already_gone(case: SimpleNamespace, scoped: bool) -> None:
    """A scoped erase stays in its namespace; a raw capture it deletes leaves the list too."""
    case.store.execute(
        "CREATE (:Entity {uuid: 'leftover-capture', name: 'c', raw_capture_for: 'gone', "
        "group_id: $ns, namespace: $ns})",
        params={"ns": case.erased_ns},
    )
    owed = ["gone", "leftover-capture", "unrelated"]
    for namespace in (case.erased_ns, case.keep_ns):
        _owe(case, namespace, owed)

    case.adapter.delete_memory_detailed(
        "gone", scope_namespace=case.erased_ns if scoped else None
    )

    assert case.store.execute("MATCH (n:Entity) RETURN n.uuid AS uuid") == []
    marks = _marks(case)
    assert marks[case.erased_ns]["rebuild_subjects"] == ["unrelated"]
    assert marks[case.keep_ns]["rebuild_subjects"] == (owed if scoped else ["unrelated"])
    assert marks[case.erased_ns]["owner"] == "run-1"


def test_a_subject_that_exists_again_stays_owed(case: SimpleNamespace) -> None:
    _create_subject_entity(case, case.erased_ns)
    _owe(case, case.erased_ns, [case.subject_uuid, "gone"])

    MemoryQueryRepository(case.store)._erase_absent_target(
        case.subject_uuid, [case.subject_uuid, "gone"], case.erased_ns, None, "op", None
    )

    assert _marks(case)[case.erased_ns]["rebuild_subjects"] == [case.subject_uuid]


def test_a_default_erase_drops_its_list_under_every_spelling(case: SimpleNamespace) -> None:
    case.erased_ns = "default"
    _claimed_turn(case)
    _claim(case, "default")
    # FalkorDB cannot hold '' here: storing it in a unique property kills the server.
    spellings = ["default"] if case.engine == "falkor" else ["default", ""]
    for spelling in spellings:
        case.store.execute(
            "MERGE (w:CountingConsolidationWatermark {group_id: $ns}) SET w.rebuild_subjects = $s",
            params={"ns": spelling, "s": ["owed"]},
        )
    assert set(_marks(case)) == set(spellings)

    _erase(case, "purge")

    assert _marks(case) == {}


@pytest.fixture
def neo4j_case(case: SimpleNamespace) -> SimpleNamespace:
    if case.engine != "neo4j":
        pytest.skip("FalkorDB runs one write at a time")
    return case


def _blocked(case: SimpleNamespace, needle: str) -> None:
    """Wait until a transaction running ``needle`` is waiting for a lock."""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        rows = case.store.execute(
            "SHOW TRANSACTIONS YIELD currentQuery, status "
            "WHERE currentQuery CONTAINS $needle AND NOT currentQuery CONTAINS 'SHOW TRANS' "
            "AND status STARTS WITH 'Blocked' RETURN status",
            params={"needle": needle},
        )
        if rows:
            return
        time.sleep(0.05)
    pytest.fail(f"nothing was waiting on {needle}")


def _run(work: Any) -> tuple[threading.Thread, list[BaseException]]:
    errors: list[BaseException] = []

    def body() -> None:
        try:
            work()
        except BaseException as exc:  # noqa: BLE001 - handed to the test
            errors.append(exc)

    thread = threading.Thread(target=body, daemon=True)
    thread.start()
    return thread, errors


@pytest.fixture(params=["constraint", "no-constraint"])
def watermark_constraint(request: pytest.FixtureRequest, neo4j_case: SimpleNamespace) -> None:
    """With the constraint a write waits at another point than without it."""
    if request.param == "constraint":
        neo4j_case.adapter.activate_scalar_state()
        return
    neo4j_case.store.execute("DROP CONSTRAINT counting_watermark_group_unique IF EXISTS")


@pytest.mark.parametrize("owed", [["still-owed"], []], ids=["owed", "nothing-owed"])
@pytest.mark.parametrize("write", ["advance", "retire", "renew", "release"])
@pytest.mark.usefixtures("watermark_constraint")
def test_a_counting_write_waiting_for_the_erase_does_not_go_ahead(
    neo4j_case: SimpleNamespace, write: str, owed: list[str]
) -> None:
    """It holds a claim that was good when the erase began."""
    from menhir.infrastructure.owed_counts_carry import reset_watermarks_cypher

    case = neo4j_case
    _claimed_turn(case)
    # A count read by an older version: what a retire that still held the claim would retire.
    case.store.execute(
        "MATCH (a:TypedAssertion) SET a.operation = 'occurrence', a.claim_ordinal = 1, "
        "a.perceiver_version = 'v1'"
    )
    old = _owe(case, case.erased_ns, owed)
    held = {"run_id": "run-1", "incarnation": old["incarnation"]}
    renewed: list[bool] = []

    def work() -> None:
        if write == "advance":
            _advance(case, case.erased_ns, old)
        elif write == "retire":
            case.adapter.retire_prior_version_occurrences(
                case.erased_ns, [case.erased_turn], perceiver_version="v2",
                epoch=old["epoch"], **held,
            )
        elif write == "renew":
            renewed.append(case.adapter.renew_counting_claim(
                case.erased_ns, epoch=old["epoch"], lease_seconds=600, now=_AT, **held
            ))
        else:
            case.adapter.release_counting_claim(case.erased_ns, rebuilt_subjects=owed, **held)

    with case.store._get_driver().session(database=case.store.database) as session:
        erase = session.begin_transaction()
        erase.run(
            "UNWIND [$ns] AS ns "
            "OPTIONAL MATCH (w:CountingConsolidationWatermark {group_id: ns}) "
            + reset_watermarks_cypher()
            + " RETURN size(watermarks) AS n",
            ns=case.erased_ns,
        ).consume()
        thread, errors = _run(work)
        _blocked(case, "CountingConsolidationWatermark")
        erase.commit()
        thread.join(30)

    assert not thread.is_alive()
    refused = [CountingFenceLost] if write in ("advance", "retire") else []
    assert [type(error) for error in errors] == refused
    assert renewed == ([False] if write == "renew" else [])
    [claim] = case.store.execute(
        "MATCH (a:TypedAssertion) RETURN a.retired_reason AS reason, "
        "EXISTS { (:TypedAssertionHead)-[:CURRENT]->(a) } AS current"
    )
    assert (claim["reason"], claim["current"]) == (None, True)
    marks = _marks(case)
    if not owed:
        assert marks == {}
        return
    mark = marks[case.erased_ns]
    assert mark["rebuild_subjects"] == owed
    assert {"cursor_at", "owner", "lease_expires_at", "fence_lock"}.isdisjoint(mark)


@pytest.mark.parametrize("write", ["renew", "release"])
def test_a_write_waiting_for_a_new_owner_leaves_its_claim_alone(
    neo4j_case: SimpleNamespace, write: str
) -> None:
    case = neo4j_case
    old = _owe(case, case.erased_ns, ["still-owed"])
    held = {"run_id": "run-1", "incarnation": old["incarnation"]}
    renewed: list[bool] = []

    def work() -> None:
        if write == "renew":
            renewed.append(case.adapter.renew_counting_claim(
                case.erased_ns, epoch=old["epoch"], lease_seconds=600, now=_AT, **held
            ))
        else:
            case.adapter.release_counting_claim(
                case.erased_ns, rebuilt_subjects=["still-owed"], **held
            )

    with case.store._get_driver().session(database=case.store.database) as session:
        takeover = session.begin_transaction()
        takeover.run(
            "MATCH (w:CountingConsolidationWatermark {group_id: $ns}) "
            "SET w.owner = 'run-2', w.epoch = w.epoch + 1, w.lease_expires_at = datetime($at)",
            ns=case.erased_ns, at=_AT,
        ).consume()
        thread, errors = _run(work)
        _blocked(case, "CountingConsolidationWatermark")
        takeover.commit()
        thread.join(30)

    assert not thread.is_alive()
    assert errors == []
    assert renewed == ([False] if write == "renew" else [])
    mark = _marks(case)[case.erased_ns]
    assert (mark["owner"], mark["rebuild_subjects"]) == ("run-2", ["still-owed"])
    assert mark["lease_expires_at"].iso_format().startswith("2026-07-20T00:00:00")


def test_a_debt_added_while_the_erase_waits_is_kept(neo4j_case: SimpleNamespace) -> None:
    case = neo4j_case
    _claimed_turn(case)
    _owe(case, case.erased_ns, ["still-owed"])

    with case.store._get_driver().session(database=case.store.database) as session:
        retire = session.begin_transaction()
        retire.run(
            "MATCH (w:CountingConsolidationWatermark {group_id: $ns}) "
            "SET w.rebuild_subjects = w.rebuild_subjects + 'added-late'",
            ns=case.erased_ns,
        ).consume()
        thread, errors = _run(lambda: _erase(case, "memory"))
        _blocked(case, "watermarks_reset")
        retire.commit()
        thread.join(30)

    assert not thread.is_alive()
    assert errors == []
    assert _marks(case)[case.erased_ns]["rebuild_subjects"] == ["still-owed", "added-late"]
