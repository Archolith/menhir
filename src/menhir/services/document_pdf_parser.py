"""Bounded optional pypdf adapter producing schema-v2 representation payloads.

Internal explicit-construction parser for application/pdf over the shared
ParserAdapter contract. pypdf is imported lazily and only on explicit
construction; module import stays pure standard library. No filesystem paths,
network, JavaScript execution or OCR is requested. The adapter supplies no
password and refuses encrypted PDFs; pypdf may check an empty password during
reader construction. The adapter parses supplied frozen bytes only. Byte/page/output checks bound the
work but are not memory or CPU isolation of decompression.
"""

from __future__ import annotations

import io
import unicodedata

from menhir.domain.document_representation import (
    REPRESENTATION_SCHEMA_VERSION,
    RepresentationPayload,
    SourceLocator,
    TextUnit,
    UnitCoverage,
)

__all__ = [
    "PypdfDocumentParser",
]

_DEFAULT_MAX_SOURCE_BYTES = 16 * 1024 * 1024
_DEFAULT_MAX_PAGES = 10000
_DEFAULT_MAX_TEXT_CHARACTERS = 20_000_000

_PDF_SIGNATURE = b"%PDF-"
_ASCII_WHITESPACE = b" \t\n\r\v\f"

_GENERAL_OMISSION = (
    "PDF text extraction does not assess images, annotations, attachments "
    "or layout fidelity."
)


def _positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int")
    return value


def _validated_settings(settings: tuple[tuple[str, str], ...]) -> dict[str, str]:
    if not isinstance(settings, tuple):
        raise ValueError("settings must be a tuple of (key, value) string pairs")
    checked: dict[str, str] = {}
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
        if key in checked:
            raise ValueError(f"settings contains duplicate key {key!r}")
        checked[key] = value
    allowed: dict[str, frozenset[str]] = {
        "strict": frozenset({"true", "false"}),
        "normalizer": frozenset({"none", "nfc-lf-v1"}),
    }
    for key, value in checked.items():
        if key not in allowed:
            raise ValueError(
                f"unknown parser setting {key!r}; allowed keys: {sorted(allowed)}"
            )
        if value not in allowed[key]:
            raise ValueError(
                f"setting {key!r} must be one of {sorted(allowed[key])}"
            )
    return checked


def _normalize(text: str, normalizer: str) -> str:
    if normalizer == "nfc-lf-v1":
        return unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    return text


def _failed_payload(media_type: str, warnings: list[str]) -> RepresentationPayload:
    return RepresentationPayload(
        representation_schema_version=REPRESENTATION_SCHEMA_VERSION,
        media_type=media_type,
        units=(),
        coverage=UnitCoverage(expected_unit_ids=(), omissions=()),
        status="failed",
        warnings=tuple(warnings),
    )


class PypdfDocumentParser:
    """Explicit optional pypdf adapter; construct only when pypdf is intended."""

    parser_id = "menhir-pypdf"

    def __init__(
        self,
        *,
        max_source_bytes: int = _DEFAULT_MAX_SOURCE_BYTES,
        max_pages: int = _DEFAULT_MAX_PAGES,
        max_text_characters: int = _DEFAULT_MAX_TEXT_CHARACTERS,
    ) -> None:
        self._max_source_bytes = _positive_int("max_source_bytes", max_source_bytes)
        self._max_pages = _positive_int("max_pages", max_pages)
        self._max_text_characters = _positive_int(
            "max_text_characters", max_text_characters
        )
        try:
            import pypdf
        except ImportError as error:
            raise RuntimeError(
                "pypdf is not installed; PypdfDocumentParser requires an explicit "
                "host-configured pypdf dependency"
            ) from error
        version = getattr(pypdf, "__version__", None)
        if not isinstance(version, str) or not version.strip():
            raise RuntimeError("installed pypdf module has no usable __version__")
        self.parser_version = f"1+pypdf.{version}"
        self._pypdf = pypdf

    def parse(
        self,
        source_bytes: bytes,
        *,
        media_type: str,
        settings: tuple[tuple[str, str], ...] = (),
    ) -> RepresentationPayload:
        if not isinstance(media_type, str) or not media_type:
            raise ValueError("media_type must be a non-empty string")
        if media_type != "application/pdf":
            raise ValueError(
                f"media_type must be 'application/pdf', got {media_type!r}"
            )
        if not isinstance(source_bytes, (bytes, bytearray)):
            raise ValueError("source_bytes must be bytes or bytearray")
        data = bytes(source_bytes)
        if len(data) > self._max_source_bytes:
            raise ValueError(
                f"source_bytes exceed max_source_bytes={self._max_source_bytes}"
            )
        checked = _validated_settings(settings)
        strict = checked.get("strict", "true") == "true"
        normalizer = checked.get("normalizer", "none")
        signature_data = data.removeprefix(b"\xef\xbb\xbf").lstrip(_ASCII_WHITESPACE)
        if not signature_data.startswith(_PDF_SIGNATURE):
            return _failed_payload(
                media_type,
                ["input does not carry a %PDF- signature; no units emitted"],
            )
        try:
            reader = self._pypdf.PdfReader(io.BytesIO(data), strict=strict)
            if reader.is_encrypted:
                return _failed_payload(
                    media_type,
                    ["input is encrypted and refused; no units emitted"],
                )
            page_count = len(reader.pages)
        except Exception as error:
            return _failed_payload(
                media_type,
                [f"pypdf reading failed: {type(error).__name__}"],
            )
        if page_count == 0:
            return _failed_payload(
                media_type,
                ["PDF has zero pages; no units emitted"],
            )
        if page_count > self._max_pages:
            return _failed_payload(
                media_type,
                [
                    f"PDF has {page_count} pages exceeding max_pages={self._max_pages}; "
                    "no units emitted"
                ],
            )
        units: list[TextUnit] = []
        omissions: list[str] = []
        warnings: list[str] = []
        used_characters = 0
        for index in range(1, page_count + 1):
            try:
                page = reader.pages[index - 1]
                extracted = page.extract_text(extraction_mode="plain")
                if extracted is not None and not isinstance(extracted, str):
                    raise TypeError("extract_text returned a non-string non-None value")
            except Exception as error:
                detail = f"page:{index} extraction failed: {type(error).__name__}"
                units.append(
                    TextUnit(
                        unit_id=f"page:{index}",
                        text="",
                        locator=SourceLocator(
                            kind="pdf_page", coordinates=(("page", index),)
                        ),
                        status="failed",
                        error=detail,
                    )
                )
                omissions.append(detail)
                warnings.append(detail)
                continue
            text = _normalize(extracted if extracted is not None else "", normalizer)
            used_characters += len(text)
            if used_characters > self._max_text_characters:
                return _failed_payload(
                    media_type,
                    [
                        "cumulative extracted text exceeds "
                        f"max_text_characters={self._max_text_characters}; "
                        "no units retained"
                    ],
                )
            if extracted is None or not text.strip():
                status = "ocr_required"
                omissions.append(f"page:{index} requires OCR before citation")
                warnings.append(f"page:{index} requires OCR before citation")
            else:
                status = "text"
            units.append(
                TextUnit(
                    unit_id=f"page:{index}",
                    text=text,
                    locator=SourceLocator(
                        kind="pdf_page", coordinates=(("page", index),)
                    ),
                    status=status,
                )
            )
        expected_unit_ids = tuple(unit.unit_id for unit in units)
        successful = any(unit.status == "text" for unit in units)
        if successful:
            omissions.append(_GENERAL_OMISSION)
            status = "partial"
        elif any(unit.status == "failed" for unit in units):
            status = "failed"
        else:
            status = "ocr_required"
        return RepresentationPayload(
            representation_schema_version=REPRESENTATION_SCHEMA_VERSION,
            media_type=media_type,
            units=tuple(units),
            coverage=UnitCoverage(
                expected_unit_ids=expected_unit_ids, omissions=tuple(omissions)
            ),
            status=status,
            warnings=tuple(warnings),
        )
