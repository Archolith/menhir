"""Offline scope checks at both erasure write boundaries."""

from unittest.mock import Mock

import pytest

from menhir.infrastructure import erasure_fence as fence
from menhir.infrastructure.memory_queries import MemoryQueryRepository


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("scope", ["", "  ", " default "])
def test_default_scope_rejects_foreign_before_lock(monkeypatch, native, scope):
    store = Mock()
    store.execute_write.side_effect = lambda work: work(store)
    store.execute.return_value = [{"key": "foreign", "uuid": "target"}]
    monkeypatch.setattr(fence, "_is_falkor", lambda _: native)
    with pytest.raises(PermissionError):
        fence.seal_memory(store, "op", ["target"], caller_namespace=scope)
    store.execute.assert_called_once_with(fence._TARGET_KEYS_CYPHER, {"targets": ["target"]})
    store.fence_locks.hold.assert_not_called()


@pytest.mark.parametrize("scope,expected", [("", "default"), ("  ", "default"), (None, None)])
def test_missing_target_cleanup_scope(scope, expected):
    store = Mock()
    store.execute.return_value = []
    MemoryQueryRepository(store).delete_memory_with_scalar_cascade(
        "gone", operation_id="op", erased_uuids=["gone"], scope_namespace=scope
    )
    assert store.execute.call_count == 2
    assert store.execute.call_args.kwargs["params"].get("namespace_key") == expected


def test_blank_cascade_scope_rejects_foreign_target():
    store = Mock()
    store.execute.return_value = [{"namespace_keys": ["foreign"]}]
    with pytest.raises(PermissionError):
        MemoryQueryRepository(store).delete_memory_with_scalar_cascade(
            "target", operation_id="op", scope_namespace=""
        )
    store.execute.assert_called_once()
