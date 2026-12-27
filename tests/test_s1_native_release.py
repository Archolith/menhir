"""Check release ordering and failure isolation across native namespace keys."""

from unittest.mock import Mock, patch

import pytest

from menhir.infrastructure import erasure_fence as ef
from menhir.infrastructure import erasure_fence_attempts as attempts
from menhir.infrastructure.cypher_dialect import FALKOR

pytestmark = pytest.mark.unit


def test_release_retry_after_second_key_interruption():
    repo = Mock()
    repo.execute.side_effect = RuntimeError("interrupt")
    with pytest.raises(RuntimeError, match="interrupt"):
        ef._release_memory_body(repo, "op", native=True, keys=["b", "a"])
    # ONE statement writes both keys, sorted and bound as items: a write error leaves both.
    assert [c.args[1]["items"] for c in repo.execute.call_args_list] == [
        [{"key": "a"}, {"key": "b"}]
    ]
    for call in repo.execute.call_args_list:
        stmt = call.args[0]
        assert "m.namespace_key = f.namespace_key" in stmt
        assert "m.released_epoch = f.erasure_epoch" in stmt
        assert "m.sealed_epoch IS NOT NULL" in stmt
        assert "m.cascade_done = true" in stmt
        assert "WHERE $op_id IN coalesce(f.erasing_ops, [])" in stmt
    repo.execute.side_effect = [[{"key": "b", "epoch": 14}]]
    assert ef._release_memory_body(repo, "op", native=True, keys=["a", "b"]) == ["b"]


def test_release_memory_body_native_single_key():
    """One atomic statement for every key: removes op, updates primary markers, single call."""
    tx = Mock()
    tx.execute.return_value = [{"key": "ns", "epoch": 8}]

    result = ef._release_memory_body(tx, "op", native=True, keys=["ns"])

    assert result == ["ns"]
    # Exactly one execute call — the atomic statement, no second transaction.
    assert tx.execute.call_count == 1
    query, params = tx.execute.call_args[0]
    assert params["items"] == [{"key": "ns"}]
    assert params["op_id"] == "op"
    # Primary-marker-only update: sealed_epoch IS NOT NULL filter.
    assert "m.sealed_epoch IS NOT NULL" in query
    assert "released_epoch" in query
    assert "cascade_done" in query
    # Removes op from erasing_ops on the fence.
    assert "erasing_ops" in query


def test_release_memory_body_native_empty_response():
    """Empty response yields [] with no follow-up calls."""
    tx = Mock()
    tx.execute.return_value = []

    result = ef._release_memory_body(tx, "op", native=True, keys=["ns"])

    assert result == []
    assert tx.execute.call_count == 1


# ---------------------------------------------------------------------------
# release_orphaned_erasing_ops
# ---------------------------------------------------------------------------

def test_release_orphaned_absent_markerless_op_held():
    """Absent journal row with no markers is held, not released."""
    repo = Mock()
    journal = Mock()
    journal.get.return_value = None
    repo.execute.side_effect = [
        [{"op": "op"}],            # distinct erasing ops from fences
        [{"markers": 0, "age_s": None}],  # marker age query: no markers
    ]

    with patch("menhir.infrastructure.erasure_fence._is_falkor", return_value=False):
        with patch("menhir.infrastructure.erasure_fence.release_memory") as mock_release:
            result = ef.release_orphaned_erasing_ops(repo, journal, absent_grace_s=0)

    assert result == []
    mock_release.assert_not_called()


# ---------------------------------------------------------------------------
# Native statement text: the fakes elsewhere do not evaluate these clauses
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("build", [attempts._take_write_cypher, attempts._release_attempt_cypher])
def test_native_attempt_writes_require_every_item_to_pass(build):
    stmt = build(FALKOR)

    guard = stmt.index("WHERE size(passed) = size($items) AND passed_keys = size($items)")
    assert guard < stmt.index("f.erasing_ops = [" if build is attempts._release_attempt_cypher
                              else "f.erasing_ops = CASE")


def test_native_attempt_release_keeps_a_fence_without_a_primary_marker():
    stmt = attempts._release_attempt_cypher(FALKOR)

    assert "OPTIONAL MATCH (m:ErasureMarker {op_id: $op_id})" in stmt
    assert "SET m.released_epoch = f.erasure_epoch, m.cascade_done = true" in stmt
