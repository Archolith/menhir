"""Tests for immutable documentary source records and deterministic verification."""

from dataclasses import replace

import hashlib

import pytest

from menhir.domain.document_source import (
    AcquisitionReceipt,
    PageCoverage,
    PageStatus,
    Representation,
    SourceRecord,
    Span,
    VerifiedRepresentation,
    representation_bytes,
    representation_digest,
    representation_identity,
    source_identity,
    verify_span,
)

PAGE_TEXTS = ("first page text", "caf\u00e9 \u2014 na\u00efve page", "third page")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_coverage(modes: tuple[str, ...] = ("text", "text", "text")) -> PageCoverage:
    return PageCoverage(
        total_pages=len(modes),
        pages=tuple(
            PageStatus(page=index, mode=mode,
                       error="scan unreadable" if mode == "failed" else None)
            for index, mode in enumerate(modes, start=1)
        ),
    )


def make_representation(page_texts: tuple[str, ...] = PAGE_TEXTS) -> Representation:
    return Representation(
        representation_id="rep-1",
        source_id="src-1",
        parser_id="pdf-parser",
        parser_version="2.0",
        parser_settings_digest=sha256_hex(b"settings"),
        normalizer_version="norm-v1",
        hash_algorithm="sha256",
        byte_digest=representation_digest(page_texts),
        page_coverage=make_coverage(),
        created_at="2026-09-28T12:00:00+00:00",
        revision=1,
    )


def make_source(representation: Representation | None = None,
                content: bytes = b"raw document bytes") -> SourceRecord:
    representation = representation or make_representation()
    return SourceRecord(
        source_id="src-1",
        namespace="team-alpha",
        content_hash=sha256_hex(content),
        media_type="application/pdf",
        byte_size=len(content),
        acquisition_receipts=(
            AcquisitionReceipt(
                receipt_id="rcpt-1",
                source_id="src-1",
                origin_url="https://example.com/doc.pdf",
                retrieved_at="2026-09-27T08:30:00Z",
                retrieved_at_basis="http Last-Modified",
            ),
        ),
        representations=(representation,),
        created_at="2026-09-28T12:00:00+00:00",
        revision=1,
    )


def make_verified() -> VerifiedRepresentation:
    content = b"raw document bytes"
    representation = make_representation()
    return VerifiedRepresentation(
        source=make_source(representation, content),
        representation=representation,
        source_bytes=content,
        page_texts=PAGE_TEXTS,
    )


def test_tuple_collections_reject_lists_and_non_members() -> None:
    with pytest.raises(ValueError):
        PageCoverage(total_pages=1, pages=[PageStatus(page=1, mode="text")])  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        representation_bytes(["not-a-tuple"])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        representation_bytes((1, 2))  # type: ignore[list-item]


def test_duplicate_ids_and_source_mismatch_rejected() -> None:
    receipt = AcquisitionReceipt(receipt_id="rcpt-1", source_id="src-1")
    with pytest.raises(ValueError):
        SourceRecord(
            source_id="src-1",
            namespace="team-alpha",
            content_hash=sha256_hex(b"x"),
            media_type="application/pdf",
            byte_size=1,
            acquisition_receipts=(receipt, receipt),
            representations=(),
            created_at="2026-09-28T12:00:00+00:00",
            revision=1,
        )
    representation = make_representation()
    other = Representation(**{**representation.__dict__, "source_id": "src-2"})
    with pytest.raises(ValueError):
        SourceRecord(
            source_id="src-1",
            namespace="team-alpha",
            content_hash=sha256_hex(b"x"),
            media_type="application/pdf",
            byte_size=1,
            acquisition_receipts=(receipt,),
            representations=(other,),
            created_at="2026-09-28T12:00:00+00:00",
            revision=1,
        )


def test_digest_time_basis_and_range_failures() -> None:
    with pytest.raises(ValueError):
        Representation(**{**make_representation().__dict__, "byte_digest": "invalid-digest"})
    with pytest.raises(ValueError):
        Representation(**{**make_representation().__dict__, "hash_algorithm": "md5"})
    with pytest.raises(ValueError):
        Representation(**{**make_representation().__dict__, "created_at": "2026-09-28"})
    with pytest.raises(ValueError):
        Representation(**{**make_representation().__dict__, "created_at": "2026-09-28T12:00:00+02:00"})
    with pytest.raises(ValueError):
        Representation(**{**make_representation().__dict__, "revision": 0})
    with pytest.raises(ValueError):
        Representation(**{**make_representation().__dict__, "revision": True})
    with pytest.raises(ValueError):
        SourceRecord(**{**make_source().__dict__, "byte_size": -1})
    with pytest.raises(ValueError):
        AcquisitionReceipt(receipt_id="r", source_id="s", retrieved_at="2026-09-28T00:00:00Z")
    with pytest.raises(ValueError):
        AcquisitionReceipt(receipt_id="r", source_id="s", retrieved_at_basis="header")
    with pytest.raises(ValueError):
        PageCoverage(total_pages=3, pages=make_coverage(("text", "text")).pages)
    with pytest.raises(ValueError):
        PageStatus(page=2, mode="failed", error=None)


def test_receipt_mirrors_identity_and_identity_inputs_change_hashes() -> None:
    verified = make_verified()
    source = verified.source
    assert source_identity(source.namespace, source.content_hash) == source_identity(
        "team-alpha", source.content_hash)
    assert source_identity(source.namespace, source.content_hash) != source_identity(
        "team-beta", source.content_hash)
    base_kwargs = dict(
        parser_id="pdf-parser",
        parser_version="2.0",
        parser_settings_digest=sha256_hex(b"settings"),
        normalizer_version="norm-v1",
    )
    namespace = source.namespace
    content_hash = source.content_hash
    base = representation_identity(namespace, content_hash, **base_kwargs)
    assert base == representation_identity(namespace, content_hash, **base_kwargs)
    assert base != representation_identity(namespace, content_hash,
                                           **{**base_kwargs, "parser_id": "ocr-parser"})
    assert base != representation_identity(namespace, content_hash,
                                           **{**base_kwargs, "parser_settings_digest": sha256_hex(b"other")})
    assert base != representation_identity("team-beta", content_hash, **base_kwargs)
    with pytest.raises(ValueError):
        source_identity("  team-alpha  ", content_hash)
    with pytest.raises(ValueError):
        source_identity("", content_hash)


def test_exact_unicode_quote_passes_and_mismatches_fail() -> None:
    verified = make_verified()
    quote = PAGE_TEXTS[1]
    verify_span(verified, Span(
        span_id="sp-1", representation_id="rep-1", page=2,
        char_start=0, char_end=len(quote), quote=quote,
    ))
    with pytest.raises(ValueError):
        verify_span(verified, Span(
            span_id="sp-2", representation_id="rep-1", page=1,
            char_start=0, char_end=len(quote), quote=quote,
        ))
    with pytest.raises(ValueError):
        verify_span(verified, Span(
            span_id="sp-3", representation_id="rep-1", page=2,
            char_start=1, char_end=len(quote) + 1, quote=quote,
        ))
    with pytest.raises(ValueError):
        verify_span(verified, Span(
            span_id="sp-4", representation_id="rep-9", page=2,
            char_start=0, char_end=len(quote), quote=quote,
        ))


def test_bytes_digest_and_pagecount_tampering_fails() -> None:
    verified = make_verified()
    with pytest.raises(ValueError):
        VerifiedRepresentation(
            source=verified.source, representation=verified.representation,
            source_bytes=b"tampered bytes", page_texts=PAGE_TEXTS,
        )
    with pytest.raises(ValueError):
        VerifiedRepresentation(
            source=verified.source, representation=verified.representation,
            source_bytes=bytes(verified.source_bytes),
            page_texts=(*PAGE_TEXTS[:2], "tampered third page"),
        )
    with pytest.raises(ValueError):
        VerifiedRepresentation(
            source=verified.source, representation=verified.representation,
            source_bytes=bytes(verified.source_bytes),
            page_texts=PAGE_TEXTS[:2],
        )


def test_frozen_records_reject_mutation() -> None:
    verified = make_verified()
    with pytest.raises(AttributeError):
        verified.source.revision = 2  # type: ignore[misc]
    with pytest.raises(AttributeError):
        verified.page_texts = PAGE_TEXTS[:1]  # type: ignore[misc]
    with pytest.raises(AttributeError):
        verified.source.acquisition_receipts[0].receipt_id = "rcpt-2"  # type: ignore[misc]


def test_failed_and_ocr_required_pages_and_partial_coverage_refuse_citations() -> None:
    content = b"raw document bytes"
    representation = make_representation()
    coverage = make_coverage(("text", "ocr_required", "failed"))
    representation = replace(representation, page_coverage=coverage)
    source = make_source(representation, content)
    verified = VerifiedRepresentation(
        source=source, representation=representation,
        source_bytes=content, page_texts=PAGE_TEXTS,
    )
    for page in (2, 3):
        with pytest.raises(ValueError):
            verify_span(verified, Span(
                span_id=f"sp-{page}", representation_id="rep-1", page=page,
                char_start=0, char_end=5, quote=PAGE_TEXTS[page - 1][:5],
            ))
    with pytest.raises(ValueError):
        verify_span(verified, Span(
            span_id="sp-out", representation_id="rep-1", page=4,
            char_start=0, char_end=5, quote=PAGE_TEXTS[0][:5],
        ))
    with pytest.raises(ValueError):
        VerifiedRepresentation(
            source=source, representation=representation,
            source_bytes=content, page_texts=PAGE_TEXTS[:2],
        )


@pytest.mark.parametrize("page", [0, -1, True, 4, "1"])
def test_page_lookup_rejects_invalid_indices(page) -> None:
    with pytest.raises(ValueError):
        make_coverage().status_for(page)


def test_digest_trailing_newline_is_not_a_sha256_digest() -> None:
    with pytest.raises(ValueError, match="digest"):
        source_identity("team-alpha", sha256_hex(b"x") + "\n")


def test_equal_reconstructed_representation_is_verified_but_changed_revision_is_not() -> None:
    verified = make_verified()
    copy = replace(verified.representation)
    assert copy is not verified.representation
    assert VerifiedRepresentation(
        verified.source, copy, verified.source_bytes, verified.page_texts
    ).representation == copy
    with pytest.raises(ValueError, match="member"):
        VerifiedRepresentation(
            verified.source, replace(copy, revision=2), verified.source_bytes, verified.page_texts
        )


def test_page_status_cannot_silently_assume_extraction_succeeded() -> None:
    with pytest.raises(TypeError):
        PageStatus(page=1)


def test_supplementary_unicode_uses_codepoint_not_byte_offsets() -> None:
    pages = ("A\U0001f600B",)
    representation = replace(make_representation(), byte_digest=representation_digest(pages),
                             page_coverage=make_coverage(("text",)))
    source = make_source(representation)
    verified = VerifiedRepresentation(source, representation, b"raw document bytes", pages)
    verify_span(verified, Span("span", "rep-1", 1, 1, 2, "\U0001f600"))
    with pytest.raises(ValueError):
        verify_span(verified, Span("span", "rep-1", 1, 1, 5, "\U0001f600"))
