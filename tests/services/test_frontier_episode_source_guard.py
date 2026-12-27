"""Frontier episode-source guard: provenance rows with no external anchor must not
manufacture test/file anchors, and EvidenceOracle must grade the resulting kinds.

Drives RecallFrontierMixin._attach_frontier_metadata directly with a stub graph adapter
whose fetch_candidate_provenance returns canned provenance rows, mirroring the harness in
tests/test_recall_service.py (_two_cands / candidate_provenance_rows).
"""

from __future__ import annotations

import pytest

from menhir.domain.artifact_role import ContentRole, derive_content_role
from menhir.domain.oracles import CandidateMemory, OraclePolarity, QueryContext
from menhir.services.recall_support_frontier import RecallFrontierMixin
from menhir.services.retrieval_oracles import EvidenceOracle


class _StubGraphAdapter:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows

    def fetch_candidate_provenance(
        self, node_uuids: list[str], *, namespace: str | None = None,
    ) -> list[dict[str, object]]:
        return list(self.rows)


class _FrontierHarness(RecallFrontierMixin):
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.graph_adapter = _StubGraphAdapter(rows)


async def _attached_metadata(
    rows: list[dict[str, object]],
) -> dict[str, object]:
    harness = _FrontierHarness(rows)
    metadata_by_uuid: dict[str, dict[str, object]] = {"candidate": {}}
    await harness._attach_frontier_metadata(["candidate"], metadata_by_uuid)
    return metadata_by_uuid["candidate"]


def _provenance_row(
    *,
    episode_sources: list[object] | None = None,
    evidence_node_kinds: list[object] | None = None,
) -> dict[str, object]:
    return {
        "uuid": "candidate",
        "evidence_node_kinds": evidence_node_kinds if evidence_node_kinds is not None else [],
        "anchor_projects": [],
        "anchor_paths": [],
        "episode_sources": episode_sources if episode_sources is not None else [],
    }


def _cand(**meta: object) -> CandidateMemory:
    return CandidateMemory(id="candidate", content="x", metadata=meta)


# --- Frontier-level episode-source mapping -----------------------------------

@pytest.mark.asyncio
@pytest.mark.unit
async def test_episode_source_git_maps_to_agent_inference_and_weak_evidence() -> None:
    # "git" is an evidence-node kind, but as an episode source it is unverified and
    # collapses to agent_inference: no external anchor, so weak EvidenceOracle.
    meta = await _attached_metadata(
        [_provenance_row(episode_sources=["git"])]
    )
    assert meta["evidence_kinds"] == ("agent_inference",)

    result = EvidenceOracle().evaluate(
        QueryContext(text="x"), _cand(**meta)
    )
    assert (result.directness, result.confidence, result.probability) == (0.4, 0.5, 0.5)


@pytest.mark.asyncio
@pytest.mark.unit
async def test_episode_source_test_is_not_a_test_anchor() -> None:
    meta = await _attached_metadata(
        [_provenance_row(episode_sources=[" TEST "])]
    )
    assert meta["evidence_kinds"] == ("agent_inference",)
    assert "test" not in meta["evidence_kinds"]
    assert ContentRole.TEST not in derive_content_role(meta)


@pytest.mark.asyncio
@pytest.mark.unit
async def test_episode_source_project_scan_maps_to_agent_inference() -> None:
    meta = await _attached_metadata(
        [_provenance_row(episode_sources=["project-scan"])]
    )
    assert meta["evidence_kinds"] == ("agent_inference",)


@pytest.mark.asyncio
@pytest.mark.unit
@pytest.mark.parametrize("episode_sources", [["message"], [""]])
async def test_episode_source_graphiti_placeholders_yield_no_kinds(
    episode_sources: list[object],
) -> None:
    meta = await _attached_metadata(
        [_provenance_row(episode_sources=episode_sources)]
    )
    assert meta["evidence_kinds"] == ()
    result = EvidenceOracle().evaluate(
        QueryContext(text="x"), _cand(**meta)
    )
    assert result.polarity is OraclePolarity.MISSING


@pytest.mark.asyncio
@pytest.mark.unit
async def test_episode_source_user_is_a_strong_anchor() -> None:
    meta = await _attached_metadata(
        [_provenance_row(episode_sources=["user"])]
    )
    assert meta["evidence_kinds"] == ("user",)

    result = EvidenceOracle().evaluate(
        QueryContext(text="x"), _cand(**meta)
    )
    assert (result.directness, result.confidence, result.probability) == (1.0, 1.0, 1.0)


@pytest.mark.asyncio
@pytest.mark.unit
async def test_evidence_node_kind_git_is_an_anchor() -> None:
    meta = await _attached_metadata(
        [_provenance_row(evidence_node_kinds=[" GIT "])]
    )
    assert meta["evidence_kinds"] == ("git",)

    result = EvidenceOracle().evaluate(
        QueryContext(text="x"), _cand(**meta)
    )
    assert (result.directness, result.confidence, result.probability) == (1.0, 1.0, 1.0)


# --- EvidenceOracle grading ---------------------------------------------------

def test_evidence_oracle_anchor_is_strong() -> None:
    for kinds in (("git",), ("user",), ("git", "agent_inference")):
        result = EvidenceOracle().evaluate(
            QueryContext(text="x"), _cand(evidence_kinds=kinds)
        )
        assert (result.directness, result.confidence, result.probability) == (
            1.0,
            1.0,
            1.0,
        )


def test_evidence_oracle_only_self_is_weak_not_07_tier() -> None:
    result = EvidenceOracle().evaluate(
        QueryContext(text="x"), _cand(evidence_kinds=("agent_inference",))
    )
    assert (result.directness, result.confidence, result.probability) == (0.4, 0.5, 0.5)


def test_evidence_oracle_graphiti_alone_is_weak_not_07_tier() -> None:
    result = EvidenceOracle().evaluate(
        QueryContext(text="x"), _cand(evidence_kinds=("graphiti",))
    )
    assert (result.directness, result.confidence, result.probability) == (0.4, 0.5, 0.5)


def test_evidence_oracle_empty_is_missing() -> None:
    result = EvidenceOracle().evaluate(QueryContext(text="x"), _cand())
    assert result.polarity is OraclePolarity.MISSING
    assert (result.directness, result.confidence, result.probability) == (0.3, 0.3, 0.0)
