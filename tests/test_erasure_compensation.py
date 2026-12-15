"""A pending twin must stay retryable until the coordinator confirms erasure."""

from unittest.mock import Mock

import pytest

from menhir.services.erasure_compensation import (
    compensate_erased_enrichment,
    sweep_erased_twin_compensations,
)
from menhir.services.erasure_coordinator import (
    ERASED,
    ERASED_INCOMPLETE,
    GRAPH_ALREADY_ABSENT,
    NOTHING_TO_ERASE,
    PREPARE_FAILED,
    RESIDUAL_CONTENT,
)

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize(
    "reason",
    [ERASED_INCOMPLETE, PREPARE_FAILED, RESIDUAL_CONTENT, NOTHING_TO_ERASE, "unknown", None],
)
def test_failed_compensation_keeps_pending(reason: str | None) -> None:
    adapter = Mock()
    coordinator = Mock()
    coordinator.erase_memory.return_value = {"reason": reason} if reason else {}

    result = compensate_erased_enrichment(
        adapter, "queue", "twin", coordinator_factory=lambda _: coordinator
    )

    assert result.get("error")
    assert not result.get("erased")
    adapter.clear_erasure_compensation.assert_not_called()


@pytest.mark.parametrize("success", [ERASED, GRAPH_ALREADY_ABSENT])
def test_pending_sweep_clears_only_after_success(success: str) -> None:
    adapter = Mock()
    adapter.list_erased_twin_compensations.return_value = [{"uuid": "queue"}]
    adapter.list_unlinked_erased_queue_nodes.return_value = []
    coordinator = Mock()
    coordinator.erase_memory.side_effect = [
        {"reason": ERASED_INCOMPLETE},
        {"reason": success},
    ]
    factory = Mock(return_value=coordinator)

    first = sweep_erased_twin_compensations(adapter, coordinator_factory=factory)
    assert first["errors"] == 1 and first["retried"] == 0
    adapter.clear_erasure_compensation.assert_not_called()

    second = sweep_erased_twin_compensations(adapter, coordinator_factory=factory)
    assert second["errors"] == 0 and second["retried"] == 1
    adapter.clear_erasure_compensation.assert_called_once_with("queue")


def test_backstop_does_not_mark_failed_twin_checked() -> None:
    adapter = Mock()
    adapter.list_erased_twin_compensations.return_value = []
    adapter.list_unlinked_erased_queue_nodes.return_value = ["queue"]
    adapter.find_unlinked_erased_twin.return_value = {"match": "twin"}
    coordinator = Mock()
    coordinator.erase_memory.return_value = {"reason": ERASED_INCOMPLETE}

    counts = sweep_erased_twin_compensations(
        adapter, coordinator_factory=lambda _: coordinator
    )

    assert counts["errors"] == 1 and counts["compensated"] == 0
    adapter.clear_erasure_compensation.assert_not_called()
    adapter.mark_compensation_checked.assert_not_called()
