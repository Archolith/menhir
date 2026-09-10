"""Graphiti runtime fingerprint (extraction plan Phase 0 item 2).

A version string is not an identity. Menhir replaces Graphiti internals at import time, so two
runs on the same `graphiti-core` version can behave differently -- and if Menhir ever pins to a
fork commit, the version string stops identifying behaviour at all and the source digest is the
only honest identifier.

Rev 1 of the call-reduction plan made line-level claims about `resolve_extracted_edge` without
naming a version. A source hash in the artifact would have caught that immediately.
"""

from __future__ import annotations

import pytest

from menhir.infrastructure.graphiti_helpers import (
    graphiti_runtime_fingerprint,
    log_graphiti_runtime_fingerprint,
)

pytestmark = pytest.mark.unit

REQUIRED_KEYS = {
    "graphiti_core_version",
    "resolve_extracted_edge_sha256",
    "resolve_extracted_edge_file",
    "resolve_extracted_edges_sha256",
    "resolve_extracted_edges_file",
}


def test_reports_version_and_source_digests() -> None:
    fp = graphiti_runtime_fingerprint()
    assert REQUIRED_KEYS <= set(fp)
    assert all(isinstance(v, str) and v for v in fp.values())


def test_is_stable_across_calls() -> None:
    """It identifies a runtime, so it must not vary with time, ordering, or path formatting."""
    assert graphiti_runtime_fingerprint() == graphiti_runtime_fingerprint()


@pytest.mark.skipif(
    graphiti_runtime_fingerprint()["graphiti_core_version"].startswith("unavailable:"),
    reason="graphiti-core not installed",
)
def test_digests_are_real_hashes_not_placeholders() -> None:
    fp = graphiti_runtime_fingerprint()
    for key in ("resolve_extracted_edge_sha256", "resolve_extracted_edges_sha256"):
        digest = fp[key]
        assert not digest.startswith("unavailable:"), f"{key} could not be computed: {digest}"
        assert len(digest) == 16 and all(c in "0123456789abcdef" for c in digest)


@pytest.mark.skipif(
    graphiti_runtime_fingerprint()["graphiti_core_version"].startswith("unavailable:"),
    reason="graphiti-core not installed",
)
def test_the_two_functions_are_distinguished() -> None:
    """One digest for both would make a change to either invisible."""
    fp = graphiti_runtime_fingerprint()
    assert fp["resolve_extracted_edge_sha256"] != fp["resolve_extracted_edges_sha256"]


def test_a_missing_field_is_reported_not_omitted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A silently absent key would make two different runtimes look comparable.

    That is the whole failure this item exists to prevent, so an unresolvable entry must carry
    an explicit marker and still occupy its slot.
    """
    monkeypatch.setattr(
        "menhir.infrastructure.graphiti_helpers._FINGERPRINTED_FUNCTIONS",
        (("graphiti_core.utils.maintenance.edge_operations", "no_such_function"),),
    )
    fp = graphiti_runtime_fingerprint()
    assert fp["no_such_function_sha256"].startswith("unavailable:")
    assert fp["no_such_function_file"].startswith("unavailable:")


def test_a_missing_module_is_reported_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "menhir.infrastructure.graphiti_helpers._FINGERPRINTED_FUNCTIONS",
        (("no.such.module", "whatever"),),
    )
    fp = graphiti_runtime_fingerprint()
    assert fp["whatever_sha256"].startswith("unavailable:")


def test_logging_returns_the_same_fingerprint(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO"):
        logged = log_graphiti_runtime_fingerprint()
    assert logged == graphiti_runtime_fingerprint()
    assert "Graphiti runtime fingerprint" in "\n".join(r.getMessage() for r in caplog.records)
