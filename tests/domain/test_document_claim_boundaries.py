"""Independent claim trust-boundary regressions."""
from dataclasses import replace
from decimal import Decimal

import pytest

from menhir.domain.document_claim import VerifiedSourceClaim
from tests.domain.test_document_claim import _claim, _native_verified, _registry, NATIVE_ONE


def test_duplicate_evidence_is_not_an_extra_vote() -> None:
    evidence = _native_verified(NATIVE_ONE)
    with pytest.raises(ValueError, match="duplicate evidence"):
        VerifiedSourceClaim(_claim(verified=evidence), (evidence, evidence), (), _registry())


def test_same_premise_cannot_be_counted_twice() -> None:
    evidence = _native_verified(NATIVE_ONE)
    premise = VerifiedSourceClaim(_claim(verified=evidence), (evidence,), (), _registry())
    inference = replace(premise.claim, claim_id="inference", interpretation="inference",
                        spans=(), premise_claim_ids=(premise.claim.claim_id,))
    with pytest.raises(ValueError, match="unique"):
        VerifiedSourceClaim(inference, (), (premise, premise), _registry())


def test_spanless_inference_still_checks_namespace() -> None:
    evidence = _native_verified(NATIVE_ONE)
    premise = VerifiedSourceClaim(_claim(verified=evidence), (evidence,), (), _registry())
    inference = replace(premise.claim, claim_id="inference", namespace="foreign-ns",
                        interpretation="inference", spans=(),
                        premise_claim_ids=(premise.claim.claim_id,))
    with pytest.raises(ValueError, match="premise namespace"):
        VerifiedSourceClaim(inference, (), (premise,), _registry())


def test_candidate_payload_copies_caller_data_without_mutating_it() -> None:
    original = {"value": [{"amount": "1.500"}]}
    claim = _claim(payload=original, confidence=Decimal("0.500"))
    original["value"][0]["amount"] = "2"
    assert claim.payload["value"][0]["amount"] == "1.500"
    assert str(claim.confidence) == "0.500"


@pytest.mark.parametrize("field", ["interpretation", "status", "decision"])
def test_invalid_enum_containers_raise_value_error(field: str) -> None:
    from menhir.domain.document_claim import ReviewEntry, ReviewState, ConfirmPayload
    with pytest.raises(ValueError):
        if field == "interpretation":
            _claim(interpretation=[])
        elif field == "status":
            ReviewState(status=[])
        else:
            ReviewEntry("r", "person", "2026-09-29T00:00:00Z", [], ConfirmPayload(),
                        ("evidence",), "reason", 1, 2)
