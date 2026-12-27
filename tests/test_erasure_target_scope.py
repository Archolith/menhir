"""Offline scope checks at both erasure write boundaries."""

from unittest.mock import Mock

import pytest

from menhir.infrastructure import erasure_fence as fence
from menhir.infrastructure.erasure_attempt_guard import ErasureTargetMovedError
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
    store.execute.side_effect = lambda *args, **kwargs: []
    MemoryQueryRepository(store).delete_memory_with_scalar_cascade(
        "gone", operation_id="op", erased_uuids=["gone"], scope_namespace=scope
    )
    # The first statement is the preflight; every one after it must honour the caller scope.
    later = [(call.args[0], call.kwargs["params"]) for call in store.execute.call_args_list[1:]]
    assert later, "the absent-target path must issue at least one statement after the preflight"
    for statement, params in later:
        if scope is None:
            continue
        if "namespace_key" in params:
            assert params["namespace_key"] == expected
        if "$namespace_key" in statement:
            assert params["namespace_key"] == expected
    for statement, _ in later:
        if expected is None:
            assert "END = $namespace_key" not in statement
        else:
            assert "END = $namespace_key" in statement
    assert any(
        "rc.raw_capture_for" in statement and "StaleAnchorVerification" not in statement
        for statement, _ in later
    )


def test_blank_cascade_scope_rejects_foreign_target():
    store = Mock()
    store.execute.return_value = [{"namespace_keys": ["foreign"]}]
    with pytest.raises(PermissionError):
        MemoryQueryRepository(store).delete_memory_with_scalar_cascade(
            "target", operation_id="op", scope_namespace=""
        )
    store.execute.assert_called_once()


def _missed_delete_store(second_read):
    """The target resolves to ``team``, the delete matches nothing, then the re-read answers."""
    reads = [["team"], second_read]
    store = Mock()
    store.execute.side_effect = lambda query, *args, **kwargs: (
        [{"namespace_keys": reads.pop(0)}] if "AS namespace_keys" in query else []
    )
    return store


@pytest.mark.parametrize("second_read", [["elsewhere"], ["team"], ["team", "elsewhere"]])
def test_a_missed_delete_of_a_live_target_is_an_error(second_read):
    store = _missed_delete_store(second_read)
    with pytest.raises(ErasureTargetMovedError):
        MemoryQueryRepository(store).delete_memory_with_scalar_cascade("target", operation_id="op")
    assert store.execute.call_count == 3  # read, delete, read: nothing is cleaned or retried here


def test_a_missed_delete_of_a_gone_target_cleans_its_leftovers_in_scope():
    store = _missed_delete_store([])
    result = MemoryQueryRepository(store).delete_memory_with_scalar_cascade(
        "target", operation_id="op", scope_namespace="team"
    )
    assert result["touched"] is False
    cleanup = [call for call in store.execute.call_args_list[3:]
               if "rc.raw_capture_for" in call.args[0]]
    assert cleanup
    assert all(call.kwargs["params"]["namespace_key"] == "team" for call in cleanup)
