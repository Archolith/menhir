"""Independent actual PDF parsing across native and supplied-conversion storage."""
import hashlib
import io

import pytest

from menhir.domain.document_source import AcquisitionReceipt, SourceRecord, source_identity
from menhir.domain.document_conversion import ConversionRendition, conversion_rendition_identity
from menhir.domain.document_converted_source import ConvertedRepresentation, with_conversion_coverage, verify_converted_quote
from menhir.domain.document_representation import NativeRepresentation, native_representation_identity, representation_payload_digest, verify_native_quote
from menhir.infrastructure.document_source_repository import DocumentSourceRepository
from menhir.services.document_pdf_parser import PypdfDocumentParser


def pdf():
    pypdf = pytest.importorskip('pypdf')
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    writer = pypdf.PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})
    page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
    content = DecodedStreamObject()
    content.set_data(b'BT /F1 12 Tf 72 720 Td (Recorded amount 216354.00) Tj ET')
    page[NameObject('/Contents')] = content
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.online
@pytest.mark.parametrize('converted', [False, True])
def test_actual_pdf_quote_survives_storage(test_neo4j_repo, converted):
    parsed = pdf()
    original = b'PK\x03\x04synthetic workbook - not a public record' if converted else parsed
    digest = hashlib.sha256(original).hexdigest()
    ns = 'actual-pdf-proof'
    sid = source_identity(ns, digest)
    source = SourceRecord(sid, ns, digest, 'application/octet-stream' if converted else 'application/pdf', len(original),
        (AcquisitionReceipt('synthetic-pdf-original', sid),), (), '2026-09-29T00:00:00Z', 1)
    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    repo.create(source, original)
    parser = PypdfDocumentParser()
    payload = parser.parse(parsed, media_type='application/pdf')
    parsed_digest = hashlib.sha256(parsed).hexdigest()
    if converted:
        args = dict(namespace=ns, source_id=sid, source_digest=digest, derived_digest=parsed_digest,
            converter_id='supplied-synthetic-fixture', converter_version='1', converter_settings_digest=hashlib.sha256(b'fixture').hexdigest(),
            converted_at='2026-09-29T00:01:00Z', output_media_type='application/pdf', fidelity='partial',
            omissions=('Hidden sheet omitted', 'Formula replaced by displayed value', 'Print area clipped'), warnings=())
        receipt = ConversionRendition(**args, rendition_id=conversion_rendition_identity(**args))
        repo.add_conversion_rendition(namespace=ns,source_id=sid,expected_revision=1,rendition=receipt,derived_bytes=parsed)
        payload = with_conversion_coverage(payload,receipt)
    settings = hashlib.sha256(b'[]').hexdigest()
    rid = native_representation_identity(ns,digest,parsed_digest,parser_id=parser.parser_id,parser_version=parser.parser_version,parser_settings_digest=settings,normalizer_version='none')
    inner = NativeRepresentation(ns,sid,digest,parsed_digest,parser.parser_id,parser.parser_version,settings,'none',representation_payload_digest(payload),rid)
    if converted:
        rep = ConvertedRepresentation(inner,receipt.rendition_id)
        repo.add_converted_representation(namespace=ns,source_id=sid,expected_revision=2,representation=rep,payload=payload)
    else:
        repo.add_native_representation(namespace=ns,source_id=sid,expected_revision=1,representation=inner,payload=payload)
    reopened = DocumentSourceRepository(test_neo4j_repo)
    unit = payload.units[0]
    quote = '216354.00'
    start = unit.text.index(quote)
    span = dict(namespace=ns,unit_id=unit.unit_id,locator=unit.locator,char_start=start,char_end=start+len(quote),quote=quote)
    if converted:
        verified = reopened.get_verified_converted(namespace=ns,source_id=sid,representation_id=rep.representation_id)
        verify_converted_quote(verified,**span)
        assert not verified.complete_record_eligible
        assert verified.conversion.source_bytes == original
        assert verified.conversion.derived_bytes == parsed
        assert set(receipt.omissions).issubset(verified.payload.coverage.omissions)
    else:
        verified = reopened.get_verified_native(namespace=ns,source_id=sid,representation_id=rid)
        verify_native_quote(source_bytes=verified.source_bytes,parsed_bytes=verified.source_bytes,representation=verified.representation,payload=verified.payload,**span)
    assert verified.source.acquisition_receipts == source.acquisition_receipts
    assert verified.payload.status == 'partial'
    assert unit.locator.coordinates == (('page',1),)
    assert reopened.get_bytes(namespace=ns,source_id=sid) == original
    assert reopened.get_bytes(namespace='foreign',source_id=sid) is None
