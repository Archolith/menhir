"""Benign synthetic C4 regression cases for scalar-state toggles and projections."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from menhir.services.recall_pipeline_history import _memory_admitted
from menhir.services.recall_support_pending import RecallPendingMixin

pytestmark = pytest.mark.unit


def test_scalar_state_gate_matches_feature_without_relaxing_view_receipts():
    service = SimpleNamespace(
        scalar_view_authority_enabled=False, scalar_history_enabled=False, counting_enabled=True,
        _session_scope_admitted=RecallPendingMixin._session_scope_admitted,
    )
    base = {"scope": "PERSISTENT", "namespace": "garden"}
    view = {
        **base, "is_view": True, "view_kind": "scalar_state", "view_class": "FACT",
        "view_audience": "RECALL", "view_current": True, "view_provenance_live": True,
    }
    def admitted(row):
        return _memory_admitted(service, row, include_session=False, session_id=None, namespace="garden")
    assert admitted(base) is True
    assert admitted(view) is False
    legacy_view = {**view, "view_kind": None, "is_quantstate": True}
    assert admitted(legacy_view) is False
    service.scalar_view_authority_enabled = True
    assert admitted(legacy_view) is True
    assert admitted({**legacy_view, "namespace": None}) is False
    private_view = {**legacy_view, "scope": "SESSION", "session_id": "gardening-session"}
    assert admitted(private_view) is False
    assert _memory_admitted(
        service, private_view, include_session=True, session_id="gardening-session", namespace="garden",
    ) is True
    assert admitted(view) is True
    assert admitted({**view, "memory_retired": True}) is False
    assert admitted({**view, "is_view": False, "is_quantstate": True}) is False
    assert admitted({**view, "view_kind": "scalar_history"}) is False


@pytest.mark.parametrize("native", [False, True])
def test_candidate_projection_supplies_legacy_view_discriminator(native):
    from menhir.infrastructure.memory_queries_candidate import CandidateHydrationMixin

    repo = CandidateHydrationMixin(SimpleNamespace(execute=Mock(return_value=[])))
    repo._fetch_candidate_metadata_impl(["garden-note"], native=native)
    query = repo.neo4j.execute.call_args.args[0]
    assert "coalesce(n['is_quantstate'], false) AS is_quantstate" in query
