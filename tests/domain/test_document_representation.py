"""Tests for pure versioned document representation values and verification."""

import hashlib

import pytest

from menhir.domain.document_source import (
    AcquisitionReceipt,
    PageCoverage,
    PageStatus,
    Representation,
    SourceRecord,
    VerifiedRepresentation,
    representation_digest,
    source_identity,
)
from menhir.domain.document_representation import (
    NativeRepresentation,
    RepresentationPayload,
    SourceLocator,
    TextUnit,
    UnitCoverage,
    native_representation_identity,
    pdf_payload,
    representation_payload_bytes,
    representation_payload_digest,
    representation_payload_from_bytes,
    verify_native_quote,
)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_locator(**overrides: object) -> SourceLocator:
    kind = overrides.get("kind", "pdf_page")
    if kind == "pdf_page":
        coordinates = (("page", 3), ("printed_label", "iii"))
    elif kind == "text_range":
        coordinates = (("line_end", 12), ("line_start", 4))
    elif kind == "html_block":
        coordinates = (("block_id", "article-1"), ("dom_path", "html>body>p"))
    elif kind == "table_cell":
        coordinates = (("column", 2), ("column_name", "price"), ("record", 7), ("table_id", "t-1"))
    elif kind == "sheet_cell":
        coordinates = (("cell", "B12"), ("sheet", "Sales"))
    else:
        coordinates = (("frame", 1), ("height", 40), ("width", 30), ("x", 5), ("y", 0))
    return SourceLocator(kind=kind, coordinates=coordinates)


def make_unit(unit_id: str = "u:1", text: str = "hello", status: str = "text",
              locator: SourceLocator | None = None, error: str | None = None) -> TextUnit:
    return TextUnit(
        unit_id=unit_id,
        text=text,
        locator=locator or make_locator(),
        status=status,
        error=error,
    )


def make_payload(units: tuple[TextUnit, ...] | None = None, status: str = "ready",
                 omissions: tuple[str, ...] = (), warnings: tuple[str, ...] = (),
                 media_type: str = "application/pdf") -> RepresentationPayload:
    resolved = units if units is not None else (make_unit(),)
    coverage = UnitCoverage(
        expected_unit_ids=tuple(unit.unit_id for unit in resolved),
        omissions=omissions,
    )
    return RepresentationPayload(
        representation_schema_version=2,
        media_type=media_type,
        units=resolved,
        coverage=coverage,
        status=status,
        warnings=warnings,
    )


def make_native(payload: RepresentationPayload, namespace: str = "team-alpha",
                source_bytes: bytes = b"native bytes",
                parsed_bytes: bytes | None = None) -> tuple[NativeRepresentation, bytes, bytes]:
    parsed = source_bytes if parsed_bytes is None else parsed_bytes
    source_digest = sha256_hex(source_bytes)
    parsed_digest = sha256_hex(parsed)
    return NativeRepresentation(
        namespace=namespace,
        source_id=source_identity(namespace, source_digest),
        source_digest=source_digest,
        parsed_digest=parsed_digest,
        parser_id="pdf-parser",
        parser_version="2.0",
        parser_settings_digest=sha256_hex(b"settings"),
        normalizer_version="norm-v1",
        payload_digest=representation_payload_digest(payload),
        representation_id=native_representation_identity(
            namespace,
            source_digest,
            parsed_digest,
            parser_id="pdf-parser",
            parser_version="2.0",
            parser_settings_digest=sha256_hex(b"settings"),
            normalizer_version="norm-v1",
        ),
    ), source_bytes, parsed


def make_verified(page_texts: tuple[str, ...] = ("first page", "caf\u00e9 \u2014 na\u00efve"),
                  modes: tuple[str, ...] = ("text", "text"),
                  labels: tuple[str | None, ...] = (None, "ii")) -> VerifiedRepresentation:
    pages = tuple(
        PageStatus(page=index, printed_label=labels[index - 1], mode=mode,
                   error="scan unreadable" if mode == "failed" else None)
        for index, mode in enumerate(modes, start=1)
    )
    coverage = PageCoverage(total_pages=len(modes), pages=pages)
    representation = Representation(
        representation_id="rep-1",
        source_id="src-1",
        parser_id="pdf-parser",
        parser_version="2.0",
        parser_settings_digest=sha256_hex(b"settings"),
        normalizer_version="norm-v1",
        hash_algorithm="sha256",
        byte_digest=representation_digest(page_texts),
        page_coverage=coverage,
        created_at="2026-09-28T12:00:00+00:00",
        revision=1,
    )
    source = SourceRecord(
        source_id="src-1",
        namespace="team-alpha",
        content_hash=sha256_hex(b"raw document bytes"),
        media_type="application/pdf",
        byte_size=len(b"raw document bytes"),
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
    return VerifiedRepresentation(
        source=source,
        representation=representation,
        source_bytes=b"raw document bytes",
        page_texts=page_texts,
    )


class TestSourceLocator:
    def test_each_kind_valid(self) -> None:
        for kind in ("pdf_page", "text_range", "html_block", "table_cell",
                     "sheet_cell", "image_region"):
            locator = make_locator(kind=kind)
            assert locator.kind == kind
            assert isinstance(locator.coordinates, tuple)

    def test_unknown_kind_refused(self) -> None:
        with pytest.raises(ValueError, match="unknown locator kind"):
            SourceLocator(kind="yaml_node", coordinates=(("path", "a"),))

    def test_irrelevant_keys_refused(self) -> None:
        with pytest.raises(ValueError, match="irrelevant"):
            SourceLocator(kind="pdf_page", coordinates=(("cell", "A1"), ("page", 1)))

    def test_missing_required_keys_refused(self) -> None:
        with pytest.raises(ValueError, match="missing required"):
            SourceLocator(kind="pdf_page", coordinates=(("printed_label", "iii"),))

    def test_unsorted_keys_refused(self) -> None:
        with pytest.raises(ValueError, match="sorted"):
            SourceLocator(kind="pdf_page", coordinates=(("printed_label", "iii"), ("page", 1)))

    def test_duplicate_keys_refused(self) -> None:
        with pytest.raises(ValueError, match="duplicate"):
            SourceLocator(kind="pdf_page", coordinates=(("page", 1), ("page", 2)))

    def test_bool_as_int_refused(self) -> None:
        with pytest.raises(ValueError, match="must be an int"):
            SourceLocator(kind="pdf_page", coordinates=(("page", True),))

    def test_zero_and_negative_ints_refused(self) -> None:
        with pytest.raises(ValueError):
            SourceLocator(kind="pdf_page", coordinates=(("page", 0),))
        with pytest.raises(ValueError):
            SourceLocator(
                kind="image_region",
                coordinates=(("frame", 1), ("height", 40), ("width", -1), ("x", 0), ("y", 0)),
            )

    def test_text_range_order_enforced(self) -> None:
        with pytest.raises(ValueError, match="line_end"):
            SourceLocator(kind="text_range", coordinates=(("line_end", 2), ("line_start", 5)))

    def test_sheet_cell_a1_regex(self) -> None:
        with pytest.raises(ValueError, match="A1"):
            SourceLocator(kind="sheet_cell", coordinates=(("cell", "B12:C12"), ("sheet", "S")))
        with pytest.raises(ValueError, match="A1"):
            SourceLocator(kind="sheet_cell", coordinates=(("cell", "0A"), ("sheet", "S")))

    def test_blank_optional_string_refused_but_empty_column_name_allowed(self) -> None:
        with pytest.raises(ValueError, match="printed_label"):
            SourceLocator(kind="pdf_page", coordinates=(("page", 1), ("printed_label", "  ")))
        locator = SourceLocator(
            kind="table_cell",
            coordinates=(("column", 1), ("column_name", ""), ("record", 1), ("table_id", "t")),
        )
        assert locator.coordinates[1] == ("column_name", "")

    def test_list_coordinates_refused(self) -> None:
        with pytest.raises(ValueError, match="must be a tuple"):
            SourceLocator(kind="pdf_page", coordinates=[("page", 1)])

    def test_immutable(self) -> None:
        locator = make_locator()
        with pytest.raises(Exception):
            locator.kind = "text_range"
        with pytest.raises(Exception):
            locator.coordinates = ()


class TestTextUnit:
    def test_unknown_status_refused(self) -> None:
        with pytest.raises(ValueError, match="status"):
            make_unit(status="summarized")

    def test_failed_requires_error(self) -> None:
        with pytest.raises(ValueError, match="error"):
            make_unit(status="failed")

    def test_non_failed_forbids_error(self) -> None:
        with pytest.raises(ValueError, match="error"):
            make_unit(error="boom")

    def test_empty_text_allowed(self) -> None:
        assert make_unit(text="").text == ""

    def test_immutable(self) -> None:
        unit = make_unit()
        with pytest.raises(Exception):
            unit.status = "failed"


class TestUnitCoverage:
    def test_valid(self) -> None:
        coverage = UnitCoverage(expected_unit_ids=("a", "b"), omissions=("b",))
        assert coverage.omissions == ("b",)

    def test_duplicate_ids_refused(self) -> None:
        with pytest.raises(ValueError, match="duplicate"):
            UnitCoverage(expected_unit_ids=("a", "a"), omissions=())

    def test_declared_input_order_preserved(self) -> None:
        assert UnitCoverage(expected_unit_ids=("b", "a"), omissions=()).expected_unit_ids == ("b", "a")

    def test_blank_id_refused(self) -> None:
        with pytest.raises(ValueError, match="non-blank"):
            UnitCoverage(expected_unit_ids=("",), omissions=())

    def test_blank_omission_refused(self) -> None:
        with pytest.raises(ValueError, match="non-blank"):
            UnitCoverage(expected_unit_ids=("a",), omissions=(" ",))

    def test_unextracted_material_can_be_disclosed(self) -> None:
        assert UnitCoverage(("a",), ("hidden sheet not assessed",)).omissions == ("hidden sheet not assessed",)


class TestRepresentationPayload:
    def test_unknown_version_refused(self) -> None:
        with pytest.raises(ValueError, match="unknown representation_schema_version"):
            RepresentationPayload(
                representation_schema_version=1,
                media_type="text/plain",
                units=(make_unit(),),
                coverage=UnitCoverage(("u:1",), ()),
                status="ready",
                warnings=(),
            )

    def test_ready_with_omissions_refused(self) -> None:
        with pytest.raises(ValueError, match="ready status disagrees"):
            make_payload(omissions=("u:1",), status="ready")

    def test_ready_with_zero_units_refused(self) -> None:
        with pytest.raises(ValueError, match="zero units"):
            make_payload(units=(), status="ready")

    def test_empty_native_document_ready_with_one_explicit_empty_unit(self) -> None:
        payload = make_payload(units=(make_unit(text=""),), status="ready")
        assert payload.status == "ready"

    def test_partial_requires_success_and_incompleteness(self) -> None:
        with pytest.raises(ValueError, match="at least one successful"):
            make_payload(
                units=(make_unit(status="failed", error="boom"),),
                status="partial",
                warnings=("w",),
            )
        with pytest.raises(ValueError, match="incomplete coverage or a warning"):
            make_payload(status="partial")

    def test_partial_with_failed_unit_and_success(self) -> None:
        payload = make_payload(
            units=(make_unit("u:1"), make_unit("u:2", status="failed", error="boom")),
            status="partial",
        )
        assert payload.status == "partial"

    def test_ocr_required_disagreement_refused(self) -> None:
        with pytest.raises(ValueError, match="ocr_required unit"):
            make_payload(status="ocr_required")
        with pytest.raises(ValueError, match="successful units"):
            make_payload(
                units=(make_unit(), make_unit("u:2", status="ocr_required")),
                status="ocr_required",
            )

    def test_conversion_and_unsupported_refuse_successful_units(self) -> None:
        for status in ("conversion_required", "unsupported_format"):
            with pytest.raises(ValueError, match="successful units"):
                make_payload(status=status)

    def test_failed_needs_warning_or_failed_unit(self) -> None:
        with pytest.raises(ValueError, match="warning or a failed unit"):
            make_payload(units=(), status="failed")
        payload = make_payload(units=(), status="failed", warnings=("parser exploded",))
        assert payload.status == "failed"
        payload = make_payload(units=(make_unit(status="failed", error="boom"),), status="failed")
        assert payload.status == "failed"

    def test_unit_ids_must_equal_expected_exactly(self) -> None:
        with pytest.raises(ValueError, match="expected_unit_ids"):
            RepresentationPayload(
                representation_schema_version=2,
                media_type="text/plain",
                units=(make_unit("u:2"),),
                coverage=UnitCoverage(("u:1",), ()),
                status="ready",
                warnings=(),
            )

    def test_list_warnings_refused(self) -> None:
        with pytest.raises(ValueError, match="warnings must be a tuple"):
            RepresentationPayload(
                representation_schema_version=2,
                media_type="text/plain",
                units=(make_unit(),),
                coverage=UnitCoverage(("u:1",), ()),
                status="ready",
                warnings=["w"],
            )

    def test_immutable(self) -> None:
        payload = make_payload()
        with pytest.raises(Exception):
            payload.status = "partial"


class TestCanonicalBytes:
    def test_roundtrip_canonical_deterministic(self) -> None:
        payload = make_payload()
        data = representation_payload_bytes(payload)
        assert data == representation_payload_bytes(payload)
        decoded = representation_payload_from_bytes(data)
        assert decoded == payload
        assert representation_payload_bytes(decoded) == data
        assert b"sort" not in data
        assert data.endswith(b"}")

    def test_canonical_uses_sorted_keys(self) -> None:
        data = representation_payload_bytes(make_payload()).decode("utf-8")
        assert data.index('"coverage"') < data.index('"media_type"')
        assert data.index('"media_type"') < data.index('"status"')

    def test_unicode_roundtrip(self) -> None:
        payload = make_payload(units=(make_unit(text="caf\u00e9 \u2014 na\u00efve \u4f60\u597d"),))
        decoded = representation_payload_from_bytes(representation_payload_bytes(payload))
        assert decoded.units[0].text == "caf\u00e9 \u2014 na\u00efve \u4f60\u597d"

    def test_unknown_version_bytes_refused(self) -> None:
        data = representation_payload_bytes(make_payload())
        mutated = data.replace(b'"representation_schema_version":2',
                               b'"representation_schema_version":3')
        with pytest.raises(ValueError, match="unknown representation_schema_version"):
            representation_payload_from_bytes(mutated)

    def test_duplicate_json_keys_refused(self) -> None:
        text = ('{"coverage":{"expected_unit_ids":["u:1"],"omissions":[]},'
                '"media_type":"text/plain","media_type":"text/plain",'
                '"representation_schema_version":2,'
                '"status":"ready","units":[],"warnings":[]}')
        with pytest.raises(ValueError, match="duplicate JSON key"):
            representation_payload_from_bytes(text.encode("utf-8"))

    def test_page_array_shape_refused(self) -> None:
        with pytest.raises(ValueError, match="payload"):
            representation_payload_from_bytes(b'["page one","page two"]')

    def test_digest_is_sha256_of_canonical(self) -> None:
        payload = make_payload()
        assert representation_payload_digest(payload) == sha256_hex(
            representation_payload_bytes(payload)
        )


class TestNativeRepresentation:
    def test_identity_deterministic(self) -> None:
        first = native_representation_identity(
            "team-alpha", sha256_hex(b"a"), sha256_hex(b"a"),
            parser_id="p", parser_version="1",
            parser_settings_digest=sha256_hex(b"s"), normalizer_version="n",
        )
        second = native_representation_identity(
            "team-alpha", sha256_hex(b"a"), sha256_hex(b"a"),
            parser_id="p", parser_version="1",
            parser_settings_digest=sha256_hex(b"s"), normalizer_version="n",
        )
        assert first == second and len(first) == 64

    def test_source_id_must_match(self) -> None:
        representation, _, _ = make_native(make_payload())

        with pytest.raises(ValueError, match="source_id"):
            NativeRepresentation(
                namespace=representation.namespace,
                source_id=source_identity(representation.namespace, sha256_hex(b"other")),
                source_digest=representation.source_digest,
                parsed_digest=representation.parsed_digest,
                parser_id=representation.parser_id,
                parser_version=representation.parser_version,
                parser_settings_digest=representation.parser_settings_digest,
                normalizer_version=representation.normalizer_version,
                payload_digest=representation.payload_digest,
                representation_id=representation.representation_id,
            )

    def test_representation_id_must_match(self) -> None:
        representation, _, _ = make_native(make_payload())
        with pytest.raises(ValueError, match="representation_id"):
            NativeRepresentation(
                namespace=representation.namespace,
                source_id=representation.source_id,
                source_digest=representation.source_digest,
                parsed_digest=representation.parsed_digest,
                parser_id=representation.parser_id,
                parser_version=representation.parser_version,
                parser_settings_digest=representation.parser_settings_digest,
                normalizer_version=representation.normalizer_version,
                payload_digest=representation.payload_digest,
                representation_id="0" * 64,
            )

    def test_digests_must_be_lowercase_hex(self) -> None:
        payload = make_payload()
        representation, _, _ = make_native(payload)
        with pytest.raises(ValueError, match="source_digest"):
            NativeRepresentation(
                namespace=representation.namespace,
                source_id=representation.source_id,
                source_digest=sha256_hex(b"a").upper(),
                parsed_digest=representation.parsed_digest,
                parser_id="p",
                parser_version="1",
                parser_settings_digest=representation.parser_settings_digest,
                normalizer_version="n",
                payload_digest=representation.payload_digest,
                representation_id=representation.representation_id,
            )


class TestVerifyNativeQuote:
    def make_verified_native(self) -> tuple[RepresentationPayload, NativeRepresentation, bytes, bytes]:
        text = "cafe\u0301 \u2014 na\u00efve quote"
        payload = make_payload(
            units=(make_unit("u:1", text=text),),
            media_type="application/pdf",
        )
        representation, source_bytes, parsed_bytes = make_native(payload)
        return payload, representation, source_bytes, parsed_bytes

    def test_exact_unicode_quote_passes(self) -> None:
        payload, representation, source_bytes, parsed_bytes = self.make_verified_native()
        verify_native_quote(
            namespace=representation.namespace,
            source_bytes=source_bytes,
            parsed_bytes=parsed_bytes,
            representation=representation,
            payload=payload,
            unit_id="u:1",
            locator=payload.units[0].locator,
            char_start=0,
            char_end=len("cafe\u0301"),
            quote="cafe\u0301",
        )

    def test_wrong_quote_refused(self) -> None:
        payload, representation, source_bytes, parsed_bytes = self.make_verified_native()
        with pytest.raises(ValueError, match="quote does not match"):
            verify_native_quote(
                namespace=representation.namespace,
                source_bytes=source_bytes,
                parsed_bytes=parsed_bytes,
                representation=representation,
                payload=payload,
                unit_id="u:1",
                locator=payload.units[0].locator,
                char_start=0,
                char_end=2,
                quote="na",
            )

    def test_wrong_locator_refused(self) -> None:
        payload, representation, source_bytes, parsed_bytes = self.make_verified_native()
        with pytest.raises(ValueError, match="locator"):
            verify_native_quote(
                namespace=representation.namespace,
                source_bytes=source_bytes,
                parsed_bytes=parsed_bytes,
                representation=representation,
                payload=payload,
                unit_id="u:1",
                locator=make_locator(kind="text_range"),
                char_start=0,
                char_end=1,
                quote=payload.units[0].text[0],
            )

    def test_foreign_namespace_refused(self) -> None:
        payload, representation, source_bytes, parsed_bytes = self.make_verified_native()
        with pytest.raises(ValueError, match="namespace does not match"):
            verify_native_quote(
                namespace="team-beta",
                source_bytes=source_bytes,
                parsed_bytes=parsed_bytes,
                representation=representation,
                payload=payload,
                unit_id="u:1",
                locator=payload.units[0].locator,
                char_start=0,
                char_end=1,
                quote=payload.units[0].text[0],
            )

    def test_tampered_source_refused(self) -> None:
        payload, representation, source_bytes, parsed_bytes = self.make_verified_native()
        with pytest.raises(ValueError, match="source_bytes"):
            verify_native_quote(
                namespace=representation.namespace,
                source_bytes=b"tampered",
                parsed_bytes=parsed_bytes,
                representation=representation,
                payload=payload,
                unit_id="u:1",
                locator=payload.units[0].locator,
                char_start=0,
                char_end=1,
                quote=payload.units[0].text[0],
            )

    def test_tampered_payload_refused(self) -> None:
        payload, representation, source_bytes, parsed_bytes = self.make_verified_native()
        other = make_payload(
            units=(make_unit("u:1", text="changed"),),
            media_type="application/pdf",
        )
        with pytest.raises(ValueError, match="payload digest"):
            verify_native_quote(
                namespace=representation.namespace,
                source_bytes=source_bytes,
                parsed_bytes=parsed_bytes,
                representation=representation,
                payload=other,
                unit_id="u:1",
                locator=payload.units[0].locator,
                char_start=0,
                char_end=1,
                quote="c",
            )

    def test_conversion_lineage_refused(self) -> None:
        payload = make_payload()
        converted = sha256_hex(b"converted text")
        source_digest = sha256_hex(b"native bytes")

        representation = NativeRepresentation(
            namespace="team-alpha",
            source_id=source_identity("team-alpha", source_digest),
            source_digest=source_digest,
            parsed_digest=converted,
            parser_id="pdf-parser",
            parser_version="2.0",
            parser_settings_digest=sha256_hex(b"settings"),
            normalizer_version="norm-v1",
            payload_digest=representation_payload_digest(payload),
            representation_id=native_representation_identity(
                "team-alpha",
                source_digest,
                converted,
                parser_id="pdf-parser",
                parser_version="2.0",
                parser_settings_digest=sha256_hex(b"settings"),
                normalizer_version="norm-v1",
            ),
        )
        with pytest.raises(ValueError, match="conversion lineage required"):
            verify_native_quote(
                namespace="team-alpha",
                source_bytes=b"native bytes",
                parsed_bytes=b"converted bytes",
                representation=representation,
                payload=payload,
                unit_id="u:1",
                locator=payload.units[0].locator,
                char_start=0,
                char_end=1,
                quote=payload.units[0].text[0],
            )

    def test_bool_offsets_refused(self) -> None:
        payload, representation, source_bytes, parsed_bytes = self.make_verified_native()
        with pytest.raises(ValueError, match="char_start must be an int"):
            verify_native_quote(
                namespace=representation.namespace,
                source_bytes=source_bytes,
                parsed_bytes=parsed_bytes,
                representation=representation,
                payload=payload,
                unit_id="u:1",
                locator=payload.units[0].locator,
                char_start=True,
                char_end=2,
                quote=payload.units[0].text[0:2],
            )

    def test_empty_quote_refused(self) -> None:
        payload, representation, source_bytes, parsed_bytes = self.make_verified_native()
        with pytest.raises(ValueError, match="quote must be non-empty"):
            verify_native_quote(
                namespace=representation.namespace,
                source_bytes=source_bytes,
                parsed_bytes=parsed_bytes,
                representation=representation,
                payload=payload,
                unit_id="u:1",
                locator=payload.units[0].locator,
                char_start=0,
                char_end=1,
                quote="",
            )

    def test_missing_unit_refused(self) -> None:
        payload, representation, source_bytes, parsed_bytes = self.make_verified_native()
        with pytest.raises(ValueError, match="not present"):
            verify_native_quote(
                namespace=representation.namespace,
                source_bytes=source_bytes,
                parsed_bytes=parsed_bytes,
                representation=representation,
                payload=payload,
                unit_id="u:404",
                locator=payload.units[0].locator,
                char_start=0,
                char_end=1,
                quote=payload.units[0].text[0],
            )


class TestPdfPayloadBridge:
    def test_all_text_pages_ready_with_printed_labels(self) -> None:
        verified = make_verified()
        payload = pdf_payload(verified)
        assert payload.status == "ready"
        assert payload.representation_schema_version == 2
        assert payload.coverage.expected_unit_ids == ("page:1", "page:2")
        assert payload.coverage.omissions == ()
        assert payload.units[1].locator.coordinates == (("page", 2), ("printed_label", "ii"))

    def test_mixed_failed_and_ocr_partial_retains_coverage(self) -> None:
        verified = make_verified(
            page_texts=("good text", "", "mostly readable"),
            modes=("text", "failed", "ocr_required"),
            labels=(None, "ii", None),
        )
        payload = pdf_payload(verified)
        assert payload.status == "partial"
        assert payload.coverage.expected_unit_ids == ("page:1", "page:2", "page:3")
        assert payload.units[1].status == "failed"
        assert payload.units[1].error == "scan unreadable"
        assert payload.units[2].status == "ocr_required"
        assert payload.warnings

    def test_failed_page_citation_refused(self) -> None:
        verified = make_verified(
            page_texts=("good text", "broken"),
            modes=("text", "failed"),
            labels=(None, None),
        )
        payload = pdf_payload(verified)
        failed_unit = payload.units[1]
        source_bytes = verified.source_bytes
        parsed_bytes = source_bytes

        namespace = verified.source.namespace
        source_digest = verified.source.content_hash
        parsed_digest = sha256_hex(parsed_bytes)
        representation = NativeRepresentation(
            namespace=namespace,
            source_id=source_identity(namespace, source_digest),
            source_digest=source_digest,
            parsed_digest=parsed_digest,
            parser_id="pdf-parser",
            parser_version="2.0",
            parser_settings_digest=sha256_hex(b"settings"),
            normalizer_version="norm-v1",
            payload_digest=representation_payload_digest(payload),
            representation_id=native_representation_identity(
                namespace,
                source_digest,
                parsed_digest,
                parser_id="pdf-parser",
                parser_version="2.0",
                parser_settings_digest=sha256_hex(b"settings"),
                normalizer_version="norm-v1",
            ),
        )
        with pytest.raises(ValueError, match="cannot support a citation"):
            verify_native_quote(
                namespace=namespace,
                source_bytes=source_bytes,
                parsed_bytes=parsed_bytes,
                representation=representation,
                payload=payload,
                unit_id=failed_unit.unit_id,
                locator=failed_unit.locator,
                char_start=0,
                char_end=3,
                quote=failed_unit.text[0:3],
            )

    def test_failed_and_ocr_required_without_success_prefers_failed(self) -> None:
        verified = make_verified(
            page_texts=("", ""),
            modes=("failed", "ocr_required"),
            labels=(None, None),
        )
        payload = pdf_payload(verified)
        assert payload.status == "failed"
        assert payload.coverage.expected_unit_ids == ("page:1", "page:2")

    def test_all_ocr_required_status(self) -> None:
        verified = make_verified(
            page_texts=("", "", ),
            modes=("ocr_required", "ocr_required"),
            labels=(None, None),
        )
        payload = pdf_payload(verified)
        assert payload.status == "ocr_required"

    def test_bridge_does_not_mutate_source_dto(self) -> None:
        verified = make_verified()
        original_digest = verified.representation.byte_digest
        payload = pdf_payload(verified)
        assert verified.representation.byte_digest == original_digest
        assert payload.units[0].text == verified.page_texts[0]
