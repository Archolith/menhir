"""Standalone receipt encoding shares exact claim receipt shapes."""
import json
from dataclasses import replace
import pytest
from menhir.domain.document_claim import CorrectionPayload, LinkPayload, UnlinkPayload
from menhir.domain.document_claim_codec import (
    MAX_CLAIM_SERIALIZED_BYTES, review_entry_bytes, review_entry_from_bytes,
)
from tests.domain.test_document_claim_codec import _entry, _time


@pytest.mark.parametrize("decision,payload", [
    ("confirm", None), ("reject", None), ("link", LinkPayload("mention", "entity")),
    ("unlink", UnlinkPayload("link")),
    ("correct", CorrectionPayload("1.0.0", {"raw": "na\u00efve", "values": [1, None]}, time=_time())),
])
def test_roundtrip_all_decisions_preserves_receipt(decision,payload):
    entry = _entry(decision,payload,prior=13)
    raw = review_entry_bytes(entry)
    result = review_entry_from_bytes(bytearray(raw))
    assert result == entry
    assert review_entry_bytes(result) == raw
    assert result.reviewer == "reviewer-1"  # data only, not authenticated issuance


@pytest.mark.parametrize("field,value", [
    ("review_entry_schema_version", True), ("review_entry_schema_version", 2),
    ("entry", None), ("unknown", 1),
])
def test_invalid_root_shapes(field,value):
    node = json.loads(review_entry_bytes(_entry("confirm",None)))
    node[field] = value
    with pytest.raises(ValueError):
        review_entry_from_bytes(json.dumps(node).encode())


def test_nested_extra_missing_duplicate_and_wrong_types():
    original = json.loads(review_entry_bytes(_entry("link",LinkPayload("m","e"))))
    for mutate in (
        lambda n: n["entry"].update(extra=True),
        lambda n: n["entry"].pop("reason"),
        lambda n: n["entry"].update(prior_revision=True),
        lambda n: n["entry"]["decision_payload"].update(target_entity_id=7),
    ):
        node = json.loads(json.dumps(original))
        mutate(node)
        with pytest.raises(ValueError):
            review_entry_from_bytes(json.dumps(node).encode())
    raw = review_entry_bytes(_entry("confirm",None)).replace(b'"prior_revision":1',b'"prior_revision":1,"prior_revision":1')
    with pytest.raises(ValueError):
        review_entry_from_bytes(raw)


def test_unicode_and_canonical_growth_and_size_bounds():
    entry = replace(_entry("confirm",None),reason="bad \ud800")
    with pytest.raises(ValueError):
        review_entry_bytes(entry)
    node = json.loads(review_entry_bytes(_entry("confirm",None)))
    node["entry"]["reason"] = "bad \ud800"
    with pytest.raises(ValueError):
        review_entry_from_bytes(json.dumps(node).encode())
    with pytest.raises(ValueError):
        review_entry_from_bytes(bytearray(MAX_CLAIM_SERIALIZED_BYTES+1))


@pytest.mark.parametrize("raw", [b'{"a":NaN}', b'{"a":1e400}', b'\xff', b"["*1000+b"0"+b"]"*1000])
def test_hostile_json_refuses(raw):
    with pytest.raises(ValueError):
        review_entry_from_bytes(raw)


def test_wrong_input_types_refused():
    with pytest.raises(TypeError):
        review_entry_bytes({})
    with pytest.raises(TypeError):
        review_entry_from_bytes("{}")
