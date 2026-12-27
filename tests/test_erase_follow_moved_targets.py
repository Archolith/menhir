"""Finishing a namespace-limited erase by name follows only its own moved targets (#1324)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_attempt_guard import ErasureTargetMovedError
from menhir.infrastructure.erasure_fence import SealResult
from menhir.services import saga_operator
from menhir.services.erasure_request import EraseName
from tests.test_erasure_coordinator import FakeAdapter, _coordinator
from tests.test_erasure_graph_step_record import _fence


class _Adapter(FakeAdapter):
    """Two targets with a namespace each, and the real cascade's namespace guard."""

    def __init__(self, where: dict[str, str]) -> None:
        super().__init__()
        self.where = where
        self.deletes: list[tuple[str, str | None, str | None]] = []
        self.scrubs: list[str | None] = []

    def erase_target_namespace_keys(self, node_uuid: str) -> list[str]:
        return [self.where[node_uuid]] if node_uuid in self.where else []

    def delete_memory_detailed(
        self, node_uuid: str, *, scope_namespace: str | None = None, **_kwargs: object
    ) -> dict[str, Any]:
        found = self.where.get(node_uuid)
        if scope_namespace and found and found != scope_namespace:
            raise PermissionError("outside the scope")
        self.deletes.append((node_uuid, found, scope_namespace))
        self.where.pop(node_uuid, None)
        return {"touched": found is not None}

    def scrub_merge_audit_before_erase(
        self, *_args: object, namespace: str | None = None, **_kwargs: object
    ) -> dict[str, Any]:
        self.scrubs.append(namespace)
        return {"merge_audits_unscrubbed": 1}


def _rig(tmp_path: Any, where: dict[str, str]) -> Any:
    """An erase of M limited to ``a``, with T as its other target, stopped after its seal of ``a``."""
    adapter = _Adapter(where)
    fence = _fence(adapter)
    fence.sealed_closure_uuids.return_value = {"M", "T"}
    fence.sealed_namespace_keys.return_value = {"a"}
    fence.seal_memory.return_value = SealResult(namespace_keys=["a", "b"], sealed_epoch=2)
    coord = _coordinator(tmp_path, adapter)
    request = {
        "targets": ["M", "T"], "fence_uuids": [], "namespace": None, "caller_namespace": "a",
        "namespace_keys": ["a"], "twin_missing": False,
    }
    coord.journal.prepare(
        operation_kind="EXPLICIT_ERASURE", target_uuid="M", op_id="op",
        request_json=json.dumps(request),
    )
    coord.subjects.record_subjects("op", [("NODE_UUID", "M"), ("NODE_UUID", "T")])
    return coord, adapter, fence


def _replay(coord: Any, named: EraseName | None) -> str:
    return coord.replay_prepared_row(
        coord.journal.get("op"), owner_token=oo.process_owner_token(), named=named
    )[0]


@pytest.mark.parametrize(
    "where,deletes",
    [
        ({"M": "a", "T": "b"}, [("M", "a", "a"), ("T", "b", "b")]),
        ({"T": "b"}, [("M", None, "a"), ("T", "b", "b")]),
        ({"M": "b"}, [("M", "b", "b"), ("T", None, "a")]),
        ({"M": "b", "T": "c"}, [("M", "b", "b"), ("T", "c", "c")]),
    ],
    ids=["other-moved", "named-gone", "other-gone", "two-places"],
)
def test_each_target_is_limited_to_one_namespace(tmp_path, where, deletes) -> None:
    coord, adapter, fence = _rig(tmp_path, dict(where))

    assert _replay(coord, EraseName(memory="M")) == "REPLAYED"

    assert adapter.deletes == deletes
    followed = sorted(set(where.values()) - {"a"})
    assert adapter.scrubs == ["a", *followed]
    recorded = {
        uuid: call.args[2] for call in fence.record_memory_keys.call_args_list for uuid in call.args[1]
    }
    assert recorded == {uuid: scope for uuid, _found, scope in deletes}
    assert fence.seal_memory.call_args.kwargs["caller_namespace"] is None


def test_nothing_is_followed_without_the_name(tmp_path) -> None:
    coord, adapter, fence = _rig(tmp_path, {"M": "a", "T": "b"})
    fence.seal_memory.side_effect = PermissionError("outside")

    with pytest.raises(PermissionError):
        _replay(coord, None)

    assert adapter.deletes == []
    assert fence.seal_memory.call_args.kwargs["caller_namespace"] == "a"


def test_a_target_that_moves_on_to_a_third_namespace_is_refused(tmp_path) -> None:
    coord, adapter, fence = _rig(tmp_path, {"M": "a", "T": "b"})

    def seal(*_args: object, **_kwargs: object) -> SealResult:
        adapter.where["T"] = "c"
        return SealResult(namespace_keys=["a", "b"], sealed_epoch=2)

    fence.seal_memory.side_effect = seal
    with pytest.raises(PermissionError):
        _replay(coord, EraseName(memory="M"))
    assert adapter.where == {"T": "c"}


def _finish(coord: Any, **options: Any) -> dict[str, Any]:
    return saga_operator.complete_erasure(
        coord.journal, {"EXPLICIT_ERASURE": coord}, "op", by="alice", **options
    )


def _quarantine(coord: Any) -> None:
    owner = coord.journal.get("op")["owner_token"]
    coord.journal.mark_needs_review("op", owner_token=owner, observed_error="x")


def test_the_dry_run_lists_what_moved_where(tmp_path) -> None:
    coord, adapter, _ = _rig(tmp_path, {"M": "a", "T": "b"})
    _quarantine(coord)

    warning = _finish(coord, memory="M")["warning"]

    assert "T in b" in warning and "M in" not in warning
    assert adapter.deletes == []


def test_a_failed_check_of_what_moved_is_a_refusal(tmp_path) -> None:
    coord, adapter, _ = _rig(tmp_path, {"M": "a", "T": "b"})
    _quarantine(coord)

    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("secret text")

    coord.named_memory_reach = broken
    result = _finish(coord, memory="M")

    assert result["refused"] and "RuntimeError" in result["reason"]
    assert "secret text" not in str(result)
    assert adapter.deletes == []


@pytest.mark.parametrize("error", [PermissionError, ErasureTargetMovedError])
@pytest.mark.parametrize("scope", ["a", None])
def test_the_notice_names_the_operator_only_when_retries_cannot_finish(
    tmp_path, error, scope
) -> None:
    coord, _, fence = _rig(tmp_path, {})
    fence.lists_op.return_value = True
    request = json.loads(coord.journal.get("op")["request_json"])
    coord.journal.prepare(
        operation_kind="EXPLICIT_ERASURE", target_uuid="N", op_id="op-2",
        request_json=json.dumps({**request, "targets": ["N"], "caller_namespace": scope}),
    )
    exc = error("stopped")
    coord._note_unfinished(fence, "op-2", exc)

    needs_operator = "complete-erasure op-2 --by NAME --memory N" in exc.erasure_notice
    assert needs_operator is (scope is not None)
    assert ("automatically" in exc.erasure_notice) is (scope is None)
