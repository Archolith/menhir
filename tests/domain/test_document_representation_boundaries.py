from dataclasses import replace
import hashlib
import json

import pytest

from menhir.domain.document_source import (
    AcquisitionReceipt, PageCoverage, PageStatus, Representation, SourceRecord,
    VerifiedRepresentation, representation_digest, source_identity,
)
from menhir.domain.document_representation import (
    NativeRepresentation, RepresentationPayload, SourceLocator, TextUnit, UnitCoverage,
    native_representation_identity, pdf_payload, representation_payload_bytes,
    representation_payload_digest, representation_payload_from_bytes, verify_native_quote,
)


def _pdf(modes):
    raw = b"synthetic document"
    digest = hashlib.sha256(raw).hexdigest()
    sid = source_identity("synthetic", digest)
    texts = tuple("page " + str(i) for i in range(1, len(modes)+1))
    coverage = PageCoverage(len(modes), tuple(PageStatus(i, mode=m, error="unreadable" if m == "failed" else None)
                                              for i,m in enumerate(modes,1)))
    rep = Representation("legacy", sid, "synthetic", "1", hashlib.sha256(b"{}").hexdigest(), "1",
                         "sha256", representation_digest(texts), coverage, "2026-09-29T00:00:00Z",1)
    source = SourceRecord(sid,"synthetic",digest,"application/pdf",len(raw),(AcquisitionReceipt("synthetic",sid),),
                          (rep,),"2026-09-29T00:00:00Z",1)
    return VerifiedRepresentation(source,rep,raw,texts)


def _native(payload, raw=b"synthetic document", parsed=None):
    digest = hashlib.sha256(raw).hexdigest()
    parsed_digest = hashlib.sha256(raw if parsed is None else parsed).hexdigest()
    settings = hashlib.sha256(b"{}").hexdigest()
    rid = native_representation_identity("synthetic",digest,parsed_digest,parser_id="synthetic",parser_version="1",
                                          parser_settings_digest=settings,normalizer_version="1")
    return NativeRepresentation("synthetic",source_identity("synthetic",digest),digest,parsed_digest,
                                "synthetic","1",settings,"1",representation_payload_digest(payload),rid)


def test_physical_order_survives_double_digit_pages():
    payload = pdf_payload(_pdf(("text",)*12))
    assert tuple(u.unit_id for u in payload.units) == tuple("page:"+str(i) for i in range(1,13))
    assert payload.units[9].locator == SourceLocator("pdf_page",(("page",10),))
    assert representation_payload_from_bytes(representation_payload_bytes(payload)) == payload


def test_coverage_keeps_input_order_and_external_omission_reasons():
    coverage = UnitCoverage(("row:2","row:10"),("hidden sheet not assessed",))
    units = tuple(TextUnit(uid,"value",SourceLocator("text_range",(("line_end",i),("line_start",i))),"text")
                  for uid,i in zip(coverage.expected_unit_ids,(2,10)))
    payload = RepresentationPayload(2,"text/plain",units,coverage,"partial",())
    assert payload.coverage.omissions == ("hidden sheet not assessed",)
    with pytest.raises(ValueError):
        replace(payload,status="ready")


def test_all_unreadable_mixed_pdf_pages_are_not_partial_success():
    payload = pdf_payload(_pdf(("failed","ocr_required")))
    assert payload.status in ("failed","ocr_required")
    assert tuple(u.status for u in payload.units) == ("failed","ocr_required")
    assert len(payload.units) == 2


def test_conversion_bytes_require_lineage_even_when_both_hashes_match():
    payload = pdf_payload(_pdf(("text",)))
    with pytest.raises(ValueError,match="conversion lineage required"):
        verify_native_quote(namespace="synthetic",source_bytes=b"original",parsed_bytes=b"derived",
            representation=_native(payload,b"original",b"derived"),payload=payload,
            unit_id="page:1",locator=payload.units[0].locator,char_start=0,char_end=6,quote="page 1")


@pytest.mark.parametrize("change",["namespace","source","parsed","payload","locator","bool_offset"])
def test_verified_quote_refuses_boundary_tampering(change):
    payload = pdf_payload(_pdf(("text",)))
    args = dict(namespace="synthetic",source_bytes=b"synthetic document",parsed_bytes=b"synthetic document",
                representation=_native(payload),payload=payload,unit_id="page:1",locator=payload.units[0].locator,
                char_start=0,char_end=6,quote="page 1")
    verify_native_quote(**args)
    if change == "namespace": args["namespace"] = "foreign"
    if change == "source": args["source_bytes"] = b"changed"
    if change == "parsed": args["parsed_bytes"] = b"changed"
    if change == "payload": args["payload"] = replace(payload,warnings=("changed",))
    if change == "locator": args["locator"] = SourceLocator("pdf_page",(("page",2),))
    if change == "bool_offset": args["char_start"] = False
    with pytest.raises(ValueError): verify_native_quote(**args)


def test_strict_version_boundary_rejects_old_shape_and_duplicate_keys():
    payload = pdf_payload(_pdf(("text",)))
    data = representation_payload_bytes(payload)
    duplicate = b'{"representation_schema_version":2,' + data[1:]
    for bad in (b'["legacy PDF page"]',duplicate,data.replace(b'"representation_schema_version":2',b'"representation_schema_version":3')):
        with pytest.raises(ValueError): representation_payload_from_bytes(bad)
    decoded = json.loads(data)
    decoded["units"][0]["locator"]["coordinates"] = [["page",True]]
    with pytest.raises(ValueError): representation_payload_from_bytes(json.dumps(decoded).encode())


def test_non_pdf_original_cannot_acquire_legacy_physical_pages():
    source = _pdf(("text",)).source
    original_only = replace(source,media_type="text/plain",representations=())
    assert original_only.media_type == "text/plain"
    with pytest.raises(ValueError,match="physical-page representations require application/pdf"):
        replace(original_only,representations=source.representations)
