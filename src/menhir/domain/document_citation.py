"""Pure document citation value and verification across evidence forms.

A :class:`DocumentCitation` is an immutable value naming one exact quote at
half-open Unicode code-point offsets within one representation unit.
:func:`verify_document_citation` binds a citation to verified evidence of any
of the three supported forms (legacy PDF, native, converted) and delegates to
the existing per-form verifiers. Verification establishes exact Unicode quoting
only; it confers no semantic authority, current access, authorization or
source mutation.
"""

from __future__ import annotations

from dataclasses import dataclass

from menhir.domain.document_converted_source import (
    VerifiedConvertedRepresentation,
    verify_converted_quote,
)
from menhir.domain.document_native_source import VerifiedNativeRepresentation
from menhir.domain.document_representation import (
    SourceLocator,
    verify_native_quote,
)
from menhir.domain.document_source import (
    Span,
    VerifiedRepresentation,
    verify_span,
)
from menhir.domain.namespace import namespace_group_id_error

__all__ = ["DocumentCitation", "verify_document_citation"]


def _require_nonblank(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if not value.strip():
        raise ValueError(f"{name} must be non-blank")
    return value


def _require_namespace(name: str, value: object) -> str:
    text = _require_nonblank(name, value)
    if text != text.strip():
        raise ValueError(f"{name} must be an explicit non-blank already-stripped token")
    error = namespace_group_id_error(text)
    if error is not None:
        raise ValueError(f"{name} invalid: {error}")
    return text


def _require_offset(name: str, value: object, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


@dataclass(frozen=True)
class DocumentCitation:
    """Identity of one exact quote within one representation unit.

    Legacy representation IDs are plain non-blank strings and are not
    required to be 64-hex digests. The quote is kept exactly as given: no
    Unicode normalization, whitespace folding or other rewriting is applied.
    """

    span_id: str
    representation_id: str
    unit_id: str
    locator: SourceLocator
    char_start: int
    char_end: int
    quote: str

    def __post_init__(self) -> None:
        _require_nonblank("span_id", self.span_id)
        _require_nonblank("representation_id", self.representation_id)
        _require_nonblank("unit_id", self.unit_id)
        if not isinstance(self.locator, SourceLocator):
            raise ValueError("locator must be a SourceLocator")
        _require_offset("char_start", self.char_start, minimum=0)
        _require_offset("char_end", self.char_end, minimum=0)
        if self.char_end <= self.char_start:
            raise ValueError("char_end must be greater than char_start (half-open span)")
        if not isinstance(self.quote, str):
            raise ValueError("quote must be a string")
        if not self.quote:
            raise ValueError("quote must be non-empty")


def _check_namespace(evidence_source_namespace: str, namespace: str) -> None:
    if namespace != evidence_source_namespace:
        raise ValueError("namespace does not match the evidence source namespace")


def _check_representation_id(expected: str, citation: DocumentCitation) -> None:
    if citation.representation_id != expected:
        raise ValueError(
            "citation representation_id does not match the verified representation"
        )


def _verify_legacy_pdf(
    verified: VerifiedRepresentation,
    citation: DocumentCitation,
) -> None:
    locator = citation.locator
    if locator.kind != "pdf_page":
        raise ValueError("legacy PDF citation locator must be a pdf_page locator")
    coordinates = dict(locator.coordinates)
    page = coordinates["page"]
    if isinstance(page, bool) or not isinstance(page, int):
        raise ValueError("pdf_page locator page must be an int")
    if page < 1:
        raise ValueError("pdf_page locator page must be >= 1")
    if citation.unit_id != f"page:{page}":
        raise ValueError(
            "citation unit_id must equal f'page:{page}' for the locator's physical page"
        )
    page_status = verified.representation.page_coverage.status_for(page)
    if page_status.printed_label is None:
        expected_coordinates: tuple[tuple[str, str | int], ...] = (("page", page),)
    else:
        expected_coordinates = (
            ("page", page),
            ("printed_label", page_status.printed_label),
        )
    expected_locator = SourceLocator(kind="pdf_page", coordinates=expected_coordinates)
    if locator != expected_locator:
        raise ValueError(
            "citation locator must exactly match the physical page and any "
            "recorded printed label"
        )
    span = Span(
        citation.span_id,
        citation.representation_id,
        page,
        citation.char_start,
        citation.char_end,
        citation.quote,
    )
    verify_span(verified, span)


def _verify_native(
    verified: VerifiedNativeRepresentation,
    citation: DocumentCitation,
    namespace: str,
) -> None:
    verify_native_quote(
        namespace=namespace,
        source_bytes=verified.source_bytes,
        parsed_bytes=verified.source_bytes,
        representation=verified.representation,
        payload=verified.payload,
        unit_id=citation.unit_id,
        locator=citation.locator,
        char_start=citation.char_start,
        char_end=citation.char_end,
        quote=citation.quote,
    )


def _verify_converted(
    verified: VerifiedConvertedRepresentation,
    citation: DocumentCitation,
    namespace: str,
) -> None:
    _check_representation_id(verified.representation.representation_id, citation)
    verify_converted_quote(
        verified,
        namespace=namespace,
        unit_id=citation.unit_id,
        locator=citation.locator,
        char_start=citation.char_start,
        char_end=citation.char_end,
        quote=citation.quote,
    )


def verify_document_citation(
    evidence: VerifiedRepresentation
    | VerifiedNativeRepresentation
    | VerifiedConvertedRepresentation,
    citation: DocumentCitation,
    *,
    namespace: str,
) -> None:
    """Bind one citation to verified evidence. Raises ``ValueError``.

    The namespace must be given explicitly and must exactly equal the
    evidence source namespace. For legacy PDF evidence the locator must
    address the physical page (plus any recorded printed label) and the
    existing :func:`verify_span` contract applies; native and converted
    evidence delegate to :func:`verify_native_quote` and
    :func:`verify_converted_quote`, keeping their unit/locator and coverage
    rules, including OCR-required and failed refusal.
    """
    if not isinstance(citation, DocumentCitation):
        raise ValueError("citation must be a DocumentCitation")
    checked_namespace = _require_namespace("namespace", namespace)
    if isinstance(evidence, VerifiedRepresentation):
        _check_namespace(evidence.source.namespace, checked_namespace)
        _check_representation_id(evidence.representation.representation_id, citation)
        _verify_legacy_pdf(evidence, citation)
    elif isinstance(evidence, VerifiedNativeRepresentation):
        _check_namespace(evidence.source.namespace, checked_namespace)
        _check_representation_id(evidence.representation.representation_id, citation)
        _verify_native(evidence, citation, checked_namespace)
    elif isinstance(evidence, VerifiedConvertedRepresentation):
        _check_namespace(evidence.source.namespace, checked_namespace)
        _verify_converted(evidence, citation, checked_namespace)
    else:
        raise ValueError(
            "evidence must be a VerifiedRepresentation, "
            "VerifiedNativeRepresentation or VerifiedConvertedRepresentation"
        )
