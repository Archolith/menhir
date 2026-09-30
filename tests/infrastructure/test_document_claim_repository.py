"""Tests for DocumentClaimRepository: offline input fencing, online persistence.

Offline tests must never touch the graph: the fake adapter raises on any use, so
every refusal there proves validation happens BEFORE I/O. Online tests run
against the disposable test instance via ``test_neo4j_repo`` and persist real
source bytes, representations and renditions through the canonical
``DocumentSourceRepository`` before any claim is stored.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
import uuid
from decimal import Decimal
from typing import Any

import pytest

from menhir.domain.admission import SourceProvenance
from menhir.domain.document_claim import (
    ActorMention,
    ConfirmPayload,
    EntityLink,
    ReviewEntry,
    ReviewState,
    SourceClaim,
    VerifiedSourceClaim,
)
from menhir.domain.document_citation import DocumentCitation
from menhir.domain.document_conversion import (
    ConversionRendition,
    conversion_rendition_identity,
)
from menhir.domain.document_converted_source import (
    ConvertedRepresentation,
    with_conversion_coverage,
)
from menhir.domain.document_payload import PayloadSchema, PayloadSchemaRegistry
from menhir.domain.document_representation import (
    NativeRepresentation,
    native_representation_identity,
    representation_payload_digest,
)
from menhir.domain.document_source import (
    AcquisitionReceipt,
    PageCoverage,
    PageStatus,
    Representation,
    SourceRecord,
    representation_digest,
    representation_identity,
    source_identity,
)
from menhir.domain.document_time import TimeValue
from menhir.infrastructure.document_claim_repository import (
    DocumentClaimConflictError,
    DocumentClaimCorruptionError,
    DocumentClaimRepository,
    StoredSourceClaim,
)
from menhir.infrastructure.document_source_repository import DocumentSourceRepository
from menhir.services.document_parsers import parse_document

PARSER_ID = "claim-store-parser"
PARSER_VERSION = "1.0.0"
SETTINGS_DIGEST = hashlib.sha256(b"settings").hexdigest()
CONVERTER_ID = "claim-store-converter"
CONVERTER_VERSION = "2.0.0"
CONVERTED_AT = "2026-09-29T00:00:00+00:00"

NAMESPACE = "claim-store-online"

EXTENSION_A = "ext-a"
EXTENSION_B = "ext-b"
KIND_A = "synthetic-a"
KIND_B = "synthetic-b"
SCHEMA_VERSION = "1.0.0"


def _require_value(payload: object) -> None:
    if "value" not in payload:  # type: ignore[operator]
        raise ValueError("synthetic payload requires 'value'")


def _schemas() -> dict[str, PayloadSchemaRegistry]:
    return {
        EXTENSION_A: PayloadSchemaRegistry(
            schemas=(PayloadSchema(KIND_A, SCHEMA_VERSION, _require_value),)
        ),
        EXTENSION_B: PayloadSchemaRegistry(
            schemas=(PayloadSchema(KIND_A, SCHEMA_VERSION, _require_value),
                     PayloadSchema(KIND_B, SCHEMA_VERSION, _require_value))
        ),
    }


class _RefusingAdapter:
    """Fails the test if any graph I/O is attempted."""

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        raise AssertionError("unexpected graph I/O during offline input validation")

    def execute_write(self, work: Any) -> Any:
        raise AssertionError("unexpected graph transaction during offline input validation")


def _tag() -> str:
    return uuid.uuid4().hex[:10]


def _ns() -> str:
    return f"claim-store-{_tag()}"


def _time() -> TimeValue:
    return TimeValue(kind="unknown", basis="claim-store-test-basis")


def _citation(
    *,
    span_id: str,
    representation_id: str,
    unit_id: str,
    locator_kind: str,
    coordinates: tuple[tuple[str, Any], ...],
    quote: str,
) -> DocumentCitation:
    from menhir.domain.document_representation import SourceLocator

    return DocumentCitation(
        span_id=span_id,
        representation_id=representation_id,
        unit_id=unit_id,
        locator=SourceLocator(kind=locator_kind, coordinates=coordinates),
        char_start=0,
        char_end=len(quote),
        quote=quote,
    )


def _claim(
    claim_id: str,
    namespace: str,
    source_id: str,
    spans: tuple[DocumentCitation, ...],
    *,
    interpretation: str = "source_statement",
    payload_kind: str = KIND_A,
    premise_claim_ids: tuple[str, ...] = (),
    payload: dict[str, Any] | None = None,
    authority: str = "advisory",
    grant_id: str | None = None,
    review: ReviewState | None = None,
    revision: int = 1,
    superseded_by: str | None = None,
    actors: tuple[Any, ...] = (),
    confidence: Decimal | None = None,
) -> SourceClaim:
    return SourceClaim(
        claim_id=claim_id,
        namespace=namespace,
        source_id=source_id,
        spans=spans,
        interpretation=interpretation,
        source_classification="synthetic-classification",
        payload_kind=payload_kind,
        payload_schema_version=SCHEMA_VERSION,
        payload={"value": 1} if payload is None else payload,
        time=_time(),
        actors=actors,
        premise_claim_ids=premise_claim_ids,
        confidence=confidence,
        authority=authority,
        grant_id=grant_id,
        review=ReviewState(status="unreviewed") if review is None else review,
        revision=revision,
        superseded_by=superseded_by,
    )


# ---------------------------------------------------------------------------
# Offline: malformed inputs and limits must be refused before any graph I/O.
# ---------------------------------------------------------------------------


def _real_verified_claim() -> VerifiedSourceClaim:
    from tests.domain.test_document_claim import (
        _claim as candidate, _native_verified, _registry, NATIVE_ONE,
    )
    evidence = _native_verified(NATIVE_ONE)
    return VerifiedSourceClaim(candidate(verified=evidence), (evidence,), (), _registry())


class TestStoredSourceClaimShaping:
    def test_valid_value_is_accepted(self) -> None:
        verified = _real_verified_claim()
        stored = StoredSourceClaim(verified, EXTENSION_A, 1)
        assert stored.extension_id == EXTENSION_A
        assert stored.namespace_revision == 1

    def test_shaped_fields_are_validated(self) -> None:
        with pytest.raises(ValueError):
            StoredSourceClaim("verified", EXTENSION_A, 1)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            StoredSourceClaim("verified", "", 1)  # type: ignore[arg-type]
        verified = _real_verified_claim()
        with pytest.raises(ValueError):
            StoredSourceClaim(verified, EXTENSION_A, 0)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            StoredSourceClaim(verified, EXTENSION_A, True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            StoredSourceClaim(verified, EXTENSION_A, 1.0)  # type: ignore[arg-type]


class TestOfflineInputFencing:
    def test_registry_limits_and_schemas_are_validated(self) -> None:
        for bad_limit in (0, -1, True, 1.5, "10"):
            with pytest.raises(ValueError):
                DocumentClaimRepository(
                    _RefusingAdapter(), schemas=_schemas(), max_dependencies=bad_limit
                )
        with pytest.raises(ValueError):
            DocumentClaimRepository(_RefusingAdapter(), schemas="not-a-mapping")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            DocumentClaimRepository(_RefusingAdapter(), schemas={EXTENSION_A: "registry"})  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            DocumentClaimRepository(_RefusingAdapter(), schemas={"": _schemas()[EXTENSION_A]})
        DocumentClaimRepository(_RefusingAdapter(), schemas=_schemas(), max_dependencies=1)

    def test_schemas_are_defensively_copied(self) -> None:
        schemas = _schemas()
        repo = DocumentClaimRepository(_RefusingAdapter(), schemas=schemas)
        schemas.clear()
        assert repo._schemas[EXTENSION_A] is not None

    def _valid_claim(self) -> SourceClaim:
        span = _citation(
            span_id="span-1",
            representation_id="rep-1",
            unit_id="page:1",
            locator_kind="pdf_page",
            coordinates=(("page", 1),),
            quote="quote text",
        )
        return _claim("claim-1", NAMESPACE, "source-1", (span,))

    def test_create_refuses_invalid_initial_candidates(self) -> None:
        repo = DocumentClaimRepository(_RefusingAdapter(), schemas=_schemas())
        with pytest.raises(ValueError):
            repo.create(
                "claim", extension_id=EXTENSION_A
            )  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            repo.create(replace(self._valid_claim(), revision=2), extension_id=EXTENSION_A)
        reviewed = replace(
            self._valid_claim(),
            review=ReviewState(
                status="confirmed",
                history=(
                    ReviewEntry(
                        review_id="r1",
                        reviewer="reviewer",
                        at="2026-09-29T00:00:00+00:00",
                        decision="confirm",
                        decision_payload=ConfirmPayload(),
                        evidence=("e1",),
                        reason="ok",
                        prior_revision=1,
                        resulting_revision=2,
                    ),
                ),
            ),
            revision=2,
        )
        with pytest.raises(ValueError):
            repo.create(reviewed, extension_id=EXTENSION_A)
        with pytest.raises(ValueError):
            repo.create(
                replace(
                    self._valid_claim(),
                    actors=(ActorMention("m1", "Ada", None, EntityLink("e1", "d1", "linked")),),
                ),
                extension_id=EXTENSION_A,
            )
        with pytest.raises(ValueError):
            repo.create(
                replace(self._valid_claim(), superseded_by="claim-2"),
                extension_id=EXTENSION_A,
            )
        with pytest.raises(ValueError):
            repo.create(
                replace(self._valid_claim(), authority="authoritative"),
                extension_id=EXTENSION_A,
            )
        with pytest.raises(ValueError):
            repo.create(
                replace(self._valid_claim(), grant_id="grant-1"),
                extension_id=EXTENSION_A,
            )

    def test_create_refuses_unknown_extension_kind_version_and_dependencies(self) -> None:
        repo = DocumentClaimRepository(_RefusingAdapter(), schemas=_schemas())
        with pytest.raises(ValueError):
            repo.create(self._valid_claim(), extension_id="ghost-extension")
        with pytest.raises(ValueError):
            repo.create(self._valid_claim(), extension_id="   ")
        with pytest.raises(ValueError):
            repo.create(
                replace(self._valid_claim(), payload_kind="unregistered-kind"),
                extension_id=EXTENSION_A,
            )
        with pytest.raises(ValueError):
            repo.create(
                replace(self._valid_claim(), payload_schema_version="9.9.9"),
                extension_id=EXTENSION_A,
            )
        bounded = DocumentClaimRepository(
            _RefusingAdapter(), schemas=_schemas(), max_dependencies=1
        )
        first = _citation(
            span_id="span-1",
            representation_id="rep-1",
            unit_id="page:1",
            locator_kind="pdf_page",
            coordinates=(("page", 1),),
            quote="quote text",
        )
        second = replace(first, span_id="span-2", representation_id="rep-2")
        with pytest.raises(ValueError):
            bounded.create(
                replace(self._valid_claim(), spans=(first, second)),
                extension_id=EXTENSION_A,
            )

    def test_reads_refuse_bad_namespaces_ids_and_watermarks_before_io(self) -> None:
        repo = DocumentClaimRepository(_RefusingAdapter(), schemas=_schemas())
        with pytest.raises(ValueError):
            repo.namespace_revision(namespace="")
        with pytest.raises(ValueError):
            repo.get(namespace="", claim_id="c" * 64)
        with pytest.raises(ValueError):
            repo.get(namespace=NAMESPACE, claim_id="  ")
        with pytest.raises(ValueError):
            repo.get(namespace=NAMESPACE, claim_id="c" * 64, at_namespace_revision=-1)
        with pytest.raises(ValueError):
            repo.get(namespace=NAMESPACE, claim_id="c" * 64, at_namespace_revision=True)


# ---------------------------------------------------------------------------
# Online: live disposable-Neo4j behavior over persisted evidence.
# ---------------------------------------------------------------------------


def _sources(neo4j: Any) -> DocumentSourceRepository:
    repo = DocumentSourceRepository(neo4j)
    repo.activate()
    return repo


def _claim_repo(
    neo4j: Any, schemas: dict[str, PayloadSchemaRegistry] | None = None, **kwargs: Any
) -> DocumentClaimRepository:
    repo = DocumentClaimRepository(neo4j, schemas=schemas if schemas is not None else _schemas(), **kwargs)
    repo.activate()
    return repo


def _base_record(raw: bytes, namespace: str, media_type: str) -> SourceRecord:
    digest = hashlib.sha256(raw).hexdigest()
    source_id = source_identity(namespace, digest)
    return SourceRecord(
        source_id,
        namespace,
        digest,
        media_type,
        len(raw),
        (AcquisitionReceipt("r1-" + source_id, source_id),),
        (),
        "2026-09-29T00:00:00+00:00",
        1,
    )


def _persist_native(
    sources: DocumentSourceRepository, namespace: str, text: str
) -> tuple[SourceRecord, Any, DocumentCitation]:
    raw = text.encode("utf-8")
    record = _base_record(raw, namespace, "text/plain")
    sources.create(record, raw)
    payload = parse_document(raw, media_type="text/plain")
    representation_id = native_representation_identity(
        namespace,
        record.content_hash,
        record.content_hash,
        parser_id=PARSER_ID,
        parser_version=PARSER_VERSION,
        parser_settings_digest=SETTINGS_DIGEST,
        normalizer_version="none",
    )
    representation = NativeRepresentation(
        namespace,
        record.source_id,
        record.content_hash,
        record.content_hash,
        PARSER_ID,
        PARSER_VERSION,
        SETTINGS_DIGEST,
        "none",
        representation_payload_digest(payload),  # type: ignore[arg-type]
        representation_id,
    )
    sources.add_native_representation(
        namespace=namespace,
        source_id=record.source_id,
        expected_revision=1,
        representation=representation,
        payload=payload,  # type: ignore[arg-type]
    )
    verified = sources.get_verified_native(
        namespace=namespace,
        source_id=record.source_id,
        representation_id=representation.representation_id,
    )
    assert verified is not None
    unit = verified.payload.units[0]
    citation = _citation(
        span_id=f"span-{_tag()}",
        representation_id=representation.representation_id,
        unit_id=unit.unit_id,
        locator_kind=unit.locator.kind,
        coordinates=unit.locator.coordinates,
        quote=unit.text,
    )
    return record, verified, citation


def _persist_legacy(
    sources: DocumentSourceRepository, namespace: str, page_text: str
) -> tuple[SourceRecord, Any, DocumentCitation]:
    raw = b"%PDF-1.4 synthetic claim store corpus"
    record = _base_record(raw, namespace, "application/pdf")
    sources.create(record, raw)
    pages = (page_text,)
    representation = Representation(
        representation_identity(
            namespace,
            record.content_hash,
            parser_id=PARSER_ID,
            parser_version=PARSER_VERSION,
            parser_settings_digest=SETTINGS_DIGEST,
            normalizer_version="none",
        ),
        record.source_id,
        PARSER_ID,
        PARSER_VERSION,
        SETTINGS_DIGEST,
        "none",
        "sha256",
        representation_digest(pages),
        PageCoverage(1, (PageStatus(1, mode="text"),)),
        "2026-09-29T00:00:00+00:00",
        1,
    )
    sources.add_representation(
        namespace=namespace,
        source_id=record.source_id,
        expected_revision=1,
        representation=representation,
        page_texts=pages,
    )
    verified = sources.get_verified(
        namespace=namespace,
        source_id=record.source_id,
        representation_id=representation.representation_id,
    )
    assert verified is not None
    citation = _citation(
        span_id=f"span-{_tag()}",
        representation_id=representation.representation_id,
        unit_id="page:1",
        locator_kind="pdf_page",
        coordinates=(("page", 1),),
        quote=page_text,
    )
    return record, verified, citation


def _persist_converted(
    sources: DocumentSourceRepository, namespace: str, derived_text: str
) -> tuple[SourceRecord, Any, DocumentCitation]:
    raw = b"%PDF-1.4 converted claim store corpus"
    derived_bytes = derived_text.encode("utf-8")
    record = _base_record(raw, namespace, "application/pdf")
    sources.create(record, raw)
    derived_digest = hashlib.sha256(derived_bytes).hexdigest()
    rendition_id = conversion_rendition_identity(
        namespace=namespace,
        source_id=record.source_id,
        source_digest=record.content_hash,
        derived_digest=derived_digest,
        converter_id=CONVERTER_ID,
        converter_version=CONVERTER_VERSION,
        converter_settings_digest=SETTINGS_DIGEST,
        converted_at=CONVERTED_AT,
        output_media_type="text/plain",
        fidelity="complete",
        omissions=(),
        warnings=(),
    )
    rendition = ConversionRendition(
        namespace,
        record.source_id,
        record.content_hash,
        derived_digest,
        CONVERTER_ID,
        CONVERTER_VERSION,
        SETTINGS_DIGEST,
        CONVERTED_AT,
        "text/plain",
        "complete",
        (),
        (),
        rendition_id,
    )
    sources.add_conversion_rendition(
        namespace=namespace,
        source_id=record.source_id,
        expected_revision=1,
        rendition=rendition,
        derived_bytes=derived_bytes,
    )
    payload = with_conversion_coverage(
        parse_document(derived_bytes, media_type="text/plain"), rendition
    )
    inner_representation_id = native_representation_identity(
        namespace,
        record.content_hash,
        derived_digest,
        parser_id=PARSER_ID,
        parser_version=PARSER_VERSION,
        parser_settings_digest=SETTINGS_DIGEST,
        normalizer_version="none",
    )
    inner = NativeRepresentation(
        namespace,
        record.source_id,
        record.content_hash,
        derived_digest,
        PARSER_ID,
        PARSER_VERSION,
        SETTINGS_DIGEST,
        "none",
        representation_payload_digest(payload),  # type: ignore[arg-type]
        inner_representation_id,
    )
    outer = ConvertedRepresentation(representation=inner, rendition_id=rendition.rendition_id)
    sources.add_converted_representation(
        namespace=namespace,
        source_id=record.source_id,
        expected_revision=2,
        representation=outer,
        payload=payload,  # type: ignore[arg-type]
    )
    verified = sources.get_verified_converted(
        namespace=namespace,
        source_id=record.source_id,
        representation_id=outer.representation_id,
    )
    assert verified is not None
    unit = verified.payload.units[0]
    citation = _citation(
        span_id=f"span-{_tag()}",
        representation_id=outer.representation_id,
        unit_id=unit.unit_id,
        locator_kind=unit.locator.kind,
        coordinates=unit.locator.coordinates,
        quote=unit.text,
    )
    return record, verified, citation


class TestOnlineEvidenceFormPersistence:
    pytestmark = [pytest.mark.online]

    def test_native_source_statement_claim_round_trips(
        self, test_neo4j_repo: Any
    ) -> None:
        sources = _sources(test_neo4j_repo)
        repo = _claim_repo(test_neo4j_repo)
        ns = _ns()
        record, _, citation = _persist_native(sources, ns, "Corps na\u00efve \u2014 ligne")
        claim = _claim(f"native-{_tag()}", ns, record.source_id, (citation,))
        stored = repo.create(claim, extension_id=EXTENSION_A)
        assert stored.namespace_revision == 1
        assert stored.extension_id == EXTENSION_A
        assert stored.verified.claim == claim
        assert repo.namespace_revision(namespace=ns) == 1
        fetched = repo.get(namespace=ns, claim_id=claim.claim_id)
        assert fetched == stored
        reopened = _claim_repo(test_neo4j_repo)
        assert reopened.get(namespace=ns, claim_id=claim.claim_id) == stored

    def test_legacy_source_statement_claim_round_trips(self, test_neo4j_repo: Any) -> None:
        sources = _sources(test_neo4j_repo)
        repo = _claim_repo(test_neo4j_repo)
        record, _, citation = _persist_legacy(sources, NAMESPACE, "Legacy page premi\u00e8re")
        claim = _claim(f"legacy-{_tag()}", NAMESPACE, record.source_id, (citation,))
        stored = repo.create(claim, extension_id=EXTENSION_A)
        assert stored.namespace_revision == 1
        assert repo.get(namespace=NAMESPACE, claim_id=claim.claim_id) == stored

    def test_converted_source_statement_claim_round_trips(self, test_neo4j_repo: Any) -> None:
        sources = _sources(test_neo4j_repo)
        repo = _claim_repo(test_neo4j_repo)
        record, _, citation = _persist_converted(
            sources, NAMESPACE, "Texte d\u00e9riv\u00e9 \u2014 fin"
        )
        claim = _claim(f"converted-{_tag()}", NAMESPACE, record.source_id, (citation,))
        stored = repo.create(claim, extension_id=EXTENSION_A)
        assert stored.namespace_revision == 1
        assert repo.get(namespace=NAMESPACE, claim_id=claim.claim_id) == stored

    def test_source_appends_preserve_the_pinned_revision(self, test_neo4j_repo: Any) -> None:
        sources = _sources(test_neo4j_repo)
        repo = _claim_repo(test_neo4j_repo)
        record, _, citation = _persist_native(sources, NAMESPACE, "pinned text")
        claim = _claim(f"pinned-{_tag()}", NAMESPACE, record.source_id, (citation,))
        stored = repo.create(claim, extension_id=EXTENSION_A)
        rows = test_neo4j_repo.execute(
            "MATCH (r:DocumentClaimRecord {claim_key:$key}) RETURN r.source_revision AS rev",
            {"key": _key(NAMESPACE, claim.claim_id)},
        )
        assert rows == [{"rev": 2}]
        _append_native(sources, record)
        assert sources.get(
            namespace=NAMESPACE, source_id=record.source_id
        ).revision == 3
        fetched = repo.get(namespace=NAMESPACE, claim_id=claim.claim_id)
        assert fetched == stored
        replayed = repo.create(claim, extension_id=EXTENSION_A)
        assert replayed == stored


def _append_native(sources: DocumentSourceRepository, record: SourceRecord) -> None:
    raw = sources.get_bytes(namespace=record.namespace, source_id=record.source_id)
    payload = parse_document(raw, media_type="text/plain")
    representation_id = native_representation_identity(
        record.namespace,
        record.content_hash,
        record.content_hash,
        parser_id="append-parser",
        parser_version=PARSER_VERSION,
        parser_settings_digest=SETTINGS_DIGEST,
        normalizer_version="none",
    )
    representation = NativeRepresentation(
        record.namespace,
        record.source_id,
        record.content_hash,
        record.content_hash,
        "append-parser",
        PARSER_VERSION,
        SETTINGS_DIGEST,
        "none",
        representation_payload_digest(payload),  # type: ignore[arg-type]
        representation_id,
    )
    sources.add_native_representation(
        namespace=record.namespace,
        source_id=record.source_id,
        expected_revision=2,
        representation=representation,
        payload=payload,  # type: ignore[arg-type]
    )


def _key(namespace: str, claim_id: str) -> str:
    payload = json.dumps(
        ["document-claim-v1", namespace, claim_id],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class TestOnlineReplayAndConflicts:
    pytestmark = [pytest.mark.online]

    def test_exact_replay_returns_original_revision_without_advancing(
        self, test_neo4j_repo: Any
    ) -> None:
        sources = _sources(test_neo4j_repo)
        repo = _claim_repo(test_neo4j_repo)
        record, _, citation = _persist_native(sources, NAMESPACE, "replay text")
        claim = _claim(f"replay-{_tag()}", NAMESPACE, record.source_id, (citation,))
        first = repo.create(claim, extension_id=EXTENSION_A)
        second = repo.create(claim, extension_id=EXTENSION_A)
        assert second == first
        assert second.namespace_revision == 1
        assert repo.namespace_revision(namespace=NAMESPACE) == 1

    def test_changed_claim_content_under_same_id_conflicts(self, test_neo4j_repo: Any) -> None:
        sources = _sources(test_neo4j_repo)
        repo = _claim_repo(test_neo4j_repo)
        record, _, citation = _persist_native(sources, NAMESPACE, "conflict text")
        claim = _claim(f"changed-{_tag()}", NAMESPACE, record.source_id, (citation,))
        repo.create(claim, extension_id=EXTENSION_A)
        with pytest.raises(DocumentClaimConflictError):
            repo.create(
                replace(claim, payload={"value": 2}), extension_id=EXTENSION_A
            )
        with pytest.raises(DocumentClaimConflictError):
            repo.create(claim, extension_id=EXTENSION_B)
        assert repo.namespace_revision(namespace=NAMESPACE) == 1
        assert repo.get(namespace=NAMESPACE, claim_id=claim.claim_id) is not None

    def test_same_claim_id_across_namespaces_is_isolated(self, test_neo4j_repo: Any) -> None:
        sources = _sources(test_neo4j_repo)
        repo = _claim_repo(test_neo4j_repo)
        ns_one = f"claim-store-{_tag()}-one"
        ns_two = f"claim-store-{_tag()}-two"
        record_one, _, citation_one = _persist_native(sources, ns_one, "text one")
        record_two, _, citation_two = _persist_native(sources, ns_two, "text two")
        claim_one = _claim("shared-id", ns_one, record_one.source_id, (citation_one,))
        claim_two = _claim("shared-id", ns_two, record_two.source_id, (citation_two,))
        stored_one = repo.create(claim_one, extension_id=EXTENSION_A)
        stored_two = repo.create(claim_two, extension_id=EXTENSION_A)
        assert stored_one.namespace_revision == 1
        assert stored_two.namespace_revision == 1
        assert repo.get(namespace=ns_one, claim_id="shared-id") == stored_one
        assert repo.get(namespace=ns_two, claim_id="shared-id") == stored_two
        assert repo.namespace_revision(namespace=ns_one) == 1
        assert repo.namespace_revision(namespace=ns_two) == 1

    def test_rollback_leaves_no_namespace_state(self, test_neo4j_repo: Any) -> None:
        sources = _sources(test_neo4j_repo)
        repo = _claim_repo(test_neo4j_repo)
        record, _, _ = _persist_native(sources, NAMESPACE, "rollback text")
        bogus_span = _citation(
            span_id="span-ghost",
            representation_id="ghost-representation",
            unit_id="page:1",
            locator_kind="pdf_page",
            coordinates=(("page", 1),),
            quote="ghost",
        )
        claim = _claim(f"ghost-{_tag()}", NAMESPACE, record.source_id, (bogus_span,))
        with pytest.raises(DocumentClaimConflictError):
            repo.create(claim, extension_id=EXTENSION_A)
        assert repo.namespace_revision(namespace=NAMESPACE) == 0
        assert (
            repo.get(namespace=NAMESPACE, claim_id=claim.claim_id) is None
        )

    def test_concurrent_creates_serialize_on_the_watermark(self, test_neo4j_repo: Any) -> None:
        sources = _sources(test_neo4j_repo)
        repo = _claim_repo(test_neo4j_repo)
        record, _, citation = _persist_native(sources, NAMESPACE, "concurrent text")

        def create(index: int) -> StoredSourceClaim:
            return repo.create(
                _claim(f"concurrent-{index}-{_tag()}", NAMESPACE, record.source_id, (citation,)),
                extension_id=EXTENSION_A,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [future.result() for future in [pool.submit(create, 1), pool.submit(create, 2)]]
        revisions = sorted(item.namespace_revision for item in results)
        assert revisions == [1, 2]
        assert repo.namespace_revision(namespace=NAMESPACE) == 2


class TestOnlinePremiseFlows:
    pytestmark = [pytest.mark.online]

    def test_inference_with_stored_premises_from_two_sources(self, test_neo4j_repo: Any) -> None:
        sources = _sources(test_neo4j_repo)
        repo = _claim_repo(test_neo4j_repo)
        record_one, _, citation_one = _persist_native(sources, NAMESPACE, "premise one")
        record_two, _, citation_two = _persist_native(sources, NAMESPACE, "premise two")
        premise_one = _claim("p1", NAMESPACE, record_one.source_id, (citation_one,))
        premise_two = _claim("p2", NAMESPACE, record_two.source_id, (citation_two,))
        repo.create(premise_one, extension_id=EXTENSION_A)
        repo.create(premise_two, extension_id=EXTENSION_A)
        inference = _claim(
            "inference-1",
            NAMESPACE,
            record_one.source_id,
            (),
            interpretation="inference",
            payload_kind=KIND_B,
            premise_claim_ids=("p1", "p2"),
        )
        stored = repo.create(inference, extension_id=EXTENSION_B)
        assert stored.namespace_revision == 3
        fetched = repo.get(namespace=NAMESPACE, claim_id="inference-1")
        assert fetched == stored
        assert len(fetched.verified.premises) == 2
        assert fetched.verified.premises[0].claim.interpretation == "source_statement"
        provenance_keys = {item.source_key for item in fetched.verified.sources}
        assert provenance_keys == {
            SourceProvenance(record_one.source_id, "document_source").source_key,
            SourceProvenance(record_two.source_id, "document_source").source_key,
        }

    def test_missing_and_non_source_statement_premises_are_refused(
        self, test_neo4j_repo: Any
    ) -> None:
        sources = _sources(test_neo4j_repo)
        repo = _claim_repo(test_neo4j_repo)
        record_one, _, citation_one = _persist_native(sources, NAMESPACE, "premise one")
        record_two, _, citation_two = _persist_native(sources, NAMESPACE, "allegation base")
        repo.create(
            _claim("p1", NAMESPACE, record_one.source_id, (citation_one,)),
            extension_id=EXTENSION_A,
        )
        repo.create(
            _claim(
                "allegation-1",
                NAMESPACE,
                record_two.source_id,
                (citation_two,),
                interpretation="allegation",
            ),
            extension_id=EXTENSION_A,
        )
        missing = _claim(
            "inference-missing",
            NAMESPACE,
            record_one.source_id,
            (),
            interpretation="inference",
            premise_claim_ids=("ghost",),
        )
        with pytest.raises(DocumentClaimConflictError):
            repo.create(missing, extension_id=EXTENSION_A)
        allegation_premise = _claim(
            "inference-allegation",
            NAMESPACE,
            record_one.source_id,
            (),
            interpretation="inference",
            premise_claim_ids=("allegation-1",),
        )
        with pytest.raises(DocumentClaimConflictError):
            repo.create(allegation_premise, extension_id=EXTENSION_A)
        assert repo.namespace_revision(namespace=NAMESPACE) == 2


class TestOnlineTamperingAndCorruption:
    pytestmark = [pytest.mark.online]

    def _stored_native_claim(self, test_neo4j_repo: Any, text: str) -> SourceClaim:
        sources = _sources(test_neo4j_repo)
        record, _, citation = _persist_native(sources, NAMESPACE, text)
        claim = _claim(f"tamper-{_tag()}", NAMESPACE, record.source_id, (citation,))
        _claim_repo(test_neo4j_repo).create(claim, extension_id=EXTENSION_A)
        return claim

    def test_byte_tampering_refuses_read_and_replay(self, test_neo4j_repo: Any) -> None:
        claim = self._stored_native_claim(test_neo4j_repo, "tamper bytes")
        representation_id = claim.spans[0].representation_id
        test_neo4j_repo.execute(
            "MATCH (p:DocumentRepresentationPayload {representation_id:$rid}) "
            "SET p.payload_bytes=$pb",
            {"rid": representation_id, "pb": bytearray(b'{"evil":true}')},
        )
        with pytest.raises(DocumentClaimCorruptionError):
            _claim_repo(test_neo4j_repo).get(
                namespace=NAMESPACE, claim_id=claim.claim_id
            )
        with pytest.raises(DocumentClaimCorruptionError):
            _claim_repo(test_neo4j_repo).create(claim, extension_id=EXTENSION_A)

    def test_corrupt_claim_json_refuses_read(self, test_neo4j_repo: Any) -> None:
        claim = self._stored_native_claim(test_neo4j_repo, "tamper json")
        test_neo4j_repo.execute(
            "MATCH (r:DocumentClaimRecord {claim_key:$key}) SET r.claim_json='{\"dup\":1}'",
            {"key": _key(NAMESPACE, claim.claim_id)},
        )
        with pytest.raises(DocumentClaimCorruptionError):
            _claim_repo(test_neo4j_repo).get(namespace=NAMESPACE, claim_id=claim.claim_id)

    def test_unknown_record_schema_refuses_read(self, test_neo4j_repo: Any) -> None:
        claim = self._stored_native_claim(test_neo4j_repo, "tamper schema")
        test_neo4j_repo.execute(
            "MATCH (r:DocumentClaimRecord {claim_key:$key}) SET r.schema_version=2",
            {"key": _key(NAMESPACE, claim.claim_id)},
        )
        with pytest.raises(DocumentClaimCorruptionError):
            _claim_repo(test_neo4j_repo).get(namespace=NAMESPACE, claim_id=claim.claim_id)

    def test_unregistered_stored_extension_refuses_read(self, test_neo4j_repo: Any) -> None:
        claim = self._stored_native_claim(test_neo4j_repo, "tamper extension")
        test_neo4j_repo.execute(
            "MATCH (r:DocumentClaimRecord {claim_key:$key}) SET r.extension_id='ghost'",
            {"key": _key(NAMESPACE, claim.claim_id)},
        )
        with pytest.raises(DocumentClaimCorruptionError):
            _claim_repo(test_neo4j_repo).get(namespace=NAMESPACE, claim_id=claim.claim_id)

    def test_corrupt_namespace_watermark_refuses_everything(self, test_neo4j_repo: Any) -> None:
        claim = self._stored_native_claim(test_neo4j_repo, "tamper watermark")
        test_neo4j_repo.execute(
            "MATCH (n:DocumentClaimNamespace {namespace:$ns}) SET n.watermark=-1",
            {"ns": NAMESPACE},
        )
        with pytest.raises(DocumentClaimCorruptionError):
            _claim_repo(test_neo4j_repo).namespace_revision(namespace=NAMESPACE)
        with pytest.raises(DocumentClaimCorruptionError):
            _claim_repo(test_neo4j_repo).get(namespace=NAMESPACE, claim_id=claim.claim_id)
        test_neo4j_repo.execute(
            "MATCH (n:DocumentClaimNamespace {namespace:$ns}) SET n.watermark=0",
            {"ns": NAMESPACE},
        )
        with pytest.raises(DocumentClaimCorruptionError):
            _claim_repo(test_neo4j_repo).get(namespace=NAMESPACE, claim_id=claim.claim_id)

    def test_missing_source_and_foreign_reads_are_opaque(self, test_neo4j_repo: Any) -> None:
        sources = _sources(test_neo4j_repo)
        repo = _claim_repo(test_neo4j_repo)
        record, _, citation = _persist_native(sources, NAMESPACE, "opaque text")
        claim = _claim(f"opaque-{_tag()}", NAMESPACE, record.source_id, (citation,))
        repo.create(claim, extension_id=EXTENSION_A)
        assert repo.get(namespace="foreign-namespace", claim_id=claim.claim_id) is None
        assert repo.get(namespace=NAMESPACE, claim_id="missing-id") is None


class TestOnlineWatermarkHistory:
    pytestmark = [pytest.mark.online]

    def test_historical_filter_and_read_only_behavior(self, test_neo4j_repo: Any) -> None:
        sources = _sources(test_neo4j_repo)
        repo = _claim_repo(test_neo4j_repo)
        record, _, citation = _persist_native(sources, NAMESPACE, "history text")
        claim_one = _claim("history-one", NAMESPACE, record.source_id, (citation,))
        claim_two = _claim("history-two", NAMESPACE, record.source_id, (citation,))
        repo.create(claim_one, extension_id=EXTENSION_A)
        repo.create(claim_two, extension_id=EXTENSION_A)

        state_before = test_neo4j_repo.execute(
            "MATCH (n:DocumentClaimNamespace {namespace:$ns}) "
            "RETURN n.watermark AS watermark, n.coordination_epoch AS epoch",
            {"ns": NAMESPACE},
        )
        assert repo.get(
            namespace=NAMESPACE, claim_id="history-one", at_namespace_revision=1
        ).namespace_revision == 1
        assert (
            repo.get(
                namespace=NAMESPACE, claim_id="history-two", at_namespace_revision=1
            )
            is None
        )
        assert repo.get(
            namespace=NAMESPACE, claim_id="history-two", at_namespace_revision=2
        ) is not None
        assert repo.get(namespace=NAMESPACE, claim_id="history-one") == repo.get(
            namespace=NAMESPACE, claim_id="history-one", at_namespace_revision=2
        )
        with pytest.raises(ValueError):
            repo.get(
                namespace=NAMESPACE, claim_id="history-one", at_namespace_revision=5
            )
        assert repo.namespace_revision(namespace=NAMESPACE) == 2
        state_after = test_neo4j_repo.execute(
            "MATCH (n:DocumentClaimNamespace {namespace:$ns}) "
            "RETURN n.watermark AS watermark, n.coordination_epoch AS epoch",
            {"ns": NAMESPACE},
        )
        assert state_before == state_after
