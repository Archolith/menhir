"""Pure refusal checks for the namespace rebuild erase (#469)."""

import pytest

from menhir.infrastructure.namespace_rebuild_erase import (
    BUMP_EPOCH_CYPHER,
    EDGE_CYPHER,
    ENTITY_CYPHER,
    FENCE_LOCK_CYPHER,
    LOCK_AND_READ_CYPHER,
    RESET_CYPHER,
    UNPLANNED_CYPHER,
    UNKNOWN_CYPHER,
    erase_namespace_for_rebuild,
    erase_refusal,
)

Q_UUID = "q1"
NS = "ns"


def _ok_row(q=Q_UUID, **overrides):
    row = {
        "q": q,
        "planned_twin": "t1",
        "found": True,
        "key": NS,
        "state": "READY",
        "twin_uuid": "t1",
        "not_erased": True,
        "no_marker": True,
        "twin_no_marker": True,
        "twin_found": True,
        "twin_owner": q,
        "twin_key": NS,
        "anchored_turns": 0,
        "anchored_views": 0,
        "anchored_assertions": 0,
    }
    row.update(overrides)
    return row


def _planned(q=Q_UUID, twin="t1"):
    return [(q, twin)]


class _FakeTx:
    """Offline tx: one shared unknown/kept entity is reported for both twins t1 and t2."""

    def execute(self, query, params):
        if query is FENCE_LOCK_CYPHER:
            return [{"erasing_ops": 0, "epoch": 0}]
        if query is LOCK_AND_READ_CYPHER:
            return [_ok_row("q1"), _ok_row("q2", planned_twin="t2", twin_uuid="t2")]
        if query is UNPLANNED_CYPHER:
            return [{"n": 0}]
        if query is UNKNOWN_CYPHER:
            shared = params.get("node_uuid") in ("t1", "t2")
            return [
                {
                    "unknown_n": 1 if shared else 0,
                    "unknown_uuids": ["shared-unknown"] if shared else [],
                }
            ]
        if query is BUMP_EPOCH_CYPHER:
            return [{"epoch": 1}]
        if query is EDGE_CYPHER:
            return [{"dead_uuids": [], "live_n": 0, "conflicts_deleted": 0}]
        if query is ENTITY_CYPHER:
            shared = params.get("node_uuid") in ("t1", "t2")
            return [
                {
                    "unknown_n": 0,
                    "entities_deleted_uuids": [],
                    "entities_flagged_uuids": ["shared-kept"] if shared else [],
                    "shared_n": 1 if shared else 0,
                }
            ]
        if query is RESET_CYPHER:
            return [{"reset": len(params["planned"])}]
        raise AssertionError(f"unexpected query: {query!r}")


class _FakeNeo4j:
    def execute_write(self, work):
        return work(_FakeTx())
def test_all_good() -> None:
    assert (
        erase_refusal([_ok_row()], _planned(), namespace_key=NS, erasing_ops=0, unplanned_twins=0)
        is None
    )


def test_erasing_ops_precedes_unplanned() -> None:
    assert (
        erase_refusal(
            [_ok_row()], _planned(), namespace_key=NS, erasing_ops=1, unplanned_twins=3
        )
        == "erasing_ops"
    )


def test_unplanned_twins_precedes_per_row() -> None:
    assert (
        erase_refusal(
            [_ok_row(state="PENDING")], _planned(), namespace_key=NS, erasing_ops=0, unplanned_twins=2
        )
        == "unplanned_twins:2"
    )


def test_empty_plan() -> None:
    assert erase_refusal([], [], namespace_key=NS, erasing_ops=0, unplanned_twins=0) == "empty_plan"


def test_duplicate_queue() -> None:
    assert (
        erase_refusal(
            [_ok_row(), _ok_row()],
            [(Q_UUID, "t1"), (Q_UUID, "t2")],
            namespace_key=NS,
            erasing_ops=0,
            unplanned_twins=0,
        )
        == "duplicate_queue"
    )


def test_duplicate_twin() -> None:
    assert (
        erase_refusal(
            [_ok_row(), _ok_row()],
            [("q1", "t1"), ("q2", "t1")],
            namespace_key=NS,
            erasing_ops=0,
            unplanned_twins=0,
        )
        == "duplicate_twin"
    )


def test_queue_node_missing_absent_row() -> None:
    assert (
        erase_refusal([], [("qgone", "t1")], namespace_key=NS, erasing_ops=0, unplanned_twins=0)
        == "queue_node_missing:qgone"
    )


def test_queue_node_missing_found_false() -> None:
    assert (
        erase_refusal([_ok_row(found=False)], _planned(), namespace_key=NS, erasing_ops=0, unplanned_twins=0)
        == "queue_node_missing:q1"
    )


def test_namespace_mismatch() -> None:
    assert (
        erase_refusal([_ok_row(key="other")], _planned(), namespace_key=NS, erasing_ops=0, unplanned_twins=0)
        == "namespace_mismatch:q1"
    )


def test_erased() -> None:
    assert (
        erase_refusal([_ok_row(not_erased=False)], _planned(), namespace_key=NS, erasing_ops=0, unplanned_twins=0)
        == "erased:q1"
    )


@pytest.mark.parametrize("overrides", [{"no_marker": False}, {"twin_no_marker": False}])
def test_erasure_marker(overrides) -> None:
    assert (
        erase_refusal([_ok_row(**overrides)], _planned(), namespace_key=NS, erasing_ops=0, unplanned_twins=0)
        == "erasure_marker:q1"
    )


@pytest.mark.parametrize("state", ["PENDING", "ENRICHING", "FAILED", None])
def test_not_ready(state) -> None:
    assert (
        erase_refusal([_ok_row(state=state)], _planned(), namespace_key=NS, erasing_ops=0, unplanned_twins=0)
        == "not_ready:q1"
    )


def test_twin_changed() -> None:
    assert (
        erase_refusal([_ok_row(twin_uuid="t9")], _planned(), namespace_key=NS, erasing_ops=0, unplanned_twins=0)
        == "twin_changed:q1"
    )


def test_twin_missing() -> None:
    assert (
        erase_refusal([_ok_row(twin_found=False)], _planned(), namespace_key=NS, erasing_ops=0, unplanned_twins=0)
        == "twin_missing:q1"
    )


def test_twin_owner_mismatch() -> None:
    assert (
        erase_refusal([_ok_row(twin_owner="someone-else")], _planned(), namespace_key=NS, erasing_ops=0, unplanned_twins=0)
        == "twin_owner_mismatch:q1"
    )


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"anchored_turns": 1}, "twin_anchored_turns"),
        ({"anchored_views": 2}, "twin_anchored_views"),
        ({"anchored_assertions": 1}, "twin_anchored_assertions"),
    ],
)
def test_twin_anchored(overrides, reason) -> None:
    assert (
        erase_refusal([_ok_row(**overrides)], _planned(), namespace_key=NS, erasing_ops=0, unplanned_twins=0)
        == f"{reason}:q1"
    )


def test_first_failing_row_in_plan_order() -> None:
    rows = [_ok_row("q1"), _ok_row("q2", state="PENDING"), _ok_row("q3", not_erased=False)]
    plan = [("q1", "t1"), ("q2", "t2"), ("q3", "t3")]
    assert erase_refusal(rows, plan, namespace_key=NS, erasing_ops=0, unplanned_twins=0) == "not_ready:q2"


def test_legacy_null_seq_unplanned_twin_refused() -> None:
    """Legacy twins have NULL publish_seq but still carry their queue owner."""
    assert "t.menhir_memory_uuid IS NOT NULL" in UNPLANNED_CYPHER
    assert (
        erase_refusal([_ok_row()], _planned(), namespace_key=NS, erasing_ops=0, unplanned_twins=1)
        == "unplanned_twins:1"
    )


def test_seq_only_unplanned_twin_refused() -> None:
    """A twin with a publish seq but no queue owner is still counted as unplanned."""
    assert (
        "(t.menhir_memory_uuid IS NOT NULL OR t.ingest_graphiti_publish_seq IS NOT NULL)"
        in UNPLANNED_CYPHER
    )
    assert (
        erase_refusal([_ok_row()], _planned(), namespace_key=NS, erasing_ops=0, unplanned_twins=1)
        == "unplanned_twins:1"
    )


@pytest.mark.parametrize("twin_key", ["other", "other-ns", "default", ""])
def test_foreign_namespace_twin_refused(twin_key) -> None:
    assert (
        erase_refusal(
            [_ok_row(twin_key=twin_key)], _planned(), namespace_key=NS, erasing_ops=0, unplanned_twins=0
        )
        == "twin_namespace_mismatch:q1"
    )


@pytest.mark.parametrize("twin_key", ["", None, "default"])
def test_default_spelling_twin_matches_default_namespace(twin_key) -> None:
    row = _ok_row(key="default", twin_key=twin_key)
    assert (
        erase_refusal([row], _planned(), namespace_key="default", erasing_ops=0, unplanned_twins=0)
        is None
    )


def test_entity_shared_by_two_sources_counted_once() -> None:
    res = erase_namespace_for_rebuild(
        _FakeNeo4j(), NS, [("q1", "t1"), ("q2", "t2")], run_id="run-1", max_unknown=10
    )
    assert res.unknown == 1
    assert res.entities_kept == 1


def test_falkor_is_refused_before_any_graph_access(tmp_path, monkeypatch):
    """#1215: the erase is Neo4j only; on FalkorDB it refuses before reading or writing."""
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.namespace_rebuild_erase import (
        EraseRefused,
        erase_namespace_for_rebuild,
    )

    repo = FalkorLiteRepository(path=tmp_path / "graph.rdb")

    def no_graph(*_args, **_kwargs):
        raise AssertionError("the refusal must come before any graph access")

    monkeypatch.setattr(FalkorLiteRepository, "execute", no_graph)
    monkeypatch.setattr(FalkorLiteRepository, "execute_write", no_graph)
    with pytest.raises(EraseRefused) as exc:
        erase_namespace_for_rebuild(repo, NS, [(Q_UUID, "t1")], run_id="run-1")
    assert exc.value.reason == "requires_neo4j"
    assert not (tmp_path / "graph.rdb").exists()
