"""Pure seed candidates; no graph, hash derivation or writer selection."""

from __future__ import annotations

from typing import Any

import pytest

from menhir.domain import namespace
from menhir.domain.namespace import (
    TurnEvidenceKeyFormat,
    TurnEvidenceSeedUnavailable,
    turn_evidence_historical_namespace_seeds,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "raw_namespace", [None, "", "default"],
    ids=["verified-null-or-omitted", "explicit-empty", "literal-default"],
)
def test_default_uses_both_exact_historical_seeds_without_precedence(raw_namespace: str | None) -> None:
    result = turn_evidence_historical_namespace_seeds(
        key_format=TurnEvidenceKeyFormat.NAMESPACE_SCOPED,
        verified_logical_namespace="default",
        repository_namespace=raw_namespace,
        repository_namespace_verified=True,
    )
    assert isinstance(result, frozenset)
    assert result == frozenset({"", "default"})
    assert {seed.encode("utf-8") for seed in result} == {b"", b"default"}


@pytest.mark.parametrize("name", ["Project_Blue-7", "Default", "DEFAULT"])
def test_named_scope_gets_only_its_exact_seed(name: str) -> None:
    assert turn_evidence_historical_namespace_seeds(
        key_format=TurnEvidenceKeyFormat.NAMESPACE_SCOPED,
        verified_logical_namespace=name,
        repository_namespace=name,
        repository_namespace_verified=True,
    ) == frozenset({name})


@pytest.mark.parametrize(("key_format", "logical", "raw", "verified"), [
    pytest.param(None, "default", "", True, id="unknown-format"),
    pytest.param(TurnEvidenceKeyFormat.NAMESPACE_SCOPED, None, "", True, id="no-concrete-scope"),
    pytest.param(TurnEvidenceKeyFormat.NAMESPACE_SCOPED, "default", None, False, id="unverified-null"),
    pytest.param(TurnEvidenceKeyFormat.NAMESPACE_SCOPED, "default", "", False, id="unverified-empty"),
    pytest.param(TurnEvidenceKeyFormat.NAMESPACE_SCOPED, "default", "default", 1, id="nonboolean-attestation"),
])
def test_unverified_evidence_has_no_candidates(
    key_format: TurnEvidenceKeyFormat | None, logical: str | None, raw: str | None, verified: Any,
) -> None:
    assert turn_evidence_historical_namespace_seeds(
        key_format=key_format,
        verified_logical_namespace=logical,
        repository_namespace=raw,
        repository_namespace_verified=verified,
    ) is TurnEvidenceSeedUnavailable.UNVERIFIED


class _TextWrapper(str):
    __hash__ = None


@pytest.mark.parametrize(("logical", "raw"), [
    pytest.param("", "", id="empty-is-not-a-concrete-logical-silo"),
    pytest.param("*", "*", id="global-marker"),
    pytest.param("default", "project-blue", id="different-default-input"),
    pytest.param("default", " default ", id="padded-default"),
    pytest.param("default", "   ", id="whitespace-is-not-omission"),
    pytest.param("default", "Default", id="case-sensitive-default"),
    pytest.param("project-blue", "Project-Blue", id="case-sensitive-named"),
    pytest.param("project-blue", None, id="named-cannot-infer-omitted-seed"),
    pytest.param("project-blue", "", id="default-seed-is-not-named"),
    pytest.param(" project-blue ", " project-blue ", id="padded-named"),
    pytest.param("project blue", "project blue", id="nonstandard-named"),
    pytest.param(42, "project-blue", id="nonstring-logical"),
    pytest.param("default", [], id="nonstring-repository"),
    pytest.param(_TextWrapper("default"), "default", id="wrapped-logical"),
    pytest.param("default", _TextWrapper("default"), id="wrapped-repository"),
])
def test_malformed_or_mismatched_scope_has_no_candidates(logical: Any, raw: Any) -> None:
    assert turn_evidence_historical_namespace_seeds(
        key_format=TurnEvidenceKeyFormat.NAMESPACE_SCOPED,
        verified_logical_namespace=logical,
        repository_namespace=raw,
        repository_namespace_verified=True,
    ) is TurnEvidenceSeedUnavailable.UNSUPPORTED


@pytest.mark.parametrize("key_format", [
    TurnEvidenceKeyFormat.PRE_NAMESPACE_SCOPING, "namespace-scoped", "future-format",
])
def test_only_explicit_known_scoped_format_has_candidates(key_format: Any) -> None:
    assert turn_evidence_historical_namespace_seeds(
        key_format=key_format,
        verified_logical_namespace="default",
        repository_namespace="default",
        repository_namespace_verified=True,
    ) is TurnEvidenceSeedUnavailable.UNSUPPORTED


def test_historical_seeds_do_not_use_live_read_or_write_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*_args: object) -> None:
        pytest.fail("historical identity must not use the live namespace mapping")

    for method in ("namespace_spellings", "normalize_namespace", "namespace_to_group_id", "stamped_namespace"):
        monkeypatch.setattr(namespace, method, unexpected)

    assert turn_evidence_historical_namespace_seeds(
        key_format=TurnEvidenceKeyFormat.NAMESPACE_SCOPED,
        verified_logical_namespace="default",
        repository_namespace="default",
        repository_namespace_verified=True,
    ) == frozenset({"", "default"})
