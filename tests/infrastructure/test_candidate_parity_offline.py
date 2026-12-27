"""Offline parity checks for candidate normalization across graph backends (#1251).

Both the Neo4j ``CandidateRepository`` and the FalkorDBLite candidate repository
must persist the same scrubbed, capped, namespace-stamped fields for the same
synthetic input. A recording stub stands in for each engine's ``execute`` so the
params each backend would write can be compared exactly.
"""

from __future__ import annotations

from typing import Any, ClassVar

import pytest

from menhir.infrastructure.candidate_repository import CandidateRepository
from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import FalkorCandidateRepository
from tests._erasure_fence_fakes import admit_copies

pytestmark = pytest.mark.unit

AWS = "AKIAIOSFODNN7EXAMPLE"
GITHUB = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


class _StubRepo:
    """Records the candidate write statement each engine runs; any other query returns ``[]``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kwargs: Any
    ) -> list[dict[str, Any]]:
        # The erase admission reads through the same engine; only the write is compared.
        if "MERGE (n:Entity" in query:
            self.calls.append((query, dict(params or {})))
        return []


class _FalkorStubRepo(_StubRepo):
    """The same recorder, marked as the FalkorDBLite engine the admission dispatches on."""

    cypher_engine: ClassVar[str] = "falkor"


def _both(create_kwargs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    neo_stub = admit_copies(_StubRepo())
    CandidateRepository(neo_stub).create_candidate(**create_kwargs)
    falkor_stub = admit_copies(_FalkorStubRepo())
    FalkorCandidateRepository(falkor_stub).create_candidate(**create_kwargs)
    return neo_stub.calls[0][1], falkor_stub.calls[0][1]


def test_scrubs_content_label_and_notes_on_both_engines() -> None:
    neo_params, falkor_params = _both(
        {
            "content": f"friction from {AWS} here",
            "source": "painscan",
            "cluster_id": "c1",
            "label": f"leak {GITHUB}",
            "notes": [f"note {AWS}", f"note {GITHUB}"],
            "namespace": "ns1",
        }
    )

    for params in (neo_params, falkor_params):
        assert AWS not in str(params)
        assert GITHUB not in str(params)
        assert "[REDACTED:" in params["content"]
        assert "[REDACTED:" in params["label"]
        assert params["name"] == params["label"]
        assert all("[REDACTED:" in note for note in params["notes"])

    assert neo_params["content"] == falkor_params["content"]
    assert neo_params["label"] == falkor_params["label"]
    assert neo_params["name"] == falkor_params["name"]
    assert neo_params["notes"] == falkor_params["notes"]


def test_caps_notes_and_truncates_name_on_both_engines() -> None:
    neo_params, falkor_params = _both(
        {
            "content": "body",
            "source": "painscan",
            "cluster_id": "c2",
            "label": "L" * 200,
            "notes": ["n" * 400] * 20,
            "namespace": "ns1",
        }
    )

    for params in (neo_params, falkor_params):
        assert params["name"] == "L" * 120
        assert len(params["notes"]) == 12
        assert all(len(note) == 280 for note in params["notes"])
    assert neo_params["name"] == falkor_params["name"]
    assert neo_params["notes"] == falkor_params["notes"]


def test_empty_label_falls_back_to_scrubbed_content_for_name() -> None:
    neo_params, falkor_params = _both(
        {
            "content": f"fallback {AWS} " + "x" * 200,
            "source": "painscan",
            "cluster_id": "c3",
            "label": "",
            "namespace": "ns1",
        }
    )

    for params in (neo_params, falkor_params):
        assert params["name"] == params["content"][:120]
        assert AWS not in params["name"]
    assert neo_params["name"] == falkor_params["name"]


def test_defaults_and_namespace_stamping_match() -> None:
    neo_params, falkor_params = _both(
        {
            "content": "body",
            "source": "painscan",
            "cluster_id": "c4",
            "label": "lab",
        }
    )

    for params in (neo_params, falkor_params):
        assert params["kind"] == "memory"
        assert params["candidate_type"] == "other"
        assert params["type"] == "SEMANTIC"
        assert params["evidence_strength"] == "REPEATED"
        assert params["distinct_sessions"] == 0
        assert params["source_confidence"] == 0.5
        assert params["notes"] == []
        assert params["stamped_namespace"] == "default"
        assert params["group_id"] == ""
        assert params["first_seen"] == params["last_seen"]
    assert neo_params["stamped_namespace"] == falkor_params["stamped_namespace"]
    assert neo_params["group_id"] == falkor_params["group_id"]


def test_named_namespace_stamping_matches() -> None:
    neo_params, falkor_params = _both(
        {
            "content": "body",
            "source": "painscan",
            "cluster_id": "c5",
            "label": "lab",
            "namespace": "ns1",
        }
    )

    for params in (neo_params, falkor_params):
        assert params["stamped_namespace"] == "ns1"
        assert params["group_id"] == "ns1"
