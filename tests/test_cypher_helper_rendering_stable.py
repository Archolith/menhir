"""The shared Cypher fragment helpers render byte-identically after ``native`` became required (#1220).

Each digest is the SHA-256 of the helper's output BEFORE the change, when ``native`` defaulted to
the Neo4j rendering (or, for ``default_recall_visibility_cypher``, was inferred from
``incoming_evidence``). Requiring the argument must change which callers compile, never the text.
"""

from __future__ import annotations

import hashlib

import pytest

from menhir.domain.merge_eligibility import mutable_eligibility_cypher
from menhir.domain.recall_visibility import (
    default_recall_visibility_cypher,
    memory_retired_cypher,
    view_live_provenance_cypher,
)
from menhir.domain.retention import (
    destructive_retention_allowed_cypher,
    source_retention_protected_cypher,
)
from menhir.infrastructure.cypher import memory_recency_cypher, view_provenance_live_field


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


_NEO4J_PREVIOUS_DEFAULT = {
    "memory_retired:n": (
        lambda: memory_retired_cypher("n", native=False),
        "bbf4b26dc1485802d3a75946e7c19a4170a25b9fac75d6553479a6a1306b806d",
    ),
    "memory_retired:x:protection_checked": (
        lambda: memory_retired_cypher("x", protection_checked_by_caller=True, native=False),
        "6b481ba61ab50ec11aee305a3dee35a733f8cc4ed2fb6fbf1496c9c1acf9c518",
    ),
    "default_recall:n": (
        lambda: default_recall_visibility_cypher("n", native=False),
        "41550f1fad620c8dc9a0be11d02eb1834e58a6f0d00028fe158407e966a4753e",
    ),
    "default_recall:q:include_retired": (
        lambda: default_recall_visibility_cypher("q", include_retired=True, native=False),
        "32e0015871b0550546fef58d9c081a47535905ad7092cb65959c74aec46fa941",
    ),
    "view_live:n": (
        lambda: view_live_provenance_cypher("n", native=False),
        "9883556344f4415df677a8d408eedc569a4cb14ad751ff4858a1b5d9ec4bf544",
    ),
    "view_live:v": (
        lambda: view_live_provenance_cypher("v", native=False),
        "79b65104a81e6ce819938fd416422580208c77c17ddb6edbae2dbb6f5692537c",
    ),
    "destructive_retention_allowed:n": (
        lambda: destructive_retention_allowed_cypher("n", native=False),
        "c960e348612148ee6a1715bfba7fdf54ea57044f4a3691624867b4bc1fd4266b",
    ),
    "source_retention_protected:e": (
        lambda: source_retention_protected_cypher("e", native=False),
        "d49d6c76dcaa2466aa6bdc4b1f2e1951b5d7dc701f4ed44bd883019d37f46a7c",
    ),
    "mutable_eligibility": (
        lambda: mutable_eligibility_cypher(native=False),
        "56ff17cbac2d7e27519ffaba3f91f11c3504063bf423fb48a545a11a5300162c",
    ),
    "memory_recency:n": (
        lambda: memory_recency_cypher("n", native=False),
        "fbc0963d8ba37ff64b01644cf31c3e88f12f2d4dc9b01ebedf70f3aea6c306b6",
    ),
    "view_provenance_live_field": (
        lambda: view_provenance_live_field(native=False),
        "bbaf75a83a8dcac66fba5d1f92c2c9cf244c50e6d0a48ca0d7ab27389cef0264",
    ),
    # The old ``native=None`` mode inferred the engine from ``incoming_evidence``: it rendered the
    # native form. Callers now say so explicitly and get the same text.
    "default_recall:n:incoming_evidence": (
        lambda: default_recall_visibility_cypher(
            "n", incoming_evidence="view_evidence", native=True
        ),
        "b474d7acb8ec9cfcb45b75754b32d43f7784ab4175611a7c1c3318696e0f211d",
    ),
    "default_recall:n:native": (
        lambda: default_recall_visibility_cypher("n", native=True),
        "02bb7093bb345a39bc8f393be2e5a29b779a8e8f18a25cc1fe4e80b08369a021",
    ),
    "memory_retired:n:native": (
        lambda: memory_retired_cypher("n", native=True),
        "16d36518d9d2803542b4bb6021cb9c4a31501ed858a71d9e5df5ad4515b0923f",
    ),
    "view_live:n:native": (
        lambda: view_live_provenance_cypher("n", native=True),
        "1b009c3cc1f605d6d21e785eb0a42fa17a644f0ff8003002e5aa8db6aef8bf94",
    ),
}


@pytest.mark.parametrize("case", sorted(_NEO4J_PREVIOUS_DEFAULT))
def test_rendering_matches_the_pre_change_output(case: str) -> None:
    render, digest = _NEO4J_PREVIOUS_DEFAULT[case]
    assert _sha(render()) == digest


def test_memory_retired_neo4j_form_is_exists_based_and_native_form_is_not() -> None:
    neo4j = memory_retired_cypher("n", native=False)
    native = memory_retired_cypher("n", native=True)
    assert "EXISTS {" in neo4j
    assert "EXISTS {" not in native


def test_native_is_required_on_every_helper() -> None:
    for call in (
        lambda: memory_retired_cypher("n"),  # type: ignore[call-arg]
        lambda: default_recall_visibility_cypher("n"),  # type: ignore[call-arg]
        lambda: view_live_provenance_cypher("n"),  # type: ignore[call-arg]
        lambda: destructive_retention_allowed_cypher("n"),  # type: ignore[call-arg]
        lambda: source_retention_protected_cypher("n"),  # type: ignore[call-arg]
        lambda: mutable_eligibility_cypher(),  # type: ignore[call-arg]
        lambda: memory_recency_cypher("n"),  # type: ignore[call-arg]
    ):
        with pytest.raises(TypeError):
            call()
