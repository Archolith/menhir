"""Exercise the graph/sidecar handoff without a live graph."""

import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

from menhir.infrastructure.erasure_fence import ErasureFenceRepository
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.services.erasure_coordinator import ErasureCoordinator

pytestmark = pytest.mark.unit


def _preflight_then_empty(keys):
    """A store side effect: the first statement reports *keys*, a cascade on them matches once,
    and every later statement returns no rows."""
    remaining = [[{"namespace_keys": keys}], *([[{"memory_touched": 1}]] if keys else [])]

    def answer(*args, **kwargs):
        return remaining.pop(0) if remaining else []

    return answer


@pytest.mark.parametrize("keys,scope", [([], None), ([], "team"), (["team"], "team")])
def test_cascade_checkpoints_in_the_mutating_statement(keys, scope):
    store = Mock()
    store.execute.side_effect = _preflight_then_empty(keys)
    MemoryQueryRepository(store).delete_memory_with_scalar_cascade(
        "source", operation_id="scalar", receipt_op="journal", scope_namespace=scope
    )
    if keys:
        assert store.execute.call_count == 2
        statement = store.execute.call_args.args[0]
        params = store.execute.call_args.kwargs["params"]
    else:
        edge_calls = [
            call for call in store.execute.call_args_list
            if "holders" in call.args[0]
            and "edges_deleted_uuids" in call.args[0]
            and "OPTIONAL MATCH (:Entity)-[fe:RELATES_TO]" in call.args[0]
        ]
        assert len(edge_calls) == 1
        statement = edge_calls[0].args[0]
        params = edge_calls[0].kwargs["params"]
    assert params["receipt_op"] == "journal"
    assert params["node_uuid"] == "source"
    assert "ErasurePurgeReceipt" in statement
    assert "edges_deleted_uuids" in statement and "edges_flagged_uuids" in statement
    assert ("entities_deleted_uuids" if keys else "holders") in statement
    if not keys:
        raw_calls = [
            call for call in store.execute.call_args_list
            if "rc.raw_capture_for" in call.args[0]
            and "StaleAnchorVerification" not in call.args[0]
        ]
        assert raw_calls
        assert "ErasurePurgeReceipt" in raw_calls[0].args[0]
        assert raw_calls[0].kwargs["params"]["receipt_op"] == "journal"


def test_merge_audit_cas_captures_absorbed_id_in_same_statement():
    source, absorbed, survivor = (str(uuid4()) for _ in range(3))
    entry = json.dumps({"absorbed_uuid": absorbed, "source": source})
    store = Mock()
    store.execute.side_effect = [[{"uuid": survivor, "merge_audit": [entry]}], [{"updated": 1}]]
    out = MemoryQueryRepository(store).scrub_merge_audit_for_episodes([source], receipt_op="journal")
    assert out["merge_absorbed_uuids"] == [absorbed]
    statement = store.execute.call_args.args[0]
    params = store.execute.call_args.kwargs["params"]
    assert "ErasurePurgeReceipt" in statement and "WHERE s.merge_audit = $old" in statement
    assert params["receipt_op"] == "journal" and params["absorbed"] == [absorbed]


def test_failed_inventory_commit_leaves_graph_receipt_replayable():
    store = Mock()
    store.execute.return_value = [{"deleted": ["a", "a"], "flagged": ["b", "a"]}]
    fence = ErasureFenceRepository(store)
    coord = Mock()
    coord.subjects.record_subjects.side_effect = OSError("disk full")
    with pytest.raises(OSError, match="disk full"):
        ErasureCoordinator._checkpoint_graph_receipt(coord, fence, "op")
    assert store.execute.call_count == 1
    coord.subjects.record_subjects.assert_called_once_with(
        "op", [("DERIVED_UUID", "a"), ("FLAGGED_UUID", "b")]
    )
    coord.subjects.record_subjects.side_effect = None
    ErasureCoordinator._checkpoint_graph_receipt(coord, fence, "op")
    assert store.execute.call_count == 3
    assert "DELETE" in store.execute.call_args.args[0]
    assert store.execute.call_args.kwargs["params"] == {"op_id": "op"}
