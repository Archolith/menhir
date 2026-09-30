"""Domain tests for the advisory claim envelope and verified source claims."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from decimal import Decimal
from types import MappingProxyType

import pytest

from menhir.domain.admission import SourceProvenance
from menhir.domain.document_claim import (
    ActorMention,
    ConfirmPayload,
    CorrectionPayload,
    EntityLink,
    LinkPayload,
    RejectPayload,
    ReviewEntry,
    ReviewState,
    SourceClaim,
    UnlinkPayload,
    VerifiedSourceClaim,
)
from menhir.domain.document_citation import DocumentCitation
from menhir.domain.document_conversion import (
    ConversionRendition,
    VerifiedConversionRendition,
    conversion_rendition_identity,
)
from menhir.domain.document_converted_source import (
    ConvertedRepresentation,
    VerifiedConvertedRepresentation,
    with_conversion_coverage,
)
from menhir.domain.document_native_source import VerifiedNativeRepresentation
from menhir.domain.document_payload import PayloadSchema, PayloadSchemaRegistry
from menhir.domain.document_representation import (
    NativeRepresentation,
    RepresentationPayload,
    SourceLocator,
    TextUnit,
    UnitCoverage,
    native_representation_identity,
    representation_payload_digest,
)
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
from menhir.domain.document_time import TimeValue
from menhir.services.document_parsers import parse_document

NAMESPACE = "claim-contract-test"

_PARSER_ID = "claim-test-parser"
_PARSER_VERSION = "1.0.0"
_SETTINGS_DIGEST = hashlib.sha256(b"settings").hexdigest()
_NORMALIZER = "none"
_CONVERTER_ID = "claim-converter"
_CONVERTER_VERSION = "2.0.0"
_CONVERTED_AT = "2026-09-29T00:00:00+00:00"

PAYLOAD_KIND = "synthetic-extension"
PAYLOAD_VERSION = "1.0.0"


def _synthetic_validate(payload: object) -> None:
    assert isinstance(payload, MappingProxyType)
    if "value" not in payload:
        raise ValueError("synthetic payload requires 'value'")


def _registry() -> PayloadSchemaRegistry:
    return PayloadSchemaRegistry(
        schemas=(PayloadSchema(PAYLOAD_KIND, PAYLOAD_VERSION, _synthetic_validate),)
    )


def _time() -> TimeValue:
    return TimeValue(kind="unknown", basis="claim-test-basis")


NATIVE_ONE = "Corps na\u00efve \u2014 ligne"
NATIVE_TWO = "Autre source \u2014 texte"


def _native_verified(text: str) -> VerifiedNativeRepresentation:
    source_bytes = text.encode("utf-8")
    payload = parse_document(source_bytes, media_type="text/plain")
    digest = hashlib.sha256(source_bytes).hexdigest()
    source_id = source_identity(NAMESPACE, digest)
    representation_id = native_representation_identity(
        NAMESPACE,
        digest,
        digest,
        parser_id=_PARSER_ID,
        parser_version=_PARSER_VERSION,
        parser_settings_digest=_SETTINGS_DIGEST,
        normalizer_version=_NORMALIZER,
    )
    representation = NativeRepresentation(
        NAMESPACE,
        source_id,
        digest,
        digest,
        _PARSER_ID,
        _PARSER_VERSION,
        _SETTINGS_DIGEST,
        _NORMALIZER,
        representation_payload_digest(payload),
        representation_id,
    )
    record = SourceRecord(
        source_id,
        NAMESPACE,
        digest,
        "text/plain",
        len(source_bytes),
        (AcquisitionReceipt("r1", source_id),),
        (),
        "2026-09-29T00:00:00+00:00",
        1,
        native_representations=(representation,),
    )
    return VerifiedNativeRepresentation(
        source=record,
        representation=representation,
        source_bytes=source_bytes,
        payload=payload,
    )


def _native_payload(text: str) -> RepresentationPayload:
    unit = TextUnit(
        unit_id="n1",
        text=text,
        locator=SourceLocator(
            kind="text_range", coordinates=(("line_end", 1), ("line_start", 1))
        ),
        status="text",
    )
    return RepresentationPayload(
        representation_schema_version=2,
        media_type="text/plain",
        units=(unit,),
        coverage=UnitCoverage(expected_unit_ids=("n1",), omissions=()),
        status="ready",
        warnings=(),
    )


def _native_citation(
    verified: VerifiedNativeRepresentation, *, span_id: str = "span-n1"
) -> DocumentCitation:
    unit = verified.payload.units[0]
    return DocumentCitation(
        span_id=span_id,
        representation_id=verified.representation.representation_id,
        unit_id=unit.unit_id,
        locator=unit.locator,
        char_start=0,
        char_end=len(unit.text),
        quote=unit.text,
    )


PDF_BYTES = b"%PDF-1.4 synthetic claim corpus"
PDF_TEXT = "Page premi\u00e8re"


def _pdf_verified() -> VerifiedRepresentation:
    digest = hashlib.sha256(PDF_BYTES).hexdigest()
    source_id = source_identity(NAMESPACE, digest)
    pages = (PageStatus(1, printed_label=None, mode="text", error=None),)
    representation = Representation(
        "legacy-claim-representation",
        source_id,
        _PARSER_ID,
        _PARSER_VERSION,
        _SETTINGS_DIGEST,
        _NORMALIZER,
        "sha256",
        representation_digest((PDF_TEXT,)),
        PageCoverage(1, pages),
        "2026-09-29T00:00:00+00:00",
        1,
    )
    record = SourceRecord(
        source_id,
        NAMESPACE,
        digest,
        "application/pdf",
        len(PDF_BYTES),
        (AcquisitionReceipt("r1", source_id),),
        (representation,),
        "2026-09-29T00:00:00+00:00",
        1,
    )
    return VerifiedRepresentation(
        source=record,
        representation=representation,
        source_bytes=PDF_BYTES,
        page_texts=(PDF_TEXT,),
    )


def _pdf_citation(verified: VerifiedRepresentation) -> DocumentCitation:
    return DocumentCitation(
        span_id="span-pdf-1",
        representation_id=verified.representation.representation_id,
        unit_id="page:1",
        locator=SourceLocator(kind="pdf_page", coordinates=(("page", 1),)),
        char_start=0,
        char_end=len(PDF_TEXT),
        quote=PDF_TEXT,
    )


DERIVED_TEXT = "Texte d\u00e9riv\u00e9 \u2014 fin"
DERIVED_BYTES = DERIVED_TEXT.encode("utf-8")


def _converted_verified() -> VerifiedConvertedRepresentation:
    chosen_payload = _native_payload(DERIVED_TEXT)
    chosen_payload = replace(
        chosen_payload,
        units=(
            TextUnit(
                unit_id="d1",
                text=DERIVED_TEXT,
                locator=SourceLocator(
                    kind="text_range",
                    coordinates=(("line_end", 1), ("line_start", 1)),
                ),
                status="text",
            ),
        ),
        coverage=UnitCoverage(expected_unit_ids=("d1",), omissions=()),
    )
    digest = hashlib.sha256(PDF_BYTES).hexdigest()
    source_id = source_identity(NAMESPACE, digest)
    derived_digest = hashlib.sha256(DERIVED_BYTES).hexdigest()
    rendition_id = conversion_rendition_identity(
        namespace=NAMESPACE,
        source_id=source_id,
        source_digest=digest,
        derived_digest=derived_digest,
        converter_id=_CONVERTER_ID,
        converter_version=_CONVERTER_VERSION,
        converter_settings_digest=_SETTINGS_DIGEST,
        converted_at=_CONVERTED_AT,
        output_media_type="text/plain",
        fidelity="complete",
        omissions=(),
        warnings=(),
    )
    rendition = ConversionRendition(
        namespace=NAMESPACE,
        source_id=source_id,
        source_digest=digest,
        derived_digest=derived_digest,
        converter_id=_CONVERTER_ID,
        converter_version=_CONVERTER_VERSION,
        converter_settings_digest=_SETTINGS_DIGEST,
        converted_at=_CONVERTED_AT,
        output_media_type="text/plain",
        fidelity="complete",
        omissions=(),
        warnings=(),
        rendition_id=rendition_id,
    )
    covered = with_conversion_coverage(chosen_payload, rendition)
    inner_representation_id = native_representation_identity(
        NAMESPACE,
        digest,
        derived_digest,
        parser_id=_PARSER_ID,
        parser_version=_PARSER_VERSION,
        parser_settings_digest=_SETTINGS_DIGEST,
        normalizer_version=_NORMALIZER,
    )
    inner = NativeRepresentation(
        NAMESPACE,
        source_id,
        digest,
        derived_digest,
        _PARSER_ID,
        _PARSER_VERSION,
        _SETTINGS_DIGEST,
        _NORMALIZER,
        representation_payload_digest(covered),
        inner_representation_id,
    )
    outer = ConvertedRepresentation(
        representation=inner,
        rendition_id=rendition.rendition_id,
    )
    record = SourceRecord(
        source_id,
        NAMESPACE,
        digest,
        "application/pdf",
        len(PDF_BYTES),
        (AcquisitionReceipt("r1", source_id),),
        (),
        "2026-09-29T00:00:00+00:00",
        1,
        conversion_renditions=(rendition,),
        converted_representations=(outer,),
    )
    return VerifiedConvertedRepresentation(
        source=record,
        representation=outer,
        conversion=VerifiedConversionRendition(
            rendition=rendition,
            source_bytes=PDF_BYTES,
            derived_bytes=DERIVED_BYTES,
        ),
        payload=covered,
    )


def _converted_citation(verified: VerifiedConvertedRepresentation) -> DocumentCitation:
    return DocumentCitation(
        span_id="span-conv-1",
        representation_id=verified.representation.representation_id,
        unit_id="d1",
        locator=verified.payload.units[0].locator,
        char_start=0,
        char_end=len(DERIVED_TEXT),
        quote=DERIVED_TEXT,
    )


def _claim(
    *,
    verified: VerifiedNativeRepresentation | None = None,
    **overrides: object,
) -> SourceClaim:
    if verified is None:
        verified = _native_verified(NATIVE_ONE)
    values: dict[str, object] = {
        "claim_id": "claim-1",
        "namespace": NAMESPACE,
        "source_id": verified.source.source_id,
        "spans": (_native_citation(verified),),
        "interpretation": "source_statement",
        "source_classification": "synthetic-classification",
        "payload_kind": PAYLOAD_KIND,
        "payload_schema_version": PAYLOAD_VERSION,
        "payload": {"value": 1},
        "time": _time(),
        "actors": (),
        "premise_claim_ids": (),
        "confidence": None,
        "authority": "advisory",
        "grant_id": None,
        "review": ReviewState(status="unreviewed"),
        "revision": 1,
        "superseded_by": None,
    }
    values.update(overrides)
    return SourceClaim(**values)  # type: ignore[arg-type]


class TestEntityLinkAndActorMention:
    def test_entity_link_valid_and_frozen(self) -> None:
        link = EntityLink("entity-1", "decision-1", "linked")
        assert link == EntityLink("entity-1", "decision-1", "linked")
        replaced = replace(link, status="unlinked")
        assert replaced.status == "unlinked"
        with pytest.raises(Exception):
            link.status = "unlinked"  # type: ignore[misc]

    def test_entity_link_refusals(self) -> None:
        with pytest.raises(ValueError):
            EntityLink("  ", "decision-1", "linked")
        with pytest.raises(ValueError):
            EntityLink("entity-1", "decision-1", "merged")

    def test_actor_mention_valid_and_refused(self) -> None:
        mention = ActorMention("m1", "Ada", None, None)
        assert mention.role is None
        linked = ActorMention(
            "m2", "Bob", "author", EntityLink("e1", "d1", "linked")
        )
        assert linked.entity_link is not None
        with pytest.raises(ValueError):
            ActorMention("m3", "  ", None, None)
        with pytest.raises(ValueError):
            ActorMention("m4", "Ada", "   ", None)
        with pytest.raises(ValueError):
            ActorMention("m5", "Ada", None, ("e1", "d1", "linked"))  # type: ignore[arg-type]


class TestDecisionPayloads:
    def test_confirm_and_reject_are_distinct_frozen_values(self) -> None:
        assert ConfirmPayload() == ConfirmPayload()
        assert ConfirmPayload() != RejectPayload()

    def test_correction_payload_is_defensively_frozen(self) -> None:
        inner = {"nested": {"x": 1}}
        payload = CorrectionPayload("1.2.3", inner)
        assert isinstance(payload.payload, MappingProxyType)
        assert isinstance(payload.payload["nested"], MappingProxyType)
        inner["nested"]["x"] = 2
        with pytest.raises(TypeError):
            payload.payload["nested"]["x"] = 3  # type: ignore[index]
        assert payload.payload["nested"]["x"] == 1  # type: ignore[index]
        replaced = replace(payload, payload_schema_version="1.2.4")
        assert replaced.payload_schema_version == "1.2.4"

    def test_correction_payload_refusals(self) -> None:
        with pytest.raises(ValueError):
            CorrectionPayload("1.2", {"value": 1})
        with pytest.raises(ValueError):
            CorrectionPayload("01.2.3", {"value": 1})
        with pytest.raises(ValueError):
            CorrectionPayload("1.0.0", {"value": 1}, span_ids=("s1", "s1"))
        with pytest.raises(ValueError):
            CorrectionPayload(
                "1.0.0",
                {"value": 1},
                actors=(
                    ActorMention("m1", "Ada", None, None),
                    ActorMention("m1", "Ada", None, None),
                ),
            )
        with pytest.raises(ValueError):
            CorrectionPayload("1.0.0", {"value": 1}, span_ids=["s1"])  # type: ignore[arg-type]


class TestReviewEntry:
    def test_valid_entry(self) -> None:
        entry = ReviewEntry(
            review_id="rev-1",
            reviewer="alice",
            at="2026-09-29T12:00:00Z",
            decision="confirm",
            decision_payload=ConfirmPayload(),
            evidence=("claim-0",),
            reason="checked",
            prior_revision=1,
            resulting_revision=2,
        )
        assert entry.resulting_revision == 2

    def test_payload_must_match_decision(self) -> None:
        with pytest.raises(ValueError):
            ReviewEntry(
                review_id="rev-1",
                reviewer="alice",
                at="2026-09-29T12:00:00Z",
                decision="confirm",
                decision_payload=RejectPayload(),
                evidence=("claim-0",),
                reason="checked",
                prior_revision=1,
                resulting_revision=2,
            )
        with pytest.raises(ValueError):
            ReviewEntry(
                review_id="rev-2",
                reviewer="alice",
                at="2026-09-29T12:00:00Z",
                decision="link",
                decision_payload=UnlinkPayload("d1"),
                evidence=("claim-0",),
                reason="checked",
                prior_revision=1,
                resulting_revision=2,
            )

    def test_instant_must_be_explicit_utc(self) -> None:
        with pytest.raises(ValueError):
            ReviewEntry(
                review_id="rev-3",
                reviewer="alice",
                at="2026-09-29T12:00:00+02:00",
                decision="confirm",
                decision_payload=ConfirmPayload(),
                evidence=("claim-0",),
                reason="checked",
                prior_revision=1,
                resulting_revision=2,
            )

    def test_revision_and_evidence_rules(self) -> None:
        base = {
            "review_id": "rev-4",
            "reviewer": "alice",
            "at": "2026-09-29T12:00:00Z",
            "decision": "confirm",
            "decision_payload": ConfirmPayload(),
            "reason": "checked",
            "prior_revision": 1,
            "resulting_revision": 2,
        }
        with pytest.raises(ValueError):
            ReviewEntry(evidence=(), **base)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            ReviewEntry(evidence=("a", "a"), **base)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            ReviewEntry(evidence=("a",), prior_revision=True, resulting_revision=2, **{
                key: value for key, value in base.items()
                if key not in ("prior_revision", "resulting_revision")
            })  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            ReviewEntry(evidence=("a",), resulting_revision=3, **{
                key: value for key, value in base.items() if key != "resulting_revision"
            })  # type: ignore[arg-type]


class TestReviewState:
    def _entry(
        self,
        review_id: str,
        decision: str,
        payload: object,
        prior: int,
    ) -> ReviewEntry:
        return ReviewEntry(
            review_id=review_id,
            reviewer="alice",
            at="2026-09-29T12:00:00Z",
            decision=decision,
            decision_payload=payload,  # type: ignore[arg-type]
            evidence=("claim-0",),
            reason="checked",
            prior_revision=prior,
            resulting_revision=prior + 1,
        )

    def test_unreviewed_when_no_promoting_entries(self) -> None:
        state = ReviewState(
            status="unreviewed",
            history=(self._entry("r1", "link", LinkPayload("m1", "e1"), 1),),
        )
        assert state.history[0].decision == "link"

    def test_link_does_not_promote(self) -> None:
        with pytest.raises(ValueError):
            ReviewState(
                status="confirmed",
                history=(self._entry("r1", "link", LinkPayload("m1", "e1"), 1),),
            )

    def test_confirm_promotes_and_correction_overrides(self) -> None:
        state = ReviewState(
            status="confirmed",
            history=(self._entry("r1", "confirm", ConfirmPayload(), 1),),
        )
        assert state.status == "confirmed"
        corrected = ReviewState(
            status="corrected",
            history=(
                self._entry("r1", "confirm", ConfirmPayload(), 1),
                self._entry(
                    "r2",
                    "correct",
                    CorrectionPayload("1.0.0", {"value": 2}),
                    2,
                ),
            ),
        )
        assert corrected.status == "corrected"

    def test_non_monotonic_or_duplicate_history_refused(self) -> None:
        with pytest.raises(ValueError):
            ReviewState(
                status="confirmed",
                history=(
                    self._entry("r2", "confirm", ConfirmPayload(), 3),
                    self._entry("r1", "correct", CorrectionPayload("1.0.0", {"v": 1}), 1),
                ),
            )
        with pytest.raises(ValueError):
            ReviewState(
                status="confirmed",
                history=(
                    self._entry("r1", "confirm", ConfirmPayload(), 1),
                    self._entry("r1", "correct", CorrectionPayload("1.0.0", {"v": 1}), 2),
                ),
            )
        with pytest.raises(ValueError):
            ReviewState(status="rejected")


class TestSourceClaim:
    def test_valid_construction_frozen_and_replace(self) -> None:
        claim = _claim()
        assert claim.revision == 1
        assert isinstance(claim.payload, MappingProxyType)
        replaced = replace(claim, claim_id="claim-1b")
        assert replaced.claim_id == "claim-1b"
        assert claim.claim_id == "claim-1"
        with pytest.raises(Exception):
            claim.claim_id = "x"  # type: ignore[misc]

    def test_allegation_stays_allegation_at_confirmed_confidence_one(self) -> None:
        entry = ReviewEntry(
            review_id="rev-1",
            reviewer="alice",
            at="2026-09-29T12:00:00Z",
            decision="confirm",
            decision_payload=ConfirmPayload(),
            evidence=("w",),
            reason="checked",
            prior_revision=1,
            resulting_revision=2,
        )
        claim = _claim(
            interpretation="allegation",
            confidence=Decimal("1.0"),
            review=ReviewState(status="confirmed", history=(entry,)),
            revision=2,
        )
        assert claim.interpretation == "allegation"
        assert claim.confidence == Decimal("1.0")

    def test_confidence_rules(self) -> None:
        with pytest.raises(ValueError):
            _claim(confidence=1.0)
        with pytest.raises(ValueError):
            _claim(confidence=Decimal("1.5"))
        with pytest.raises(ValueError):
            _claim(confidence=Decimal("NaN"))

    def test_interpretation_shape_rules(self) -> None:
        with pytest.raises(ValueError):
            _claim(spans=())
        with pytest.raises(ValueError):
            _claim(premise_claim_ids=("other",))
        with pytest.raises(ValueError):
            _claim(interpretation="inference")
        inference = _claim(
            interpretation="inference", premise_claim_ids=("p1",), spans=()
        )
        assert inference.spans == ()

    def test_self_reference_and_supersession_refused(self) -> None:
        with pytest.raises(ValueError):
            _claim(premise_claim_ids=("claim-1",))
        with pytest.raises(ValueError):
            _claim(superseded_by="claim-1")

    def test_revision_rules(self) -> None:
        with pytest.raises(ValueError):
            _claim(revision=True)
        with pytest.raises(ValueError):
            _claim(revision=0)
        entry = ReviewEntry(
            review_id="rev-1",
            reviewer="alice",
            at="2026-09-29T12:00:00Z",
            decision="confirm",
            decision_payload=ConfirmPayload(),
            evidence=("w",),
            reason="checked",
            prior_revision=1,
            resulting_revision=2,
        )
        with pytest.raises(ValueError):
            _claim(
                review=ReviewState(status="confirmed", history=(entry,)),
                revision=1,
            )


class TestVerifiedSourceClaim:
    def test_valid_native_unicode_source_statement(self) -> None:
        verified = _native_verified(NATIVE_ONE)
        claim = _claim(verified=verified)
        verified_claim = VerifiedSourceClaim(
            claim=claim,
            evidence=(verified,),
            premises=(),
            schemas=_registry(),
        )
        assert verified_claim.claim is claim
        replaced = replace(verified_claim, premises=())
        assert replaced == verified_claim

    def test_valid_legacy_pdf_and_converted_evidence(self) -> None:
        pdf = _pdf_verified()
        claim_pdf = _claim(
            claim_id="claim-pdf",
            source_id=pdf.source.source_id,
            spans=(_pdf_citation(pdf),),
        )
        VerifiedSourceClaim(
            claim=claim_pdf,
            evidence=(pdf,),
            premises=(),
            schemas=_registry(),
        )
        converted = _converted_verified()
        claim_converted = _claim(
            claim_id="claim-conv",
            source_id=converted.source.source_id,
            spans=(_converted_citation(converted),),
        )
        VerifiedSourceClaim(
            claim=claim_converted,
            evidence=(converted,),
            premises=(),
            schemas=_registry(),
        )

    def test_tampered_quote_refused(self) -> None:
        verified = _native_verified(NATIVE_ONE)
        tampered = "X" + NATIVE_ONE[1:]
        assert len(tampered) == len(NATIVE_ONE)
        citation = replace(_native_citation(verified), quote=tampered)
        claim = _claim(verified=verified, spans=(citation,))
        with pytest.raises(ValueError):
            VerifiedSourceClaim(
                claim=claim,
                evidence=(verified,),
                premises=(),
                schemas=_registry(),
            )

    def test_missing_and_extra_evidence_refused(self) -> None:
        verified = _native_verified(NATIVE_ONE)
        claim = _claim(verified=verified)
        with pytest.raises(ValueError):
            VerifiedSourceClaim(
                claim=claim, evidence=(), premises=(), schemas=_registry()
            )
        other = _native_verified(NATIVE_TWO)
        with pytest.raises(ValueError):
            VerifiedSourceClaim(
                claim=claim,
                evidence=(verified, other),
                premises=(),
                schemas=_registry(),
            )

    def test_foreign_evidence_refused(self) -> None:
        verified = _native_verified(NATIVE_ONE)
        foreign = _native_verified(NATIVE_TWO)
        claim = _claim(
            verified=verified,
            source_id=foreign.source.source_id,
        )
        with pytest.raises(ValueError):
            VerifiedSourceClaim(
                claim=claim,
                evidence=(verified,),
                premises=(),
                schemas=_registry(),
            )

    def _premises(self) -> tuple[VerifiedSourceClaim, VerifiedSourceClaim]:
        first = _native_verified(NATIVE_ONE)
        second = _native_verified(NATIVE_TWO)
        claim_a = _claim(
            claim_id="premise-a",
            verified=first,
            source_id=first.source.source_id,
        )
        claim_b = _claim(
            claim_id="premise-b",
            verified=second,
            source_id=second.source.source_id,
        )
        return (
            VerifiedSourceClaim(
                claim=claim_a, evidence=(first,), premises=(), schemas=_registry()
            ),
            VerifiedSourceClaim(
                claim=claim_b, evidence=(second,), premises=(), schemas=_registry()
            ),
        )

    def test_inference_from_two_verified_premise_sources(self) -> None:
        premise_a, premise_b = self._premises()
        inference = _claim(
            claim_id="inference-1",
            interpretation="inference",
            spans=(),
            premise_claim_ids=("premise-a", "premise-b"),
            source_id=premise_a.claim.source_id,
        )
        verified = VerifiedSourceClaim(
            claim=inference,
            evidence=(),
            premises=(premise_a, premise_b),
            schemas=_registry(),
        )
        sources = verified.sources
        assert sources == (
            SourceProvenance(premise_a.claim.source_id, "document_source"),
            SourceProvenance(premise_b.claim.source_id, "document_source"),
        )

    def test_inference_without_spans_requires_premise_source(self) -> None:
        premise_a, premise_b = self._premises()
        inference = _claim(
            claim_id="inference-2",
            interpretation="inference",
            spans=(),
            premise_claim_ids=("premise-a", "premise-b"),
            source_id="src-unrelated",
        )
        with pytest.raises(ValueError):
            VerifiedSourceClaim(
                claim=inference,
                evidence=(),
                premises=(premise_a, premise_b),
                schemas=_registry(),
            )

    def test_wrong_premises_refused(self) -> None:
        premise_a, premise_b = self._premises()
        inference = _claim(
            claim_id="inference-3",
            interpretation="inference",
            spans=(),
            premise_claim_ids=("premise-a",),
            source_id=premise_a.claim.source_id,
        )
        with pytest.raises(ValueError):
            VerifiedSourceClaim(
                claim=inference,
                evidence=(),
                premises=(premise_a, premise_b),
                schemas=_registry(),
            )
        with pytest.raises(ValueError):
            VerifiedSourceClaim(
                claim=inference,
                evidence=(),
                premises=(),
                schemas=_registry(),
            )
        allegation_verified = _native_verified("Allegation \u2014 texte")
        allegation_claim = _claim(
            claim_id="premise-c",
            interpretation="allegation",
            verified=allegation_verified,
            source_id=allegation_verified.source.source_id,
        )
        allegation = VerifiedSourceClaim(
            claim=allegation_claim,
            evidence=(allegation_verified,),
            premises=(),
            schemas=_registry(),
        )
        inference_c = _claim(
            claim_id="inference-4",
            interpretation="inference",
            spans=(),
            premise_claim_ids=("premise-c",),
            source_id=allegation_claim.source_id,
        )
        with pytest.raises(ValueError):
            VerifiedSourceClaim(
                claim=inference_c,
                evidence=(),
                premises=(allegation,),
                schemas=_registry(),
            )

    def test_unknown_schema_refused(self) -> None:
        verified = _native_verified(NATIVE_ONE)
        claim = _claim(
            verified=verified,
            payload_kind="unregistered-kind",
        )
        with pytest.raises(ValueError):
            VerifiedSourceClaim(
                claim=claim,
                evidence=(verified,),
                premises=(),
                schemas=_registry(),
            )
        bad_payload = _claim(verified=verified, payload={"missing": True})
        with pytest.raises(ValueError):
            VerifiedSourceClaim(
                claim=bad_payload,
                evidence=(verified,),
                premises=(),
                schemas=_registry(),
            )

    def test_non_advisory_authority_and_grant_refused(self) -> None:
        verified = _native_verified(NATIVE_ONE)
        claim = _claim(verified=verified)
        with pytest.raises(ValueError):
            VerifiedSourceClaim(
                claim=replace(claim, authority="verified"),
                evidence=(verified,),
                premises=(),
                schemas=_registry(),
            )
        with pytest.raises(ValueError):
            VerifiedSourceClaim(
                claim=replace(claim, grant_id="grant-1"),
                evidence=(verified,),
                premises=(),
                schemas=_registry(),
            )
