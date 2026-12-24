"""The graph adapter forwards every split argument to the repository."""

from __future__ import annotations

from unittest.mock import create_autospec

import pytest

from menhir.infrastructure.correlation_queries import CorrelationRepository
from menhir.infrastructure.memory_graph_adapter_merge import MergeMixin

_SPLIT: dict[str, object] = {
    "original_uuid": "o", "new_uuid": "n", "op_id": "op", "name": "Nova Quill",
    "name_embedding": [0.5], "labels": ["Entity"], "episode_uuids": ["e"],
    "moved_fact_uuids": ["f"], "moved_mention_count": 1, "audit_entry": "{}",
}
_UNDO: dict[str, object] = {
    "original_uuid": "o", "new_uuid": "n", "op_id": "op", "episode_uuids": ["e"],
    "moved_fact_uuids": ["f"], "rebound_source_keys": ["k"], "audit_entry": "{}",
}


@pytest.mark.parametrize(
    ("method", "kwargs"), [("split_entity", _SPLIT), ("undo_split_entity", _UNDO)]
)
def test_adapter_forwards_every_split_argument(method: str, kwargs: dict[str, object]) -> None:
    adapter = MergeMixin()
    correlation = create_autospec(CorrelationRepository, instance=True)
    adapter._correlation = correlation

    getattr(adapter, method)(**kwargs)

    getattr(correlation, method).assert_called_once_with(**kwargs)
