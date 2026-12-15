"""Evidence linkage stays inside one silo and never crosses an erasure (S1 audit batch 08).

Offline Cypher-text and parameter tests: a query that passes here is not proven to parse. The live
behaviour is covered by tests/infrastructure/test_evidence_linkage_online.py (online).
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from menhir.infrastructure.episode_lifecycle import EpisodeLifecycleRepository
from menhir.infrastructure.erasure_fence import (
    fence_idle_cypher,
    fence_idle_match_cypher,
    fence_key_cypher,
    marker_absent_for_param_cypher,
    turn_marker_absent_cypher,
)
from menhir.infrastructure.falkor import FalkorLiteRepository

pytestmark = pytest.mark.unit


class _NativeMock(MagicMock):
    """A FalkorLiteRepository stand-in carrying the marker `dialect_for` reads."""

    cypher_engine = "falkor"


def _repo(rows, *, native: bool = False) -> EpisodeLifecycleRepository:
    repo = EpisodeLifecycleRepository.__new__(EpisodeLifecycleRepository)
    repo.neo4j = _NativeMock(spec=FalkorLiteRepository) if native else MagicMock()
    repo.neo4j.execute.return_value = rows
    return repo


def _link(repo, **overrides):
    kwargs = {"episode_uuid": "ep-1", "turn_evidence_uuid": "turn-1"}
    kwargs.update(overrides)
    return repo.link_episode_admission(**kwargs)


def _project(repo, **overrides):
    kwargs = {
        "turn_evidence_uuid": "turn-1", "projection_uuid": "proj-1", "name": "n",
        "session_id": "s", "user_id": "u", "namespace": None,
    }
    kwargs.update(overrides)
    return repo.create_evidence_projection(**kwargs)


def _sent(repo) -> tuple[str, dict]:
    call = repo.neo4j.execute.call_args
    return call.args[0], call.kwargs["params"]


class TestLinkRequiresOneSilo:
    def test_unscoped_link_still_requires_the_same_silo(self):
        repo = _repo([{"linked": 1}])
        _link(repo)  # namespace omitted
        cypher, params = _sent(repo)
        assert f"{fence_key_cypher('e')} = {fence_key_cypher('t')}" in cypher
        assert params["namespace_key"] is None

    def test_no_hand_rolled_coalesce_silo_predicate(self):
        repo = _repo([{"linked": 1}])
        _link(repo)
        cypher, _ = _sent(repo)
        assert "coalesce(e.namespace, 'default')" not in cypher
        assert "coalesce(t.namespace, 'default')" not in cypher

    @pytest.mark.parametrize(
        ("namespace", "expected"),
        [(None, None), ("", "default"), ("  ", "default"), ("default", "default"), (" x ", "x")],
    )
    def test_caller_scope_is_canonical(self, namespace, expected):
        repo = _repo([{"linked": 1}])
        _link(repo, namespace=namespace)
        cypher, params = _sent(repo)
        assert params["namespace_key"] == expected
        assert f"{fence_key_cypher('e')} = $namespace_key" in cypher

    def test_refused_pair_is_false(self):
        assert _link(_repo([{"linked": 0}])) is False
        assert _link(_repo([])) is False


class TestLinkRespectsErasure:
    def test_neo4j_guards(self):
        repo = _repo([{"linked": 1}])
        _link(repo)
        cypher, params = _sent(repo)
        assert "EvidenceNamespaceFence" in cypher
        assert "coalesce(size(f.erasing_ops), 0) = 0" in cypher
        assert marker_absent_for_param_cypher("episode_uuid") in cypher
        assert marker_absent_for_param_cypher("turn_evidence_uuid") in cypher
        assert params["fence_nonce"]

    def test_falkor_guards_use_optional_match(self):
        repo = _repo([{"linked": 1}], native=True)
        _link(repo)
        cypher, _ = _sent(repo)
        assert "OPTIONAL MATCH (_em_e:ErasureMarker {subject_uuid: $episode_uuid})" in cypher
        assert "OPTIONAL MATCH (_em_t:ErasureMarker {subject_uuid: $turn_evidence_uuid})" in cypher
        assert "_em_e IS NULL AND _em_t IS NULL" in cypher
        assert "coalesce(size(f.erasing_ops), 0) = 0" in cypher
        assert "NOT EXISTS" not in cypher

    def test_link_never_creates_a_node(self):
        repo = _repo([{"linked": 1}])
        _link(repo)
        cypher, _ = _sent(repo)
        assert "MERGE (e)-[:ADMITTED_ON]->(t)" in cypher
        assert "MERGE (t:" not in cypher and "MERGE (e:" not in cypher


class TestProjectionSilo:
    @pytest.mark.parametrize(
        ("namespace", "expected"),
        [(None, None), ("", "default"), ("default", "default"), (" x ", "x")],
    )
    def test_filter_is_canonical(self, namespace, expected):
        repo = _repo([{"uuid": "proj-1", "created": True}])
        _project(repo, namespace=namespace)
        cypher, params = _sent(repo)
        assert params["namespace_key"] == expected
        assert f"{fence_key_cypher('t')} = $namespace_key" in cypher

    def test_projection_is_stamped_with_the_canonical_silo_never_blank(self):
        repo = _repo([{"uuid": "proj-1", "created": True}])
        _project(repo)
        cypher, _ = _sent(repo)
        assert f"p.namespace = {fence_key_cypher('t')}" in cypher
        assert "coalesce(t.namespace, 'default')" not in cypher


class TestVerbatimSkipRespectsErasure:
    def test_markers_and_fence_are_checked(self):
        repo = _repo([])
        repo.mark_episode_verbatim_skipped(
            "ep-1", worker_id="w", claim_started_at="2026-01-01T00:00:00Z"
        )
        cypher, _ = _sent(repo)
        assert turn_marker_absent_cypher("t") in cypher
        assert "NOT EXISTS { MATCH (:ErasureMarker {subject_uuid: p.uuid}) }" in cypher
        assert fence_idle_match_cypher("n") in cypher
        assert fence_idle_cypher() in cypher
        assert f"{fence_key_cypher('p')} = {fence_key_cypher('n')}" in cypher
