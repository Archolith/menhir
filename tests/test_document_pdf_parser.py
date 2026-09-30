"""Tests for the bounded optional pypdf PDF parser adapter.

Fake-reader paths run without pypdf via a stubbed module in sys.modules;
real-pypdf paths use pytest.importorskip locally and only minimal PdfWriter
synthetic PDFs (no reportlab dependency).
"""

from __future__ import annotations

import importlib
import io
import sys
import types

import pytest

from menhir.domain.document_representation import (
    RepresentationPayload,
    representation_payload_digest,
)
from menhir.services.document_pdf_parser import PypdfDocumentParser
from menhir.services.document_parsers import parse_document

_GENERAL_OMISSION = (
    "PDF text extraction does not assess images, annotations, attachments "
    "or layout fidelity."
)


class _FakePage:
    def __init__(self, text: str | None | Exception) -> None:
        self._text = text

    def extract_text(self, extraction_mode: str = "plain") -> str | None:
        if isinstance(self._text, Exception):
            raise self._text
        return self._text


class _FakeReader:
    def __init__(self, pages: list, *, encrypted: bool = False, fail_init: Exception | None = None) -> None:
        if fail_init is not None:
            raise fail_init
        self.is_encrypted = encrypted
        self.strict: bool | None = None
        self.pages = [p if isinstance(p, _FakePage) else _FakePage(p) for p in pages]


def _fake_module(monkeypatch: pytest.MonkeyPatch, reader_factory) -> types.ModuleType:
    module = types.ModuleType("pypdf")
    module.__version__ = "9.9.9-fake"
    module.PdfReader = reader_factory
    monkeypatch.setitem(sys.modules, "pypdf", module)
    return module


def _recording_factory(pages: list, *, encrypted: bool = False, fail_init: Exception | None = None):
    def factory(stream, strict: bool = True) -> _FakeReader:
        reader = _FakeReader(pages, encrypted=encrypted, fail_init=fail_init)
        reader.strict = strict
        return reader
    return factory


def test_module_import_stays_pure_without_constructing(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(sys.modules, "pypdf", None)
    import menhir.services.document_pdf_parser as module
    importlib.reload(module)
    assert not hasattr(module.PypdfDocumentParser, "parser_version")
    assert module.PypdfDocumentParser.parser_id == "menhir-pypdf"


def test_missing_dependency_raises_runtime_error(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(sys.modules, "pypdf", None)
    with pytest.raises(RuntimeError, match="pypdf is not installed"):
        PypdfDocumentParser()


def test_blank_pypdf_version_refused(monkeypatch: pytest.MonkeyPatch):
    module = types.ModuleType("pypdf")
    module.__version__ = "   "
    monkeypatch.setitem(sys.modules, "pypdf", module)
    with pytest.raises(RuntimeError, match="__version__"):
        PypdfDocumentParser()


def test_constructor_limits_are_positive_keyword_only_ints(monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(TypeError):
        PypdfDocumentParser(16)  # type: ignore[misc]
    for kwargs in (
        {"max_source_bytes": 0},
        {"max_pages": -1},
        {"max_text_characters": True},
        {"max_source_bytes": 1.5},
    ):
        with pytest.raises(ValueError):
            PypdfDocumentParser(**kwargs)
    _fake_module(monkeypatch, _recording_factory([_FakePage("ok")]))
    parser = PypdfDocumentParser(
        max_source_bytes=1, max_pages=2, max_text_characters=3
    )
    assert parser.parser_version == "1+pypdf.9.9.9-fake"


def test_parser_version_uses_installed_pypdf_version():
    pypdf = pytest.importorskip("pypdf")
    parser = PypdfDocumentParser()
    assert parser.parser_version == f"1+pypdf.{pypdf.__version__}"
    assert parser.parser_version.strip()


def test_media_type_must_be_application_pdf(monkeypatch: pytest.MonkeyPatch):
    _fake_module(monkeypatch, _recording_factory([]))
    parser = PypdfDocumentParser()
    with pytest.raises(ValueError, match="application/pdf"):
        parser.parse(b"%PDF-1.4", media_type="text/plain")
    with pytest.raises(ValueError, match="media_type"):
        parser.parse(b"%PDF-1.4", media_type="")


def test_source_type_and_byte_bound(monkeypatch: pytest.MonkeyPatch):
    _fake_module(monkeypatch, _recording_factory([]))
    parser = PypdfDocumentParser(max_source_bytes=8)
    with pytest.raises(ValueError, match="bytes"):
        parser.parse("nope", media_type="application/pdf")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_source_bytes"):
        parser.parse(b"%PDF-1.4 more than eight bytes", media_type="application/pdf")


@pytest.mark.parametrize("settings", [
    (("strict", "true"), ("strict", "false")),
    (("bogus", "x"),),
    (("normalizer", "nfc"),),
    (("strict", "TRUE"),),
    "not-a-tuple",
    (("a", "b"), ("a", "c")),
    (("b", "x"), ("a", "y")),
    ((("a"), "x"),),
])
def test_invalid_settings_refused(monkeypatch: pytest.MonkeyPatch, settings):
    _fake_module(monkeypatch, _recording_factory([]))
    parser = PypdfDocumentParser()
    with pytest.raises(ValueError):
        parser.parse(b"%PDF-1.4", media_type="application/pdf", settings=settings)


def test_invalid_signature_fails_without_units(monkeypatch: pytest.MonkeyPatch):
    _fake_module(monkeypatch, _recording_factory([]))
    parser = PypdfDocumentParser()
    for raw in (b"", b"   ", b"\xef\xbb\xbf", b"PK\x03\x04zip", b"not a pdf at all"):
        payload = parser.parse(raw, media_type="application/pdf")
        assert payload.status == "failed"
        assert payload.units == ()
        assert payload.warnings


def test_signature_tolerates_bom_and_ascii_whitespace_prefix(monkeypatch):
    seen = []
    def reader(stream, strict=True):
        seen.append(stream.read())
        return _FakeReader(["Hello"])
    _fake_module(monkeypatch, reader)
    parser = PypdfDocumentParser()
    for prefix in (b"", b"\xef\xbb\xbf", b"  \r\n\t"):
        raw = prefix + b"%PDF-1.4 supplied bytes"
        payload = parser.parse(raw, media_type="application/pdf")
        assert payload.status == "partial"
        assert payload.units[0].text == "Hello"
        assert seen[-1] == raw


def test_encrypted_input_fails_without_decryption(monkeypatch: pytest.MonkeyPatch):
    _fake_module(monkeypatch, _recording_factory([_FakePage("secret")], encrypted=True))
    parser = PypdfDocumentParser()
    payload = parser.parse(b"%PDF-1.4 fake", media_type="application/pdf")
    assert payload.status == "failed"
    assert payload.units == ()
    assert "encrypted" in payload.warnings[0]


def test_malformed_pdf_fails_with_exception_class_only(monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("pypdf")
    parser = PypdfDocumentParser()
    payload = parser.parse(b"%PDF-1.4 definitely not a real pdf body", media_type="application/pdf")
    assert payload.status == "failed"
    assert payload.units == ()
    assert "pypdf reading failed:" in payload.warnings[0]
    assert str("C:") not in payload.warnings[0]
    assert "Traceback" not in payload.warnings[0]


def test_strict_setting_is_passed_to_reader(monkeypatch: pytest.MonkeyPatch):
    seen: dict[str, bool] = {}

    def factory(stream, strict: bool = True):
        seen["strict"] = strict
        return _FakeReader([_FakePage("ok")])

    _fake_module(monkeypatch, factory)
    parser = PypdfDocumentParser()
    parser.parse(b"%PDF-1.4 fake", media_type="application/pdf")
    assert seen["strict"] is True
    parser.parse(
        b"%PDF-1.4 fake",
        media_type="application/pdf",
        settings=(("strict", "false"),),
    )
    assert seen["strict"] is False


def test_zero_pages_and_page_bound_fail_with_no_units(monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("pypdf")
    parser = PypdfDocumentParser()
    zero = parser.parse(_minimal_pdf_pages(0), media_type="application/pdf")
    assert zero.status == "failed"
    assert zero.units == ()
    bounded = PypdfDocumentParser(max_pages=1)
    payload = bounded.parse(_minimal_pdf_pages(2), media_type="application/pdf")
    assert payload.status == "failed"
    assert payload.units == ()
    assert "max_pages=1" in payload.warnings[0]


def test_page_failure_preserves_ordinal_and_later_pages(monkeypatch: pytest.MonkeyPatch):
    pages = [
        RuntimeError("boom with C:\\local\\path detail"),
        "second page body",
        None,
        "   ",
    ]
    _fake_module(monkeypatch, _recording_factory(pages))
    parser = PypdfDocumentParser()
    payload = parser.parse(b"%PDF-1.4 fake", media_type="application/pdf")
    assert payload.status == "partial"
    assert [u.unit_id for u in payload.units] == [
        "page:1", "page:2", "page:3", "page:4",
    ]
    assert payload.units[0].status == "failed"
    assert payload.units[0].error == "page:1 extraction failed: RuntimeError"
    assert "C:" not in payload.units[0].error
    assert payload.units[1].status == "text"
    assert payload.units[2].status == "ocr_required"
    assert payload.units[2].text == ""
    assert payload.units[3].status == "ocr_required"
    assert payload.units[3].text == "   "
    omissions = list(payload.coverage.omissions)
    assert "page:1 extraction failed: RuntimeError" in omissions
    assert "page:3 requires OCR before citation" in omissions
    assert _GENERAL_OMISSION in omissions
    assert payload.units[0].locator.coordinates == (("page", 1),)
    assert payload.coverage.expected_unit_ids == tuple(
        u.unit_id for u in payload.units
    )


def test_no_successes_failed_pages_give_failed_status(monkeypatch: pytest.MonkeyPatch):
    pages: list = [ValueError(), KeyError()]
    _fake_module(monkeypatch, _recording_factory(pages))
    parser = PypdfDocumentParser()
    payload = parser.parse(b"%PDF-1.4 fake", media_type="application/pdf")
    assert payload.status == "failed"
    assert all(u.status == "failed" for u in payload.units)


def test_no_successes_all_ocr_gives_ocr_required_status(monkeypatch: pytest.MonkeyPatch):
    _fake_module(monkeypatch, _recording_factory([None, "  "]))
    parser = PypdfDocumentParser()
    payload = parser.parse(b"%PDF-1.4 fake", media_type="application/pdf")
    assert payload.status == "ocr_required"
    assert all(u.status == "ocr_required" for u in payload.units)
    assert _GENERAL_OMISSION not in payload.coverage.omissions


def test_whole_read_failure_reports_exception_class(monkeypatch: pytest.MonkeyPatch):
    _fake_module(monkeypatch, _recording_factory([], fail_init=ValueError("disk C:\\path")))
    parser = PypdfDocumentParser()
    payload = parser.parse(b"%PDF-1.4 fake", media_type="application/pdf")
    assert payload.status == "failed"
    assert payload.units == ()
    assert payload.warnings == ("pypdf reading failed: ValueError",)


def test_unicode_normalizer_nfc_lf(monkeypatch: pytest.MonkeyPatch):
    text = "e\u0301 line\r\nsecond\rdone\n"
    _fake_module(monkeypatch, _recording_factory([text]))
    parser = PypdfDocumentParser()
    default = parser.parse(b"%PDF-1.4 fake", media_type="application/pdf")
    assert default.units[0].text == text
    normalized = parser.parse(
        b"%PDF-1.4 fake",
        media_type="application/pdf",
        settings=(("normalizer", "nfc-lf-v1"),),
    )
    assert normalized.units[0].text == "\u00e9 line\nsecond\ndone\n"
    assert repr(normalized.units[0].text).count("\\r") == 0


def test_text_character_limit_discards_all_units(monkeypatch: pytest.MonkeyPatch):
    _fake_module(monkeypatch, _recording_factory(["abcdefghij", "klmnop"]))
    parser = PypdfDocumentParser(max_text_characters=10)
    payload = parser.parse(b"%PDF-1.4 fake", media_type="application/pdf")
    assert payload.status == "failed"
    assert payload.units == ()
    assert "max_text_characters=10" in payload.warnings[0]


def test_exact_native_quote_from_real_one_page_pdf():
    pytest.importorskip("pypdf")
    from pypdf import PdfReader
    raw = _minimal_pdf("Hello")
    parser = PypdfDocumentParser()
    payload = parser.parse(raw, media_type="application/pdf")
    assert isinstance(payload, RepresentationPayload)
    assert payload.status == "partial"
    expected = PdfReader(io.BytesIO(raw)).pages[0].extract_text(extraction_mode="plain")
    assert payload.units[0].text == expected
    assert "Hello" in payload.units[0].text
    assert payload.units[0].status == "text"
    assert payload.units[0].locator.kind == "pdf_page"
    assert dict(payload.units[0].locator.coordinates) == {"page": 1}
    assert _GENERAL_OMISSION in payload.coverage.omissions
    assert payload.coverage.expected_unit_ids == ("page:1",)
    again = parser.parse(raw, media_type="application/pdf")
    assert representation_payload_digest(again) == representation_payload_digest(payload)


def test_real_encrypted_pdf_fails_closed():
    pytest.importorskip("pypdf")
    raw = _minimal_pdf("Hello", encrypt_password="secret")
    parser = PypdfDocumentParser()
    payload = parser.parse(raw, media_type="application/pdf")
    assert payload.status == "failed"
    assert payload.units == ()


def test_parse_document_injection_uses_adapter():
    pytest.importorskip("pypdf")
    raw = _minimal_pdf("Hello")
    payload = parse_document(
        raw,
        media_type="application/pdf",
        pdf_parser=PypdfDocumentParser(),
    )
    assert isinstance(payload, RepresentationPayload)
    assert payload.media_type == "application/pdf"
    assert payload.status == "partial"
    assert payload.units[0].unit_id == "page:1"
    assert "Hello" in payload.units[0].text


def _minimal_pdf(text: str, *, encrypt_password: str | None = None) -> bytes:
    pytest.importorskip("pypdf")
    return _minimal_pdf_pages(1, text=text, encrypt_password=encrypt_password)


def _minimal_pdf_pages(page_count: int, *, text: str = "Hello", encrypt_password: str | None = None) -> bytes:
    pytest.importorskip("pypdf")
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    writer = __import__("pypdf").PdfWriter()
    for _ in range(page_count):
        page = writer.add_blank_page(width=612, height=792)
        font = DictionaryObject()
        font[NameObject("/Type")] = NameObject("/Font")
        font[NameObject("/Subtype")] = NameObject("/Type1")
        font[NameObject("/BaseFont")] = NameObject("/Helvetica")
        fonts = DictionaryObject()
        fonts[NameObject("/F1")] = font
        resources = DictionaryObject()
        resources[NameObject("/Font")] = fonts
        contents = DecodedStreamObject()
        contents.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii"))
        page[NameObject("/Resources")] = resources
        page[NameObject("/Contents")] = contents
    if encrypt_password is not None:
        writer.encrypt(user_password=encrypt_password)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()
