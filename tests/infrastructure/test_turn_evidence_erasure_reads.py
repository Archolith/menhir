"""TurnEvidence readers respect erasure and one silo; the Falkor null sentinel stays unique
(audit S1-08, drafts 019, 020, 022). Offline Cypher-text and parameter checks: parse and behaviour
on a live engine are covered by `test_evidence_linkage_online.py`.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from menhir.domain.namespace import (
    TURN_EVIDENCE_NULL_NAMESPACE_KEY,
    namespace_group_id_error,
)
from menhir.infrastructure.base.graph_reads import PRECEDING_TURN_QUERY
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_evidence import (
    FALKOR_NUL_REPLACEMENT,
    sanitize_silo_params_falkor,
)
from menhir.infrastructure.falkor_backend.misc import _sanitize_keys
from menhir.infrastructure.turn_evidence_repository_record import (
    TurnEvidenceRecordMixin,
)

pytestmark = pytest.mark.unit


def _marker_guards(cypher: str) -> None:
    assert "ErasureMarker" in cypher
    assert "EvidenceNamespaceFence" in cypher
    assert "erasing_ops" in cypher


class TestPrecedingTurnSilo:
    def test_marker_and_fence_guards(self):
        _marker_guards(PRECEDING_TURN_QUERY)

    def test_namespace_normalised_not_compared_raw(self):
        # `''` and padded `' ns '` must reach the same silo as the stored/normalised spelling.
        assert "trim($namespace)" in PRECEDING_TURN_QUERY
        assert "= $namespace" not in PRECEDING_TURN_QUERY.replace("trim($namespace)", "")

    def test_prior_in_same_silo_as_current(self):
        assert "prior.namespace" in PRECEDING_TURN_QUERY


class TestSentinel:
    def test_no_nul_survives(self):
        out = sanitize_silo_params_falkor(
            {"k": TURN_EVIDENCE_NULL_NAMESPACE_KEY, "ks": [TURN_EVIDENCE_NULL_NAMESPACE_KEY, "a"]}
        )
        assert "\x00" not in out["k"]
        assert all("\x00" not in v for v in out["ks"])
        assert _sanitize_keys([TURN_EVIDENCE_NULL_NAMESPACE_KEY]) == [out["k"]]

    def test_sanitized_sentinel_is_not_a_legal_namespace(self):
        sanitized = sanitize_silo_params_falkor({"k": TURN_EVIDENCE_NULL_NAMESPACE_KEY})["k"]
        assert namespace_group_id_error(sanitized) is not None

    def test_old_colliding_spelling_is_still_a_legal_namespace(self):
        # Documents the collision the replacement avoids.
        assert namespace_group_id_error("__nul__null") is None
        assert FALKOR_NUL_REPLACEMENT != "__nul__"


class _Repo(TurnEvidenceRecordMixin):
    def __init__(self):
        self._neo4j = MagicMock()
        self._neo4j.execute.return_value = []


class TestNeo4jReaders:
    def test_fetch_by_uuid_guarded(self):
        repo = _Repo()
        repo.fetch_by_uuid("t1")
        _marker_guards(repo._neo4j.execute.call_args.args[0])

    def test_load_user_evidence_guarded(self):
        repo = _Repo()
        repo.load_user_evidence("ns")
        _marker_guards(repo._neo4j.execute.call_args.args[0])


class TestFalkorReadsUseNativeMarkerForm:
    """FalkorDB rejects `NOT EXISTS { MATCH (:ErasureMarker {subject_uuid: t.turn_id}) }`."""

    def test_preceding_turn_falkor_variant(self):
        from menhir.infrastructure.base.graph_reads import PRECEDING_TURN_QUERY_FALKOR as q

        assert "NOT EXISTS" not in q
        assert "OPTIONAL MATCH (_emc:ErasureMarker" in q
        assert "OPTIONAL MATCH (_emp:ErasureMarker" in q
        _marker_guards(q)

    def test_fetch_by_uuid_falkor(self):
        from menhir.infrastructure.falkor_backend.turn_evidence import (
            FalkorTurnEvidenceRepository,
        )

        inner = MagicMock()
        inner.execute.return_value = []
        FalkorTurnEvidenceRepository(inner).fetch_by_uuid("t1")
        q = inner.execute.call_args.args[0]
        assert "NOT EXISTS" not in q
        assert "OPTIONAL MATCH (_em:ErasureMarker {subject_uuid: t.turn_id})" in q
        _marker_guards(q)

    def test_load_user_evidence_falkor(self):
        from menhir.infrastructure.falkor_backend._turn_evidence_cypher_evidence import (
            load_user_evidence_falkor,
        )

        inner = MagicMock()
        inner.execute.return_value = []
        load_user_evidence_falkor(inner, te_in_keys="true", params={"limit": 1})
        q = inner.execute.call_args.args[0]
        assert "NOT EXISTS" not in q
        assert "OPTIONAL MATCH (_em:ErasureMarker {subject_uuid: t.turn_id})" in q
        _marker_guards(q)
