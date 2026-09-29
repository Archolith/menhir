"""Stored originals and native payloads -> persisted reread -> exact evidence."""
import hashlib
from decimal import Decimal

import pytest

from menhir.domain.document_source import AcquisitionReceipt, SourceRecord, source_identity
from menhir.domain.document_representation import (
    NativeRepresentation, native_representation_identity, representation_payload_bytes,
    representation_payload_from_bytes, representation_payload_digest, verify_native_quote,
)
from menhir.infrastructure.document_source_repository import DocumentSourceRepository
from menhir.services.document_parsers import parse_document, NativeTextParser, StaticHtmlParser, DelimitedTextParser


def _source(raw, media, receipt="synthetic"):
    digest = hashlib.sha256(raw).hexdigest()
    sid = source_identity("native-proof", digest)
    return SourceRecord(sid,"native-proof",digest,media,len(raw),
        (AcquisitionReceipt(receipt,sid,"https://example.test/frozen-record"),),(),"2026-09-29T00:00:00Z",1)


def _representation(source,payload):
    settings = hashlib.sha256(b"[]").hexdigest()
    parser = (StaticHtmlParser if source.media_type == "text/html" else
              DelimitedTextParser if source.media_type in ("text/csv", "text/tab-separated-values") else NativeTextParser)()
    rid = native_representation_identity(source.namespace,source.content_hash,source.content_hash,
        parser_id=parser.parser_id,parser_version=parser.parser_version,parser_settings_digest=settings,normalizer_version="none")
    return NativeRepresentation(source.namespace,source.source_id,source.content_hash,source.content_hash,
        parser.parser_id,parser.parser_version,settings,"none",representation_payload_digest(payload),rid)


@pytest.mark.online
@pytest.mark.parametrize("media,raw,quote,kind",[
    ("text/plain","first \U0001f680\r\nlast cafe\u0301".encode(),"last cafe\u0301","text_range"),
    ("text/markdown",b"# first\r\n**last**","**last**","text_range"),
    ("text/html",b"<article><h1>Minutes</h1><table><tr><th>Vote</th><th>Amount</th></tr><tr><td>A&amp;B</td><td>216354.00</td></tr></table></article>","216354.00","table_cell"),
    ("text/csv",b'id,amount,amount\r\n1,216354.00,"line one\r\nline two"\r\n2,,\r\n\r\n3,0.00,last\r\n',"last","table_cell"),
    ("text/tab-separated-values",b"id\tamount\r\n1\t216354.00\r\n","216354.00","table_cell"),
])
def test_frozen_original_to_exact_native_quote(test_neo4j_repo,media,raw,quote,kind):
    store = DocumentSourceRepository(test_neo4j_repo)
    store.activate()
    source = _source(raw,media)
    store.create(source,raw)
    reopened = DocumentSourceRepository(test_neo4j_repo)
    assert reopened.get_bytes(namespace="foreign",source_id=source.source_id) is None
    fetched = reopened.get_bytes(namespace=source.namespace,source_id=source.source_id)
    assert fetched == raw
    payload = parse_document(fetched,media_type=media)
    assert payload.status == ("partial" if media == "text/csv" else "ready")
    if media == "text/csv":
        assert any("blank zero-cell" in reason for reason in payload.coverage.omissions)
    else:
        assert payload.coverage.omissions == ()
    assert payload == representation_payload_from_bytes(representation_payload_bytes(payload))
    matching = [unit for unit in payload.units if quote in unit.text]
    assert len(matching) == 1
    unit = matching[0]
    assert unit.locator.kind == kind
    start = unit.text.index(quote)
    rep = _representation(source,payload)
    persisted = store.add_native_representation(namespace=source.namespace, source_id=source.source_id,
        expected_revision=1, representation=rep, payload=payload)
    assert persisted.revision == 2
    reread = DocumentSourceRepository(test_neo4j_repo).get_verified_native(
        namespace=source.namespace, source_id=source.source_id, representation_id=rep.representation_id)
    assert reread is not None
    assert reread.source == persisted
    assert reread.representation == rep
    assert reread.payload == payload
    assert reread.source_bytes == fetched
    rep, payload, fetched = reread.representation, reread.payload, reread.source_bytes
    args = dict(namespace=source.namespace,source_bytes=fetched,parsed_bytes=fetched,representation=rep,payload=payload,
                unit_id=unit.unit_id,locator=unit.locator,char_start=start,char_end=start+len(quote),quote=quote)
    verify_native_quote(**args)
    with pytest.raises(ValueError): verify_native_quote(**dict(args,namespace="foreign"))
    with pytest.raises(ValueError): verify_native_quote(**dict(args,quote=quote+"changed"))
    if media == "text/csv":
        assert dict(unit.locator.coordinates)["record"] == 5
        assert dict(unit.locator.coordinates)["column"] == 3
        assert sum(u.text == "amount" for u in payload.units) == 2
        assert any(u.text == "line one\r\nline two" for u in payload.units)
        assert any(u.locator.kind == "text_range" and u.text == "" for u in payload.units)
        amount = next(u.text for u in payload.units if u.text == "216354.00")
        assert Decimal(amount) == Decimal("216354.00")
    # A different frozen response from the same URL has a new source identity.
    changed = _source(raw+b" changed",media,receipt="changed-response")
    store.create(changed,raw+b" changed")
    assert reopened.get_bytes(namespace=source.namespace,source_id=source.source_id) == fetched
    verify_native_quote(**args)
