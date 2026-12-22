"""Scalar authority heading for history verdicts never prints "= None"."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from menhir.domain.recall import (
    RecallResult,
    ScalarAuthorityContributor,
    ScalarAuthorityVerdict,
)
from menhir.services.context_builder import ContextBuilderService


def _contributor(n: int) -> ScalarAuthorityContributor:
    return ScalarAuthorityContributor(
        assertion_id=f"a{n}", relation="HISTORY_ENTRY", operation="delta", value=n,
        stated_span=f"{n} postcards", valid_at="2023-08-11T00:00:00+00:00",
        evidence_tier="user", episode_uuid=f"ep{n}",
    )


def _verdict(**overrides) -> ScalarAuthorityVerdict:
    base = {
        "kind": "history", "status": "advisory", "subject_uuid": "ent-p",
        "attribute": "postcard_count", "scope": "", "value_kind": "count",
        "unit": "postcards", "value": None, "valid_at": "2023-11-30T00:00:00+00:00",
        "view_uuid": "hv-1", "has_foundation": False,
        "contributors": (_contributor(1), _contributor(2)), "contributors_total": 2,
    }
    base.update(overrides)
    return ScalarAuthorityVerdict(**base)


async def _context(verdict: ScalarAuthorityVerdict) -> str:
    result = RecallResult(
        query="q", preset="knowledge", results=[], candidates_evaluated=0, nodes_touched=0,
        authority_layer=(verdict,),
    )
    recall = AsyncMock()
    recall.recall = AsyncMock(return_value=result)
    built = await ContextBuilderService(recall_service=recall).build_context("q", max_tokens=2000)
    return built.context


@pytest.mark.unit
@pytest.mark.asyncio
async def test_history_verdict_heading_uses_entry_count() -> None:
    text = await _context(_verdict())
    assert (
        "[Scalar authority: ADVISORY] postcard_count history, 2 entries "
        "(history, unit postcards, valid 2023-11-30T00:00:00+00:00)"
    ) in text
    assert "= None" not in text
    assert "HISTORY_ENTRY: 1 postcards" in text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_history_verdict_count_falls_back_to_contributors() -> None:
    text = await _context(
        _verdict(contributors=(_contributor(1),), contributors_total=0, valid_at=None))
    assert "[Scalar authority: ADVISORY] postcard_count history, 1 entries (history, unit postcards)" in text
    assert "= None" not in text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_current_verdict_heading_unchanged_without_unit_or_scope() -> None:
    text = await _context(_verdict(
        kind="current", status="leads", value=37, unit="", has_foundation=True,
        contributors=(), contributors_total=0,
    ))
    assert (
        "[Scalar authority: LEADS] postcard_count = 37 "
        "(current, valid 2023-11-30T00:00:00+00:00)"
    ) in text


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(("total", "message"), [(None, "verified total unavailable"), (2, "2 verified total")])
async def test_synthetic_verdict_shows_verified_rows_without_a_fake_continue_cursor(total, message) -> None:
    text = await _context(_verdict(
        kind="as_of", value=1, view_uuid=None, contributors=(_contributor(1),),
        contributors_total=total, contributors_truncated=True, next_offset=None,
    ))
    assert "HISTORY_ENTRY: 1 postcards" in text
    assert f"provenance truncated: {message}" in text
    assert "continue at offset" not in text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_non_history_none_value_and_scope_and_retired_source_rendering() -> None:
    from menhir.domain.recall import SourceMemory

    verdict = _verdict(
        kind="expired", status="advisory", value=None, scope="production",
        contributors=(), contributors_total=0,
    )
    retired_src = SourceMemory(
        uuid="ep-ret", content="old note", reference_time="2026-01-01T00:00:00Z",
        cosine=0.8, source="claude-code", rank=1, retired=True,
    )
    active_src = SourceMemory(
        uuid="ep-act", content="live note", reference_time="2026-01-02T00:00:00Z",
        cosine=0.9, source="claude-code", rank=2, retired=False,
    )
    result = RecallResult(
        query="q", preset="knowledge", results=[], candidates_evaluated=0, nodes_touched=0,
        authority_layer=(verdict,), source_memories=(retired_src, active_src),
    )
    recall = AsyncMock()
    recall.recall = AsyncMock(return_value=result)
    built = await ContextBuilderService(recall_service=recall).build_context("q", max_tokens=2000)

    assert "= None" not in built.context
    assert (
        "[Scalar authority: ADVISORY] postcard_count = unknown "
        "(expired, unit postcards, scope production, valid 2023-11-30T00:00:00+00:00)"
    ) in built.context
    assert "2026-01-01T00:00:00Z [retired] | old note" in built.context
    assert "2026-01-02T00:00:00Z | live note" in built.context


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("unit", ["kg", "lb"])
async def test_scalar_heading_distinguishes_units(unit: str) -> None:
    text = await _context(_verdict(
        kind="current", attribute="weight", value=5, unit=unit, valid_at=None,
        contributors=(), contributors_total=0,
    ))
    assert f"weight = 5 (current, unit {unit})" in text


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [None, 2])
async def test_missing_lower_bound_stays_unknown(uncertain: int | None) -> None:
    text = await _context(_verdict(
        kind="current", value=None, lower_bound=True, count_uncertain=uncertain,
        contributors=(), contributors_total=0,
    ))
    assert "postcard_count = unknown (current, unit postcards," in text
    assert "at least" not in text
    assert "None" not in text


@pytest.mark.unit
def test_context_rest_endpoint_returns_estimation_mode_and_memory_ids() -> None:
    from types import SimpleNamespace
    from unittest.mock import patch

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from menhir.api import routes as api_routes

    backend = SimpleNamespace(
        build_context=AsyncMock(return_value={
            "query": "q",
            "context": "packed",
            "token_estimate": 42,
            "estimation_mode": "tokenizer",
            "memory_count": 2,
            "memory_ids": ["m1", "m2"],
            "truncated": False,
            "preset": "knowledge",
        })
    )
    app = FastAPI()
    app.include_router(api_routes.router)
    with patch("menhir.api.routes_bootstrap._get_backend", return_value=backend):
        resp = TestClient(app).post("/api/context", json={"query": "q"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["estimation_mode"] == "tokenizer"
    assert body["memory_ids"] == ["m1", "m2"]
