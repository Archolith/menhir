"""S3 audit (f3r1) regression tests for domain/temporal.py: empty-string stamps and malformed counts."""

from __future__ import annotations

from menhir.domain.temporal import (
    FactTemporal,
    TemporalRole,
    derive_edge_temporal_projection,
    format_temporal_provenance,
    is_current_belief,
    matches_query,
    TemporalQuery,
    temporal_role,
)


def test_empty_expired_at_is_not_expired() -> None:
    fact = FactTemporal(valid_at="2026-01-01", created_at="2026-01-01", expired_at="")
    assert is_current_belief(fact) is True
    assert matches_query(fact, TemporalQuery.CURRENT_BELIEF) is True
    assert temporal_role(fact) is TemporalRole.CURRENT


def test_real_expired_at_still_historical() -> None:
    fact = FactTemporal(created_at="2026-01-01", expired_at="2026-02-01")
    assert is_current_belief(fact) is False
    assert temporal_role(fact) is TemporalRole.HISTORICAL


def test_format_provenance_skips_empty_stamps() -> None:
    label = format_temporal_provenance(FactTemporal(valid_at="", created_at="2026-01-07"))
    assert label.startswith("learned 2026-01-07")
    assert "happened" not in label
    assert format_temporal_provenance(FactTemporal(valid_at="", created_at="")) == "no temporal information"


def test_projection_malformed_counts_returns_empty() -> None:
    assert derive_edge_temporal_projection({"total": "x", "active": 1, "expired": 0}) == {}
    assert derive_edge_temporal_projection({"total": 2, "active": [1], "expired": 0}) == {}


def test_projection_valid_counts_unchanged() -> None:
    out = derive_edge_temporal_projection(
        {"total": 2, "active": 2, "expired": 0,
         "valid_ats": ["2026-02-01T00:00:00Z", "2026-01-01T00:00:00Z"], "invalid_ats": []}
    )
    assert out == {"valid_at": "2026-01-01T00:00:00Z"}
