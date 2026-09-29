"""Tests for bounded pure native parser adapters and parse_document routing."""

import hashlib

import pytest

from menhir.domain.document_representation import (
    NativeRepresentation,
    RepresentationPayload,
    SourceLocator,
    TextUnit,
    UnitCoverage,
    native_representation_identity,
    representation_payload_bytes,
    representation_payload_digest,
    representation_payload_from_bytes,
    source_identity,
    verify_native_quote,
)
from menhir.services.document_parsers import (
    DelimitedTextParser,
    NativeTextParser,
    StaticHtmlParser,
    parse_document,
)


def ids_of(payload: RepresentationPayload) -> list[str]:
    return [unit.unit_id for unit in payload.units]


def successful(payload: RepresentationPayload) -> list[TextUnit]:
    return [unit for unit in payload.units if unit.status in ("text", "ocr")]


def roundtrip(payload: RepresentationPayload) -> RepresentationPayload:
    return representation_payload_from_bytes(representation_payload_bytes(payload))


class _FakePdfParser:
    parser_id = "fake-pdf"
    parser_version = "9"

    def __init__(self, media_type: str = "application/pdf") -> None:
        self._media_type = media_type

    def parse(
        self,
        source_bytes: bytes,
        *,
        media_type: str,
        settings: tuple[tuple[str, str], ...],
    ) -> RepresentationPayload:
        unit = TextUnit(
            unit_id="page:1",
            text="pdf text",
            locator=SourceLocator(kind="pdf_page", coordinates=(("page", 1),)),
            status="text",
        )
        return RepresentationPayload(
            representation_schema_version=2,
            media_type=self._media_type,
            units=(unit,),
            coverage=UnitCoverage(expected_unit_ids=("page:1",), omissions=()),
            status="ready",
            warnings=(),
        )


class TestValidationAndLimits:
    def test_rejects_str_source(self) -> None:
        with pytest.raises(ValueError):
            NativeTextParser().parse("text", media_type="text/plain")

    def test_accepts_bytearray(self) -> None:
        payload = NativeTextParser().parse(bytearray(b"hello"), media_type="text/plain")
        assert payload.status == "ready"
        assert payload.units[0].text == "hello"

    def test_oversize_source_raises_before_parsing(self) -> None:
        parser = NativeTextParser(max_source_bytes=4)
        with pytest.raises(ValueError):
            parser.parse(b"toolong", media_type="text/plain")

    def test_constructor_rejects_non_positive(self) -> None:
        with pytest.raises(ValueError):
            NativeTextParser(max_source_bytes=0)
        with pytest.raises(ValueError):
            StaticHtmlParser(max_units=-1)
        with pytest.raises(ValueError):
            DelimitedTextParser(max_units=True)

    def test_settings_must_be_sorted_unique_string_pairs(self) -> None:
        parser = NativeTextParser()
        bad_cases = [
            (("encoding", "utf-8"), ("encoding", "utf-8")),
            (("z", "1"), ("a", "2")),
            (("a", 1)),
            (("a", "1", "b")),
        ]
        for settings in bad_cases:
            if not isinstance(settings, tuple):
                settings = (settings,)
            with pytest.raises(ValueError):
                parser.parse(b"x", media_type="text/plain", settings=settings)

    def test_unknown_setting_rejected_before_parsing(self) -> None:
        with pytest.raises(ValueError):
            NativeTextParser().parse(
                b"not even looked at",
                media_type="text/plain",
                settings=(("charset", "utf-8"),),
            )

    def test_encoding_must_be_exact_utf8(self) -> None:
        with pytest.raises(ValueError):
            NativeTextParser().parse(
                b"x",
                media_type="text/plain",
                settings=(("encoding", "latin-1"),),
            )
        payload = NativeTextParser().parse(
            b"x",
            media_type="text/plain",
            settings=(("encoding", "utf-8"),),
        )
        assert payload.status == "ready"

    def test_header_setting_value_validated_for_csv(self) -> None:
        with pytest.raises(ValueError):
            DelimitedTextParser().parse(
                b"a\n",
                media_type="text/csv",
                settings=(("header", "maybe"),),
            )

    def test_unsupported_media_returns_unsupported_format(self) -> None:
        payload = NativeTextParser().parse(b"{}", media_type="application/json")
        assert payload.status == "unsupported_format"
        assert successful(payload) == []
        assert payload.warnings


class TestBinaryAndDecodeFailures:
    @pytest.mark.parametrize(
        "data",
        [
            b"a\x00b",
            b"%PDF-1.7 fake",
            b"PK\x03\x04 zip bytes",
        ],
    )
    def test_binary_signatures_fail(self, data: bytes) -> None:
        payload = NativeTextParser().parse(data, media_type="text/plain")
        assert payload.status == "failed"
        assert successful(payload) == []
        assert payload.warnings

    def test_invalid_utf8_fails(self) -> None:
        payload = NativeTextParser().parse(b"caf\xe9", media_type="text/plain")
        assert payload.status == "failed"
        assert successful(payload) == []
        assert payload.warnings

    def test_invalid_utf8_csv_fails(self) -> None:
        payload = DelimitedTextParser().parse(b"a\xffb\n", media_type="text/csv")
        assert payload.status == "failed"
        assert successful(payload) == []

    def test_signature_mismatch_html_fails(self) -> None:
        payload = StaticHtmlParser().parse(b"%PDF-not-html", media_type="text/html")
        assert payload.status == "failed"
        assert successful(payload) == []


class TestNativeTextParser:
    def test_exact_text_with_unicode_and_newlines(self) -> None:
        data = "caf\u00e9 \u2014 na\u00efve \u4e16\u754c\r\nsecond\rthird\nlast".encode("utf-8")
        payload = NativeTextParser().parse(data, media_type="text/plain")
        assert payload.status == "ready"
        assert payload.representation_schema_version == 2
        unit = payload.units[0]
        assert unit.unit_id == "text:1"
        assert unit.text == "caf\u00e9 \u2014 na\u00efve \u4e16\u754c\r\nsecond\rthird\nlast"
        coordinates = dict(unit.locator.coordinates)
        assert coordinates["line_start"] == 1
        assert coordinates["line_end"] == 4
        assert payload.media_type == "text/plain"

    def test_markdown_media_supported(self) -> None:
        payload = NativeTextParser().parse(b"# title\n", media_type="text/markdown")
        assert payload.status == "ready"

    def test_bom_preserved_as_ufeff(self) -> None:
        payload = NativeTextParser().parse(b"\xef\xbb\xbflead", media_type="text/plain")
        assert payload.units[0].text == "\ufefflead"

    def test_empty_file_one_explicit_empty_unit(self) -> None:
        payload = NativeTextParser().parse(b"", media_type="text/plain")
        assert payload.status == "ready"
        assert ids_of(payload) == ["text:1"]
        assert payload.units[0].text == ""

    def test_newline_only_file_counts_lines(self) -> None:
        payload = NativeTextParser().parse(b"\r\n\r\n", media_type="text/plain")
        coordinates = dict(payload.units[0].locator.coordinates)
        assert coordinates["line_end"] == 3

    def test_deterministic_and_canonical_roundtrip(self) -> None:
        data = "a\r\nb".encode("utf-8")
        first = NativeTextParser().parse(data, media_type="text/plain")
        second = NativeTextParser().parse(data, media_type="text/plain")
        assert representation_payload_digest(first) == representation_payload_digest(second)
        assert roundtrip(first) == first

    def test_first_and_last_quotes_verified(self) -> None:
        data = "first|l\u00e1st".encode("utf-8")
        parser = NativeTextParser()
        payload = parser.parse(data, media_type="text/plain")
        settings_digest = hashlib.sha256(b"").hexdigest()
        representation = NativeRepresentation(
            namespace="team-alpha",
            source_id=source_identity("team-alpha", hashlib.sha256(data).hexdigest()),
            source_digest=hashlib.sha256(data).hexdigest(),
            parsed_digest=hashlib.sha256(data).hexdigest(),
            parser_id=parser.parser_id,
            parser_version=parser.parser_version,
            parser_settings_digest=settings_digest,
            normalizer_version="none-v1",
            payload_digest=representation_payload_digest(payload),
            representation_id=native_representation_identity(
                "team-alpha",
                hashlib.sha256(data).hexdigest(),
                hashlib.sha256(data).hexdigest(),
                parser_id=parser.parser_id,
                parser_version=parser.parser_version,
                parser_settings_digest=settings_digest,
                normalizer_version="none-v1",
            ),
        )
        verify_native_quote(
            namespace="team-alpha",
            source_bytes=data,
            parsed_bytes=data,
            representation=representation,
            payload=payload,
            unit_id="text:1",
            locator=payload.units[0].locator,
            char_start=0,
            char_end=5,
            quote="first",
        )
        verify_native_quote(
            namespace="team-alpha",
            source_bytes=data,
            parsed_bytes=data,
            representation=representation,
            payload=payload,
            unit_id="text:1",
            locator=payload.units[0].locator,
                char_start=6,
                char_end=10,
                quote="l\u00e1st",
        )
        with pytest.raises(ValueError):
            verify_native_quote(
                namespace="team-alpha",
                source_bytes=data,
                parsed_bytes=data,
                representation=representation,
                payload=payload,
                unit_id="text:1",
                locator=payload.units[0].locator,
                char_start=0,
                char_end=5,
                quote="wrong",
            )


class TestStaticHtmlParser:
    def test_blocks_in_order_with_entities_and_whitespace(self) -> None:
        html = (
            b"<html><body>\n  <p>Caf\xc3\xa9 &amp; bar</p>\n  <p>second</p>\n"
            b"  tail text\n</body></html>"
        )
        payload = StaticHtmlParser().parse(html, media_type="text/html")
        assert payload.status == "ready"
        texts = [unit.text for unit in payload.units]
        assert texts.index("Caf\u00e9 & bar") < texts.index("second")
        assert any(text.strip() == "tail text" for text in texts)
        block_ids = ids_of(payload)
        assert block_ids[0] == "html-block:1"
        assert block_ids == sorted(block_ids, key=lambda name: int(name.split(":")[1]))

    def test_deterministic_ordinals_not_html_ids(self) -> None:
        html = b'<p id="z">one</p><p id="a">two</p>'
        first = StaticHtmlParser().parse(html, media_type="text/html")
        second = StaticHtmlParser().parse(html, media_type="text/html")
        assert first == second
        assert ids_of(first) == ["html-block:1", "html-block:2"]

    def test_table_cells_with_header_text_and_empty_cell(self) -> None:
        html = (
            b"<table><tr><th>Name</th><th>Price</th></tr>"
            b"<tr><td>alpha</td><td></td></tr></table>"
        )
        payload = StaticHtmlParser().parse(html, media_type="text/html")
        assert payload.status == "ready"
        cells = {unit.unit_id: unit for unit in payload.units}
        assert "table:1:record:1:column:1" in cells
        assert cells["table:1:record:1:column:1"].text == "Name"
        assert cells["table:1:record:2:column:1"].text == "alpha"
        assert cells["table:1:record:2:column:2"].text == ""
        for unit in cells.values():
            assert unit.locator.kind == "table_cell"

    def test_inline_tags_buffered_into_one_cell(self) -> None:
        html = b"<table><tr><td>a <b>bold</b> c</td></tr></table>"
        payload = StaticHtmlParser().parse(html, media_type="text/html")
        cells = [unit for unit in payload.units if unit.locator.kind == "table_cell"]
        assert len(cells) == 1
        assert cells[0].text == "a bold c"

    def test_script_and_style_omitted_partial(self) -> None:
        html = b"<p>visible</p><script>var x = 1;</script><style>.a{}</style>"
        payload = StaticHtmlParser().parse(html, media_type="text/html")
        assert payload.status == "partial"
        assert [unit.text for unit in successful(payload)] == ["visible"]
        assert payload.coverage.omissions

    def test_script_only_fails(self) -> None:
        payload = StaticHtmlParser().parse(
            b"<html><body><script>only()</script></body></html>",
            media_type="text/html",
        )
        assert payload.status == "failed"
        assert successful(payload) == []
        assert payload.warnings

    def test_comments_omitted(self) -> None:
        payload = StaticHtmlParser().parse(
            b"<p>text</p><!-- hidden note -->",
            media_type="text/html",
        )
        assert payload.status == "partial"
        assert any("comment" in omission for omission in payload.coverage.omissions)

    def test_empty_input_one_explicit_empty_block(self) -> None:
        payload = StaticHtmlParser().parse(b"", media_type="text/html")
        assert payload.status == "ready"
        assert ids_of(payload) == ["html-block:1"]
        assert payload.units[0].text == ""

    def test_nested_tables_refused(self) -> None:
        html = b"<table><tr><td><table><tr><td>deep</td></tr></table></td></tr></table>"
        payload = StaticHtmlParser().parse(html, media_type="text/html")
        assert payload.status == "failed"
        assert successful(payload) == []
        assert "nested" in " ".join(payload.warnings)

    def test_rowspan_colspan_partial(self) -> None:
        html = b'<table><tr><td rowspan="2">span</td><td>other</td></tr></table>'
        payload = StaticHtmlParser().parse(html, media_type="text/html")
        assert payload.status == "partial"
        assert successful(payload)
        assert payload.coverage.omissions

    def test_unclosed_cell_flushed_with_warning(self) -> None:
        html = b"<table><tr><td>never closed"
        payload = StaticHtmlParser().parse(html, media_type="text/html")
        assert payload.status == "partial"
        cells = [unit for unit in payload.units if unit.locator.kind == "table_cell"]
        assert len(cells) == 1
        assert cells[0].text == "never closed"
        assert payload.warnings

    def test_void_and_self_closing_tags_supported(self) -> None:
        html = b"<p>before</p><br><p>after</p><img src=x><p>last</p>"
        payload = StaticHtmlParser().parse(html, media_type="text/html")
        assert payload.status == "partial"
        assert any("<img>" in reason for reason in payload.coverage.omissions)
        assert len(successful(payload)) >= 3

    def test_more_than_ten_blocks_order_preserved(self) -> None:
        html = b"".join(f"<p>block-{index}</p>".encode("ascii") for index in range(12))
        payload = StaticHtmlParser().parse(html, media_type="text/html")
        texts = [unit.text for unit in payload.units]
        assert texts == [f"block-{index}" for index in range(12)]


class TestDelimitedTextParser:
    def test_header_cells_emitted_and_column_names_attached(self) -> None:
        payload = DelimitedTextParser().parse(b"name,price\nalpha,1.50\n", media_type="text/csv")
        assert payload.status == "ready"
        cells = {unit.unit_id: unit for unit in payload.units}
        assert cells["record:1:column:1"].text == "name"
        assert dict(cells["record:1:column:1"].locator.coordinates)["column_name"] == "name"
        assert dict(cells["record:2:column:2"].locator.coordinates)["column_name"] == "price"
        assert cells["record:2:column:2"].text == "1.50"

    def test_header_absent_omits_column_name(self) -> None:
        payload = DelimitedTextParser().parse(
            b"alpha,1.50\n",
            media_type="text/csv",
            settings=(("header", "absent"),),
        )
        assert payload.status == "ready"
        for unit in payload.units:
            keys = dict(unit.locator.coordinates)
            assert "column_name" not in keys

    def test_duplicate_headers_allowed(self) -> None:
        payload = DelimitedTextParser().parse(b"v,v\na,b\n", media_type="text/csv")
        cells = {unit.unit_id: unit for unit in payload.units}
        assert dict(cells["record:2:column:1"].locator.coordinates)["column_name"] == "v"
        assert dict(cells["record:2:column:2"].locator.coordinates)["column_name"] == "v"

    def test_tsv_delimiter(self) -> None:
        payload = DelimitedTextParser().parse(b"a\tb\nc\td\n", media_type="text/tab-separated-values")
        cells = {unit.unit_id: unit for unit in payload.units}
        assert cells["record:2:column:2"].text == "d"

    def test_quoted_multiline_and_crlf(self) -> None:
        payload = DelimitedTextParser().parse(b"a,b\r\n\"line1\nline2\",z\r\n", media_type="text/csv")
        cells = {unit.unit_id: unit for unit in payload.units}
        assert cells["record:2:column:1"].text == "line1\nline2"

    def test_blank_cells_preserved(self) -> None:
        payload = DelimitedTextParser().parse(b"a,b,c\nx,,z\n", media_type="text/csv")
        cells = {unit.unit_id: unit for unit in payload.units}
        assert cells["record:2:column:2"].text == ""

    def test_blank_record_distinct_from_one_empty_cell(self) -> None:
        blank = DelimitedTextParser().parse(b"a,b\n\nc,d\n", media_type="text/csv")
        assert "record:2:empty" in ids_of(blank)
        assert all(unit.locator.kind == "text_range"
                   for unit in blank.units if unit.unit_id == "record:2:empty")
        one_empty = DelimitedTextParser().parse(b'a,b\n""\nc,d\n', media_type="text/csv")
        assert "record:2:column:1" in ids_of(one_empty)
        assert "record:2:empty" not in ids_of(one_empty)

    def test_blank_record_line_numbers_from_reader(self) -> None:
        payload = DelimitedTextParser().parse(b"a,b\n\nc,d\n", media_type="text/csv")
        blank = next(unit for unit in payload.units if unit.unit_id == "record:2:empty")
        coordinates = dict(blank.locator.coordinates)
        assert coordinates["line_start"] == 2
        assert coordinates["line_end"] == 2

    def test_record_10_order_after_record_9(self) -> None:
        data = b"h\n" + b"".join(b"row%d\n" % index for index in range(1, 11))
        payload = DelimitedTextParser().parse(data, media_type="text/csv")
        assert ids_of(payload)[-1] == "record:11:column:1"
        assert ids_of(payload).index("record:9:column:1") < ids_of(payload).index("record:10:column:1")

    def test_last_row_without_trailing_newline(self) -> None:
        payload = DelimitedTextParser().parse(b"a,b\nx,y", media_type="text/csv")
        assert ids_of(payload)[-1] == "record:2:column:2"
        assert payload.units[-1].text == "y"

    def test_monetary_and_decimal_strings_verbatim(self) -> None:
        payload = DelimitedTextParser().parse(
            b'price,note\n"$1,234.56"," 0012 "\n',
            media_type="text/csv",
        )
        cells = {unit.unit_id: unit for unit in payload.units}
        assert cells["record:2:column:1"].text == "$1,234.56"
        assert cells["record:2:column:2"].text == " 0012 "

    def test_ragged_row_partial_no_fabrication(self) -> None:
        payload = DelimitedTextParser().parse(b"a,b,c\nx\n", media_type="text/csv")
        assert payload.status == "partial"
        assert ids_of(payload) == ["record:1:column:1", "record:1:column:2",
                                   "record:1:column:3", "record:2:column:1"]
        assert payload.units[-1].text == "x"
        assert payload.coverage.omissions
        assert payload.warnings

    def test_malformed_csv_fails_without_prefix_units(self) -> None:
        payload = DelimitedTextParser().parse(b'a,b\n"unterminated\n', media_type="text/csv")
        assert payload.status == "failed"
        assert successful(payload) == []

    def test_entirely_empty_input_empty_file_unit(self) -> None:
        payload = DelimitedTextParser().parse(b"", media_type="text/csv")
        assert payload.status == "ready"
        assert ids_of(payload) == ["empty-file"]
        assert payload.units[0].text == ""

    def test_deterministic(self) -> None:
        data = b"a,b\n1,2\n"
        first = DelimitedTextParser().parse(data, media_type="text/csv")
        second = DelimitedTextParser().parse(data, media_type="text/csv")
        assert first == second

    def test_csv_field_size_limit_not_mutated(self) -> None:
        import csv

        before = csv.field_size_limit()
        DelimitedTextParser().parse(b'a,b\n"x,y",z\n', media_type="text/csv")
        assert csv.field_size_limit() == before


class TestParseDocumentRouting:
    def test_text_routes_to_native(self) -> None:
        payload = parse_document(b"hello", media_type="text/plain")
        assert payload.status == "ready"
        assert payload.units[0].unit_id == "text:1"

    def test_html_and_csv_route(self) -> None:
        assert parse_document(b"<p>x</p>", media_type="text/html").status == "ready"
        payload = parse_document(b"a,b\n1,2\n", media_type="text/csv")
        assert payload.status == "ready"

    def test_pdf_without_parser_fails(self) -> None:
        payload = parse_document(b"%PDF-fake", media_type="application/pdf")
        assert payload.status == "failed"
        assert successful(payload) == []
        assert any("PDF parser not configured" in warning for warning in payload.warnings)

    def test_pdf_with_injected_parser(self) -> None:
        payload = parse_document(
            b"%PDF-fake",
            media_type="application/pdf",
            pdf_parser=_FakePdfParser(),
        )
        assert payload.status == "ready"
        assert payload.units[0].unit_id == "page:1"

    def test_pdf_parser_wrong_media_rejected(self) -> None:
        with pytest.raises(ValueError):
            parse_document(
                b"%PDF-fake",
                media_type="application/pdf",
                pdf_parser=_FakePdfParser(media_type="text/html"),
            )

    def test_office_media_conversion_required(self) -> None:
        media_types = [
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.oasis.opendocument.text",
            "application/vnd.oasis.opendocument.spreadsheet",
            "application/msword",
            "application/vnd.ms-excel",
            "image/png",
            "image/jpeg",
            "image/tiff",
        ]
        for media_type in media_types:
            payload = parse_document(b"zzzz", media_type=media_type)
            assert payload.status == "conversion_required", media_type
            assert successful(payload) == []
            assert payload.warnings

    def test_unknown_media_unsupported(self) -> None:
        payload = parse_document(b"zzzz", media_type="application/x-mystery")
        assert payload.status == "unsupported_format"
        assert successful(payload) == []
        assert payload.warnings

    def test_no_network_use(self) -> None:
        import socket

        original = socket.socket
        socket.socket = lambda *args, **kwargs: pytest.fail("network attempted")  # type: ignore[assignment]
        try:
            parse_document(b"a,b\n1,2\n", media_type="text/csv")
            parse_document(b"<p>x</p>", media_type="text/html")
            parse_document(b"text", media_type="text/plain")
        finally:
            socket.socket = original
