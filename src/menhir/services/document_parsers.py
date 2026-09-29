"""Bounded pure native parser adapters producing schema-v2 representation payloads.

Standard library only: no network, no installed parsers, no converters, no
filesystem or graph access. These are internal parsing adapters for the
document representation contract, not a public ingest API.

Static-decoded-text semantics: the HTML adapter renders nothing. It emits the
statically decoded text nodes of the supplied frozen bytes only. Hidden text,
CSS-applied visibility, layout, scripting and any browser-like rendering are
out of scope and never claimed. No newline or Unicode normalization is
performed on native text: UTF-8 characters and line endings are preserved,
including a leading BOM kept as U+FEFF. HTML character references and CSV quoting
are decoded according to those formats; neither adapter claims rendered layout.
"""

from __future__ import annotations

import csv
import io
from html.parser import HTMLParser

from menhir.domain.document_representation import (
    REPRESENTATION_SCHEMA_VERSION,
    ParserAdapter,
    RepresentationPayload,
    SourceLocator,
    TextUnit,
    UnitCoverage,
)

__all__ = [
    "NativeTextParser",
    "StaticHtmlParser",
    "DelimitedTextParser",
    "parse_document",
]

_DEFAULT_MAX_SOURCE_BYTES = 16 * 1024 * 1024
_DEFAULT_MAX_UNITS = 100000

_TEXT_MEDIA: frozenset[str] = frozenset({"text/plain", "text/markdown"})
_CSV_MEDIA: frozenset[str] = frozenset({"text/csv", "text/tab-separated-values"})

_PDF_SIGNATURE = b"%PDF-"
_ZIP_SIGNATURE = b"PK\x03\x04"

_OFFICE_MEDIA: tuple[str, ...] = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.oasis.opendocument.text",
    "application/vnd.oasis.opendocument.spreadsheet",
    "application/msword",
    "application/vnd.ms-excel",
)
_IMAGE_MEDIA: tuple[str, ...] = ("image/png", "image/jpeg", "image/tiff")

_VOID_TAGS: frozenset[str] = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
})
_EXCLUDED_TAGS: frozenset[str] = frozenset({"script", "style", "template"})
_NON_TEXT_TAGS: frozenset[str] = frozenset({
    "img", "input", "iframe", "object", "embed", "canvas", "audio", "video",
})


class _LimitExceeded(Exception):
    """Internal signal that the configured unit budget was exhausted."""


def _positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int")
    return value


def _validated_settings(settings: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    if not isinstance(settings, tuple):
        raise ValueError("settings must be a tuple of (key, value) string pairs")
    previous_key: str | None = None
    for index, pair in enumerate(settings):
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise ValueError(f"settings[{index}] must be a (key, value) tuple pair")
        key, value = pair
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError(f"settings[{index}] key and value must be strings")
        if previous_key is not None:
            if key == previous_key:
                raise ValueError(f"settings contains duplicate key {key!r}")
            if key < previous_key:
                raise ValueError("settings keys must be sorted ascending by key")
        previous_key = key
    return settings


def _payload(
    media_type: str,
    units: list[TextUnit],
    omissions: list[str],
    status: str,
    warnings: list[str],
) -> RepresentationPayload:
    return RepresentationPayload(
        representation_schema_version=REPRESENTATION_SCHEMA_VERSION,
        media_type=media_type,
        units=tuple(units),
        coverage=UnitCoverage(
            expected_unit_ids=tuple(unit.unit_id for unit in units),
            omissions=tuple(omissions),
        ),
        status=status,
        warnings=tuple(warnings),
    )


def _failed_payload(media_type: str, warning: str) -> RepresentationPayload:
    return _payload(media_type, [], [], "failed", [warning])


def _unsupported_payload(media_type: str) -> RepresentationPayload:
    return _payload(
        media_type,
        [],
        [],
        "unsupported_format",
        [f"declared media type {media_type!r} is not supported by this parser"],
    )


def _text_range_locator(line_start: int, line_end: int) -> SourceLocator:
    return SourceLocator(
        kind="text_range",
        coordinates=(("line_end", line_end), ("line_start", line_start)),
    )


class _BaseNativeParser:
    """Shared bounded validation for pure native parsers."""

    parser_id: str = "menhir-native-base"
    parser_version: str = "1"
    _SUPPORTED_MEDIA: frozenset[str] = frozenset()
    _ALLOWED_SETTINGS: frozenset[str] = frozenset({"encoding"})

    def __init__(
        self,
        max_source_bytes: int = _DEFAULT_MAX_SOURCE_BYTES,
        max_units: int = _DEFAULT_MAX_UNITS,
    ) -> None:
        self._max_source_bytes = _positive_int("max_source_bytes", max_source_bytes)
        self._max_units = _positive_int("max_units", max_units)

    def parse(
        self,
        source_bytes: bytes,
        *,
        media_type: str,
        settings: tuple[tuple[str, str], ...] = (),
    ) -> RepresentationPayload:
        data = self._validated_source(source_bytes)
        checked_settings = _validated_settings(settings)
        self._validated_setting_keys(checked_settings)
        if not isinstance(media_type, str) or not media_type:
            raise ValueError("media_type must be a non-empty string")
        if media_type not in self._SUPPORTED_MEDIA:
            return _unsupported_payload(media_type)
        signature_data = data.removeprefix(b"\xef\xbb\xbf").lstrip(b" \t\r\n")
        if signature_data.startswith(_PDF_SIGNATURE) or signature_data.startswith(_ZIP_SIGNATURE):
            return _failed_payload(
                media_type,
                "input carries a %PDF- or PK zip signature and is refused as text",
            )
        if b"\x00" in data:
            return _failed_payload(media_type, "input contains NUL bytes and is refused as binary")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as error:
            return _failed_payload(
                media_type,
                f"input is not valid strict UTF-8: {error}; no units emitted",
            )
        return self._parse_decoded(text, media_type, checked_settings)

    def _validated_source(self, source_bytes: bytes) -> bytes:
        if not isinstance(source_bytes, (bytes, bytearray)):
            raise ValueError("source_bytes must be bytes or bytearray")
        data = bytes(source_bytes)
        if len(data) > self._max_source_bytes:
            raise ValueError(
                f"source_bytes exceed max_source_bytes={self._max_source_bytes}"
            )
        return data

    def _validated_setting_keys(self, settings: tuple[tuple[str, str], ...]) -> None:
        for key, value in settings:
            if key not in self._ALLOWED_SETTINGS:
                raise ValueError(
                    f"unknown parser setting {key!r}; allowed keys: {sorted(self._ALLOWED_SETTINGS)}"
                )
            if key == "encoding" and value != "utf-8":
                raise ValueError("encoding must be 'utf-8' exactly; no charset guessing")
            if key == "header" and value not in ("present", "absent"):
                raise ValueError("header must be 'present' or 'absent'")

    def _parse_decoded(
        self,
        text: str,
        media_type: str,
        settings: tuple[tuple[str, str], ...],
    ) -> RepresentationPayload:
        raise NotImplementedError


class NativeTextParser(_BaseNativeParser):
    """One full-file text unit for text/plain and text/markdown.

    No normalization policy: the decoded text is emitted verbatim. Newlines
    are preserved exactly as CRLF, CR or LF; none are translated, stripped or
    counted as anything other than themselves. A leading BOM decodes as U+FEFF
    and stays in the unit text.
    """

    parser_id = "menhir-native-text"
    parser_version = "1"
    _SUPPORTED_MEDIA = _TEXT_MEDIA

    def _parse_decoded(
        self,
        text: str,
        media_type: str,
        settings: tuple[tuple[str, str], ...],
    ) -> RepresentationPayload:
        crlf_count = text.count("\r\n")
        line_end = 1 + text.count("\n") + text.count("\r") - crlf_count
        units = [
            TextUnit(
                unit_id="text:1",
                text=text,
                locator=_text_range_locator(1, line_end),
                status="text",
            )
        ]
        return _payload(media_type, units, [], "ready", [])


class StaticHtmlParser(_BaseNativeParser):
    """Static decoded text extraction for text/html; no rendering claims.

    Emits html_block units for decoded text nodes outside table cells in
    document order (whitespace text nodes included), and table_cell units for
    buffered text inside td/th elements (nested inline tags included). Block
    and table identifiers are deterministic adapter ordinals, never attacker
    controlled HTML id attributes. Nested tables are refused outright;
    rowspan/colspan produces an explicit partial omission because complete
    grid equivalence is never claimed. Comments and script/style/template
    content are omitted with explicit reasons.
    """

    parser_id = "menhir-native-html"
    parser_version = "1"
    _SUPPORTED_MEDIA = frozenset({"text/html"})

    def _parse_decoded(
        self,
        text: str,
        media_type: str,
        settings: tuple[tuple[str, str], ...],
    ) -> RepresentationPayload:
        collector = _HtmlCollector(self._max_units)
        try:
            collector.feed(text)
            collector.close()
            collector.finish()
        except _LimitExceeded:
            return _failed_payload(
                media_type,
                f"unit limit of {self._max_units} exceeded; no successful units emitted",
            )
        if collector.fatal_error is not None:
            return _failed_payload(media_type, collector.fatal_error)
        units = collector.units
        omissions = list(collector.omissions)
        warnings = list(collector.warnings)
        if collector.excluded_nodes:
            omissions.append(
                f"{collector.excluded_nodes} text node(s) inside script/style/template "
                "elements omitted; not static visible text"
            )
        if collector.comment_count:
            omissions.append(
                f"{collector.comment_count} HTML comment(s) omitted"
            )
        if collector.grid_omission:
            warnings.append(
                "rowspan/colspan encountered; complete grid equivalence is not claimed"
            )
        if omissions and not any(unit.text.strip() for unit in units):
            return _failed_payload(media_type, "HTML contains only empty/whitespace units and omitted content")
        if not units:
            if omissions or warnings:
                detail = "; ".join(omissions + warnings)
                return _failed_payload(
                    media_type,
                    f"no extractable static decoded text nodes: {detail}",
                )
            units.append(collector.empty_block_unit())
            return _payload(media_type, units, [], "ready", [])
        if omissions or warnings:
            return _payload(media_type, units, omissions, "partial", warnings)
        return _payload(media_type, units, [], "ready", [])


class _HtmlCollector(HTMLParser):
    """Deterministic ordered collector of blocks and table cells."""

    def __init__(self, max_units: int) -> None:
        super().__init__(convert_charrefs=True)
        self._max_units = max_units
        self.units: list[TextUnit] = []
        self.omissions: list[str] = []
        self.warnings: list[str] = []
        self.fatal_error: str | None = None
        self.excluded_nodes = 0
        self.comment_count = 0
        self.grid_omission = False
        self._stack: list[str] = []
        self._excluded_tags: list[str] = []
        self._table_depth = 0
        self._table_ordinal = 0
        self._row_ordinal = 0
        self._cell_ordinal = 0
        self._block_ordinal = 0
        self._in_cell = False
        self._cell_tag = ""
        self._cell_buffer: list[str] = []

    def empty_block_unit(self) -> TextUnit:
        return TextUnit(
            unit_id="html-block:1",
            text="",
            locator=SourceLocator(
                kind="html_block",
                coordinates=(("block_id", "html-block:1"), ("dom_path", "root")),
            ),
            status="text",
        )

    def _omit(self, reason: str) -> None:
        if len(self.omissions) >= self._max_units:
            raise _LimitExceeded
        self.omissions.append(reason)

    def _append_unit(self, unit: TextUnit) -> None:
        if len(self.units) >= self._max_units:
            raise _LimitExceeded
        self.units.append(unit)

    def _dom_path(self) -> str:
        return ">".join(self._stack) if self._stack else "root"

    def _emit_block(self, text: str) -> None:
        self._block_ordinal += 1
        block_id = f"html-block:{self._block_ordinal}"
        unit = TextUnit(
            unit_id=block_id,
            text=text,
            locator=SourceLocator(
                kind="html_block",
                coordinates=(("block_id", block_id), ("dom_path", self._dom_path())),
            ),
            status="text",
        )
        self._append_unit(unit)

    def _flush_cell(self, *, implicit: bool = False) -> None:
        if not self._in_cell:
            return
        self._in_cell = False
        text = "".join(self._cell_buffer)
        self._cell_buffer = []
        table_id = f"table:{self._table_ordinal}"
        unit_id = (
            f"table:{self._table_ordinal}:record:{self._row_ordinal}"
            f":column:{self._cell_ordinal}"
        )
        unit = TextUnit(
            unit_id=unit_id,
            text=text,
            locator=SourceLocator(
                kind="table_cell",
                coordinates=(
                    ("column", self._cell_ordinal),
                    ("record", self._row_ordinal),
                    ("table_id", table_id),
                ),
            ),
            status="text",
        )
        self._append_unit(unit)
        if implicit:
            self.warnings.append(
                f"unclosed <{self._cell_tag}> cell implicitly closed; flushed as {unit_id}"
            )

    def _pop_tag(self, tag: str) -> None:
        if tag in self._stack:
            while self._stack:
                if self._stack.pop() == tag:
                    break

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.fatal_error is not None:
            return
        if self._excluded_tags:
            if tag in _EXCLUDED_TAGS:
                self._excluded_tags.append(tag)
            return
        if tag in _EXCLUDED_TAGS:
            self._excluded_tags.append(tag)
            self._omit(f"<{tag}> content and external effects omitted")
            return
        if tag in _NON_TEXT_TAGS:
            self._omit(f"<{tag}> non-text content or attribute values not extracted")
        if tag == "table":
            if self._table_depth > 0:
                self.fatal_error = (
                    "nested tables are not supported by this static adapter; "
                    "no units emitted"
                )
                return
            self._flush_cell(implicit=True)
            self._table_depth = 1
            self._table_ordinal += 1
            self._row_ordinal = 0
            self._cell_ordinal = 0
        elif tag == "tr" and self._table_depth > 0:
            self._flush_cell(implicit=True)
            self._row_ordinal += 1
            self._cell_ordinal = 0
        elif tag in ("td", "th") and self._table_depth > 0:
            self._flush_cell(implicit=True)
            if self._row_ordinal == 0:
                self._row_ordinal = 1
            self._cell_ordinal += 1
            self._in_cell = True
            self._cell_tag = tag
            self._cell_buffer = []
            attr_names = {name for name, _ in attrs}
            if "rowspan" in attr_names or "colspan" in attr_names:
                self.grid_omission = True
                self._omit(
                    f"cell table:{self._table_ordinal}:record:{self._row_ordinal}"
                    f":column:{self._cell_ordinal} uses rowspan/colspan; "
                    "grid equivalence is not claimed"
                )
        if tag not in _VOID_TAGS:
            self._stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._excluded_tags:
            if tag == self._excluded_tags[-1]:
                self._excluded_tags.pop()
            return
        if tag == "table" and self._table_depth > 0:
            self._flush_cell(implicit=True)
            self._table_depth = 0
            self._pop_tag(tag)
            return
        if tag in ("td", "th") and self._in_cell and tag == self._cell_tag:
            self._flush_cell()
        if tag not in _VOID_TAGS:
            self._pop_tag(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if self.fatal_error is None:
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self.fatal_error is not None:
            return
        if self._excluded_tags:
            self.excluded_nodes += 1
            return
        if self._in_cell:
            self._cell_buffer.append(data)
        else:
            self._emit_block(data)

    def handle_comment(self, data: str) -> None:
        self.comment_count += 1

    def finish(self) -> None:
        if self._excluded_tags:
            self.warnings.append("unclosed excluded HTML subtree at end of input")
        if self._in_cell:
            self._flush_cell(implicit=False)
            self.warnings.append(
                "unclosed cell at end of input was flushed with a warning"
            )


class DelimitedTextParser(_BaseNativeParser):
    """RFC-style delimited parsing for text/csv and text/tab-separated-values.

    The first logical record is the header by default (header=present) but the
    header cells themselves are emitted as record 1 units. Record ordinals
    include the header, column ordinals are 1-based, and column_name repeats
    the (possibly duplicate or empty) header cell. Cell text is never coerced:
    Decimal-looking, monetary or date strings are preserved verbatim. Blank
    zero-cell logical rows are retained as explicit empty text_range units
    distinct from a one-empty-cell row. Ragged rows keep their actual cells
    only and are disclosed via warnings and omissions; missing values are
    never fabricated. Output is stable and deterministic.
    """

    parser_id = "menhir-native-delimited"
    parser_version = "1"
    _SUPPORTED_MEDIA = _CSV_MEDIA
    _ALLOWED_SETTINGS = frozenset({"encoding", "header"})

    def _parse_decoded(
        self,
        text: str,
        media_type: str,
        settings: tuple[tuple[str, str], ...],
    ) -> RepresentationPayload:
        header_present = not any(
            key == "header" and value == "absent" for key, value in settings
        )
        return self._parse_records(text, media_type, header_present)

    def _parse_records(
        self,
        text: str,
        media_type: str,
        header_present: bool,
    ) -> RepresentationPayload:
        if text == "":
            unit = TextUnit(
                unit_id="empty-file",
                text="",
                locator=_text_range_locator(1, 1),
                status="text",
            )
            return _payload(media_type, [unit], [], "ready", [])
        delimiter = "," if media_type == "text/csv" else "\t"
        units: list[TextUnit] = []
        warnings: list[str] = []
        omissions: list[str] = []
        header: tuple[str, ...] | None = None
        record_index = 0
        try:
            reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
            previous_line = 0
            for row in reader:
                record_index += 1
                row_line_start = previous_line + 1
                row_line_end = reader.line_num
                previous_line = reader.line_num
                if record_index == 1 and header_present:
                    header = tuple(row)
                if not row:
                    self._append_empty_record_unit(
                        units, record_index, row_line_start, row_line_end
                    )
                    if header_present and header:
                        detail = (
                            f"record {record_index} is a blank zero-cell row but the "
                            f"header declares {len(header)} column(s)"
                        )
                        warnings.append(detail)
                        omissions.append(detail)
                    continue
                if header_present and header is not None and len(row) != len(header):
                    detail = (
                        f"record {record_index} has {len(row)} cell(s) but the header "
                        f"declares {len(header)} column(s); only actual cells are kept "
                        "and missing values are not fabricated"
                    )
                    warnings.append(detail)
                    omissions.append(detail)
                for column_index, cell in enumerate(row, start=1):
                    coordinates: list[tuple[str, str | int]] = [("column", column_index)]
                    if header_present and header is not None and column_index <= len(header):
                        coordinates.append(("column_name", header[column_index - 1]))
                    coordinates.append(("record", record_index))
                    coordinates.append(("table_id", "table:1"))
                    unit = TextUnit(
                        unit_id=f"record:{record_index}:column:{column_index}",
                        text=cell,
                        locator=SourceLocator(
                            kind="table_cell",
                            coordinates=tuple(coordinates),
                        ),
                        status="text",
                    )
                    if len(units) >= self._max_units:
                        raise _LimitExceeded
                    units.append(unit)
        except csv.Error as error:
            return _failed_payload(
                media_type,
                f"delimited parsing failed: {error}; no successful units emitted",
            )
        except _LimitExceeded:
            return _failed_payload(
                media_type,
                f"unit limit of {self._max_units} exceeded; no successful units emitted",
            )
        if warnings or omissions:
            return _payload(media_type, units, omissions, "partial", warnings)
        return _payload(media_type, units, [], "ready", [])

    def _append_empty_record_unit(
        self,
        units: list[TextUnit],
        record_index: int,
        line_start: int,
        line_end: int,
    ) -> None:
        unit = TextUnit(
            unit_id=f"record:{record_index}:empty",
            text="",
            locator=_text_range_locator(line_start, line_end),
            status="text",
        )
        if len(units) >= self._max_units:
            raise _LimitExceeded
        units.append(unit)


def parse_document(
    source_bytes: bytes,
    *,
    media_type: str,
    settings: tuple[tuple[str, str], ...] = (),
    pdf_parser: ParserAdapter | None = None,
) -> RepresentationPayload:
    """Route internal native parsing to the tested adapters.

    application/pdf delegates only to an explicitly provided pure PDF
    ParserAdapter; without one it fails with a visible warning. Known Office
    and image media types require an explicit converter with lineage and are
    reported as conversion_required; no converter is invoked implicitly and no
    native Office support is claimed. Unknown media types are unsupported.
    """
    source_bytes = _BaseNativeParser()._validated_source(source_bytes)
    settings = _validated_settings(settings)
    if not isinstance(media_type, str) or not media_type:
        raise ValueError("media_type must be a non-empty string")
    if media_type == "application/pdf":
        if pdf_parser is None:
            return _failed_payload(media_type, "PDF parser not configured")
        result = pdf_parser.parse(source_bytes, media_type=media_type, settings=settings)
        if not isinstance(result, RepresentationPayload):
            raise ValueError("configured PDF parser must return a RepresentationPayload")
        if result.media_type != media_type:
            raise ValueError(
                "configured PDF parser returned a payload with a different declared media type"
            )
        return result
    if media_type in _TEXT_MEDIA:
        return NativeTextParser().parse(source_bytes, media_type=media_type, settings=settings)
    if media_type == "text/html":
        return StaticHtmlParser().parse(source_bytes, media_type=media_type, settings=settings)
    if media_type in _CSV_MEDIA:
        return DelimitedTextParser().parse(source_bytes, media_type=media_type, settings=settings)
    if media_type in _OFFICE_MEDIA or media_type in _IMAGE_MEDIA:
        return _payload(
            media_type,
            [],
            [],
            "conversion_required",
            [f"media type {media_type!r} requires an explicit converter with immutable "
             "lineage; no automatic conversion is performed"],
        )
    return _unsupported_payload(media_type)
