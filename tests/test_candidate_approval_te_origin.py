"""B5 (S2): approval evidence ``:TurnEvidence`` is never re-perceived by the scalar/counting lanes."""

from __future__ import annotations

from menhir.infrastructure import candidate_write_repository as cwr
from menhir.infrastructure.falkor_backend import turn_evidence as falkor_te
from menhir.infrastructure.turn_evidence_repository_core import (
    _cursor_batch_query,
    _cursor_dirty_query,
)

_GUARD = "coalesce(t.origin, '') <> 'candidate_approval'"


def test_neo4j_batch_and_dirty_queries_skip_approval_evidence() -> None:
    assert _GUARD in _cursor_batch_query("ScalarWatermark")
    assert _GUARD in _cursor_dirty_query("ScalarWatermark")
    assert _GUARD in _cursor_batch_query("ScalarWatermark", scalar_gated=True)


def test_falkor_batch_and_dirty_queries_skip_approval_evidence() -> None:
    assert _GUARD in falkor_te._falkor_cursor_batch_query("ScalarWatermark")
    assert _GUARD in falkor_te._falkor_cursor_dirty_query("ScalarWatermark")


def test_the_approval_write_stamps_the_origin() -> None:
    source = open(cwr.__file__, encoding="utf-8").read()
    assert "te.origin = 'candidate_approval'" in source
