"""Independent malformed-wire regressions for claim codecs."""
import json

import pytest

import menhir.domain.document_claim_codec as codec
from tests.domain.test_document_claim import _claim


@pytest.mark.parametrize("field", ["source_classification", "authority", "claim_id"])
def test_escaped_surrogate_outside_payload_is_rejected(field):
    document = json.loads(codec.source_claim_bytes(_claim()))
    document[field] = "bad-\ud800"
    with pytest.raises(ValueError):
        codec.source_claim_from_bytes(json.dumps(document).encode("utf-8"))


def test_decode_checks_canonical_size_after_raw_size(monkeypatch):
    raw = codec.source_claim_bytes(_claim()).replace(b'"value":1}', b'"value":1e1}')
    monkeypatch.setattr(codec, "MAX_CLAIM_SERIALIZED_BYTES", len(raw))
    with pytest.raises(ValueError, match="canonical claim exceeds"):
        codec.source_claim_from_bytes(raw)


def test_decoder_returns_candidate_without_verifying_declared_authority():
    document = json.loads(codec.source_claim_bytes(_claim()))
    document.update(authority="untrusted-declared-authority", grant_id="unverified-grant")
    claim = codec.source_claim_from_bytes(json.dumps(document).encode("utf-8"))
    assert claim.authority == "untrusted-declared-authority"
    assert claim.grant_id == "unverified-grant"
    # Shape decoding cannot substitute for later storage/admission verification.
    from menhir.domain.document_claim import VerifiedSourceClaim
    from tests.domain.test_document_claim import _registry
    with pytest.raises(ValueError, match="only advisory"):
        VerifiedSourceClaim(claim, (), (), _registry())
