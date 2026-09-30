"""Pure advisory source-claim envelopes, review history and verification.

This module defines immutable claim values only: actor/entity links, typed
review decision payloads, review receipts (:class:`ReviewEntry`) and review
state (:class:`ReviewState`), the :class:`SourceClaim` candidate envelope and
the :class:`VerifiedSourceClaim` integrity-checked wrapper. Construction is
not authority, admission or evidence admission; the reviewer string is data
and the host must bind an authenticated principal before any issuance. Only
advisory, no-grant claims are verifiable here. No repository, transitions,
extraction, grant issuance, JSON codec or public exports live in this module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping

from menhir.domain.admission import SourceProvenance
from menhir.domain.document_citation import (
    DocumentCitation,
    verify_document_citation,
)
from menhir.domain.document_converted_source import (
    VerifiedConvertedRepresentation,
)
from menhir.domain.document_native_source import VerifiedNativeRepresentation
from menhir.domain.document_payload import (
    PayloadSchemaRegistry,
    freeze_payload,
)
from menhir.domain.document_source import VerifiedRepresentation
from menhir.domain.document_time import TimeValue
from menhir.domain.namespace import namespace_group_id_error

__all__ = [
    "ActorMention",
    "ConfirmPayload",
    "CorrectionPayload",
    "EntityLink",
    "LinkPayload",
    "RejectPayload",
    "ReviewEntry",
    "ReviewState",
    "SourceClaim",
    "UnlinkPayload",
    "VerifiedSourceClaim",
]

_SEMVER_PATTERN = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"
)

_INTERPRETATIONS: frozenset[str] = frozenset(
    {"source_statement", "inference", "allegation"}
)

_REVIEW_DECISIONS: frozenset[str] = frozenset(
    {"confirm", "reject", "link", "unlink", "correct"}
)

_REVIEW_STATUSES: frozenset[str] = frozenset(
    {"unreviewed", "confirmed", "rejected", "corrected"}
)

_DECISION_PROMOTIONS: dict[str, str] = {
    "confirm": "confirmed",
    "reject": "rejected",
    "correct": "corrected",
}


def _require_nonblank(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if not value.strip():
        raise ValueError(f"{name} must be non-blank")
    return value


def _require_token(name: str, value: object) -> str:
    text = _require_nonblank(name, value)
    if text != text.strip():
        raise ValueError(f"{name} must be an explicit non-blank already-stripped token")
    return text


def _require_namespace(name: str, value: object) -> str:
    text = _require_nonblank(name, value)
    if text != text.strip():
        raise ValueError(f"{name} must be an explicit non-blank already-stripped token")
    error = namespace_group_id_error(text)
    if error is not None:
        raise ValueError(f"{name} invalid: {error}")
    return text


def _require_semver(name: str, value: object) -> str:
    text = _require_nonblank(name, value)
    if not _SEMVER_PATTERN.fullmatch(text):
        raise ValueError(
            f"{name} must be strict numeric semver major.minor.patch with no "
            "leading zeros and no prerelease/build suffix"
        )
    return text


def _require_revision(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, not a bool")
    if value < 1:
        raise ValueError(f"{name} must be a positive int >= 1")
    return value


def _require_unique(name: str, values: tuple[str, ...]) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"{name} must be unique")


@dataclass(frozen=True)
class EntityLink:
    """One entity-resolution outcome for an actor mention."""

    entity_id: str
    decision_id: str
    status: str

    def __post_init__(self) -> None:
        _require_token("entity_id", self.entity_id)
        _require_token("decision_id", self.decision_id)
        if self.status not in ("linked", "unlinked"):
            raise ValueError("EntityLink.status must be 'linked' or 'unlinked'")


@dataclass(frozen=True)
class ActorMention:
    """One actor as named by the source, optionally entity-linked."""

    mention_id: str
    name: str
    role: str | None
    entity_link: EntityLink | None

    def __post_init__(self) -> None:
        _require_token("mention_id", self.mention_id)
        _require_nonblank("name", self.name)
        if self.role is not None:
            _require_nonblank("role", self.role)
        if self.entity_link is not None and not isinstance(
            self.entity_link, EntityLink
        ):
            raise ValueError("entity_link must be an EntityLink or None")


@dataclass(frozen=True)
class ConfirmPayload:
    """Typed payload of a confirm review decision."""


@dataclass(frozen=True)
class RejectPayload:
    """Typed payload of a reject review decision."""


@dataclass(frozen=True)
class LinkPayload:
    """Typed payload of a link review decision."""

    mention_id: str
    target_entity_id: str

    def __post_init__(self) -> None:
        _require_token("mention_id", self.mention_id)
        _require_token("target_entity_id", self.target_entity_id)


@dataclass(frozen=True)
class UnlinkPayload:
    """Typed payload of an unlink review decision."""

    link_decision_id: str

    def __post_init__(self) -> None:
        _require_token("link_decision_id", self.link_decision_id)


@dataclass(frozen=True)
class CorrectionPayload:
    """Typed payload of a correct review decision.

    The replacement payload mapping is defensively deep-frozen at
    construction. Optional replacement collections, when present, must be
    tuples with unique IDs.
    """

    payload_schema_version: str
    payload: Mapping[str, object]
    time: TimeValue | None = None
    correction_of_review_id: str | None = None
    span_ids: tuple[str, ...] | None = None
    actors: tuple[ActorMention, ...] | None = None

    def __post_init__(self) -> None:
        _require_semver("payload_schema_version", self.payload_schema_version)
        object.__setattr__(self, "payload", freeze_payload(self.payload))
        if self.time is not None and not isinstance(self.time, TimeValue):
            raise ValueError("time must be a TimeValue or None")
        if self.correction_of_review_id is not None:
            _require_token("correction_of_review_id", self.correction_of_review_id)
        if self.span_ids is not None:
            if not isinstance(self.span_ids, tuple):
                raise ValueError("span_ids must be a tuple when present")
            for span_id in self.span_ids:
                _require_token("span_ids entry", span_id)
            _require_unique("span_ids", self.span_ids)
        if self.actors is not None:
            if not isinstance(self.actors, tuple):
                raise ValueError("actors must be a tuple when present")
            for actor in self.actors:
                if not isinstance(actor, ActorMention):
                    raise ValueError("actors entries must be ActorMention values")
            _require_unique(
                "actor mention_ids", tuple(a.mention_id for a in self.actors)
            )


_DECISION_PAYLOAD_TYPES = {
    "confirm": ConfirmPayload,
    "reject": RejectPayload,
    "link": LinkPayload,
    "unlink": UnlinkPayload,
    "correct": CorrectionPayload,
}


@dataclass(frozen=True)
class ReviewEntry:
    """One immutable review receipt.

    ``at`` is a strict explicit-UTC instant validated through the shared
    :class:`TimeValue` grammar. ``reviewer`` is data only: binding it to an
    authenticated principal is a host obligation before issuance. The typed
    ``decision_payload`` must match ``decision``.
    """

    review_id: str
    reviewer: str
    at: str
    decision: str
    decision_payload: (
        ConfirmPayload | RejectPayload | LinkPayload | UnlinkPayload | CorrectionPayload
    )
    evidence: tuple[str, ...]
    reason: str
    prior_revision: int
    resulting_revision: int

    def __post_init__(self) -> None:
        _require_token("review_id", self.review_id)
        _require_nonblank("reviewer", self.reviewer)
        if not isinstance(self.at, str):
            raise ValueError("at must be a string")
        TimeValue(kind="instant", instant=self.at, basis="review_entry_at")
        if not isinstance(self.decision, str) or self.decision not in _REVIEW_DECISIONS:
            raise ValueError(
                f"decision must be one of {sorted(_REVIEW_DECISIONS)}, "
                f"got {self.decision!r}"
            )
        expected_type = _DECISION_PAYLOAD_TYPES[self.decision]
        if not isinstance(self.decision_payload, expected_type):
            raise ValueError(
                f"decision_payload for decision {self.decision!r} must be a "
                f"{expected_type.__name__}"
            )
        if not isinstance(self.evidence, tuple) or not self.evidence:
            raise ValueError("evidence must be a non-empty tuple of IDs")
        for entry in self.evidence:
            _require_token("evidence entry", entry)
        _require_unique("evidence", self.evidence)
        _require_nonblank("reason", self.reason)
        _require_revision("prior_revision", self.prior_revision)
        _require_revision("resulting_revision", self.resulting_revision)
        if self.resulting_revision != self.prior_revision + 1:
            raise ValueError("resulting_revision must equal prior_revision + 1")


@dataclass(frozen=True)
class ReviewState:
    """Immutable ordered review history with the promoted status.

    Status must match the last confirm/reject/correct entry in the history,
    or be ``unreviewed`` when there is none. Link and unlink entries are
    recorded but never promote the status. Entry revisions must be ordered
    and non-overlapping.
    """

    status: str
    history: tuple[ReviewEntry, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.status, str) or self.status not in _REVIEW_STATUSES:
            raise ValueError(
                f"status must be one of {sorted(_REVIEW_STATUSES)}, "
                f"got {self.status!r}"
            )
        if not isinstance(self.history, tuple):
            raise ValueError("history must be a tuple of ReviewEntry values")
        review_ids: list[str] = []
        previous_resulting: int | None = None
        promoted = "unreviewed"
        for entry in self.history:
            if not isinstance(entry, ReviewEntry):
                raise ValueError("history entries must be ReviewEntry values")
            review_ids.append(entry.review_id)
            if previous_resulting is not None and entry.prior_revision < previous_resulting:
                raise ValueError(
                    "history entries must be ordered and non-overlapping: "
                    "prior_revision must be >= the previous resulting_revision"
                )
            previous_resulting = entry.resulting_revision
            promotion = _DECISION_PROMOTIONS.get(entry.decision)
            if promotion is not None:
                promoted = promotion
        _require_unique("review_id", tuple(review_ids))
        if self.status != promoted:
            raise ValueError(
                f"status {self.status!r} does not match the last "
                f"confirm/reject/correct entry ({promoted!r}); "
                "link/unlink entries do not promote"
            )


@dataclass(frozen=True)
class SourceClaim:
    """Advisory candidate claim envelope.

    Field order is exact and load-bearing. Construction is integrity shaping
    only: ``authority`` and ``grant_id`` are accepted as shaped, untrusted
    candidate labels with no autopromotion, and confidence is advisory and
    never a truth signal.
    """

    claim_id: str
    namespace: str
    source_id: str
    spans: tuple[DocumentCitation, ...]
    interpretation: str
    source_classification: str
    payload_kind: str
    payload_schema_version: str
    payload: Mapping[str, object]
    time: TimeValue
    actors: tuple[ActorMention, ...]
    premise_claim_ids: tuple[str, ...]
    confidence: Decimal | None
    authority: str
    grant_id: str | None
    review: ReviewState
    revision: int
    superseded_by: str | None = None

    def __post_init__(self) -> None:
        _require_token("claim_id", self.claim_id)
        _require_namespace("namespace", self.namespace)
        _require_token("source_id", self.source_id)
        if not isinstance(self.spans, tuple):
            raise ValueError("spans must be a tuple of DocumentCitation values")
        for span in self.spans:
            if not isinstance(span, DocumentCitation):
                raise ValueError("spans entries must be DocumentCitation values")
        _require_unique("span_ids", tuple(s.span_id for s in self.spans))
        if not isinstance(self.interpretation, str) or self.interpretation not in _INTERPRETATIONS:
            raise ValueError(
                f"interpretation must be one of {sorted(_INTERPRETATIONS)}, "
                f"got {self.interpretation!r}"
            )
        _require_token("source_classification", self.source_classification)
        _require_token("payload_kind", self.payload_kind)
        _require_semver("payload_schema_version", self.payload_schema_version)
        object.__setattr__(self, "payload", freeze_payload(self.payload))
        if not isinstance(self.time, TimeValue):
            raise ValueError("time must be a TimeValue")
        if not isinstance(self.actors, tuple):
            raise ValueError("actors must be a tuple of ActorMention values")
        for actor in self.actors:
            if not isinstance(actor, ActorMention):
                raise ValueError("actors entries must be ActorMention values")
        _require_unique(
            "actor mention_ids", tuple(a.mention_id for a in self.actors)
        )
        if not isinstance(self.premise_claim_ids, tuple):
            raise ValueError("premise_claim_ids must be a tuple of IDs")
        for premise_id in self.premise_claim_ids:
            _require_token("premise_claim_ids entry", premise_id)
        _require_unique("premise_claim_ids", self.premise_claim_ids)
        if self.claim_id in self.premise_claim_ids:
            raise ValueError("a claim must not list itself as a premise")
        if self.confidence is not None:
            confidence = self.confidence
            if isinstance(confidence, bool) or not isinstance(confidence, Decimal):
                raise ValueError("confidence must be an exact Decimal or None")
            if not confidence.is_finite():
                raise ValueError("confidence must be a finite Decimal")
            if confidence < Decimal("0") or confidence > Decimal("1"):
                raise ValueError("confidence must be within 0..1 inclusive")
        _require_token("authority", self.authority)
        if self.grant_id is not None:
            _require_token("grant_id", self.grant_id)
        if not isinstance(self.review, ReviewState):
            raise ValueError("review must be a ReviewState")
        _require_revision("revision", self.revision)
        for entry in self.review.history:
            if entry.resulting_revision > self.revision:
                raise ValueError(
                    "review history must not contain an entry with a "
                    "resulting_revision beyond the claim revision"
                )
        if self.superseded_by is not None:
            _require_token("superseded_by", self.superseded_by)
            if self.superseded_by == self.claim_id:
                raise ValueError("a claim must not supersede itself")
        if self.interpretation in ("source_statement", "allegation"):
            if not self.spans:
                raise ValueError(
                    f"{self.interpretation} claims require at least one span"
                )
            if self.premise_claim_ids:
                raise ValueError(
                    f"{self.interpretation} claims must have no premises"
                )
        else:
            if not self.premise_claim_ids:
                raise ValueError("inference claims require at least one premise")


@dataclass(frozen=True)
class VerifiedSourceClaim:
    """Integrity-verified wrapper around one advisory SourceClaim.

    Verification is pure integrity binding only: the claim must be advisory
    with no grant, its payload must validate against the host-supplied
    schema registry, every span must verify against exact same-source
    evidence, and every premise must be an already-verified same-namespace
    ``source_statement``. No truth, authorization, currency of access or
    source-mutation semantics are established.
    """

    claim: SourceClaim
    evidence: tuple[
        VerifiedRepresentation
        | VerifiedNativeRepresentation
        | VerifiedConvertedRepresentation,
        ...,
    ]
    premises: tuple[VerifiedSourceClaim, ...]
    schemas: PayloadSchemaRegistry

    def __post_init__(self) -> None:
        claim = self.claim
        if not isinstance(claim, SourceClaim):
            raise ValueError("claim must be a SourceClaim")
        if claim.authority != "advisory" or claim.grant_id is not None:
            raise ValueError(
                "only advisory claims with no grant are verifiable here; "
                "authority escalation and grant binding are refused"
            )
        if not isinstance(self.schemas, PayloadSchemaRegistry):
            raise ValueError("schemas must be a PayloadSchemaRegistry")
        self.schemas.validate(
            claim.payload_kind, claim.payload_schema_version, claim.payload
        )
        if not isinstance(self.evidence, tuple):
            raise ValueError("evidence must be a tuple of verified representations")
        evidence_by_representation_id: dict[str, object] = {}
        for item in self.evidence:
            if not isinstance(
                item,
                (
                    VerifiedRepresentation,
                    VerifiedNativeRepresentation,
                    VerifiedConvertedRepresentation,
                ),
            ):
                raise ValueError(
                    "evidence entries must be VerifiedRepresentation, "
                    "VerifiedNativeRepresentation or "
                    "VerifiedConvertedRepresentation values"
                )
            representation_id = item.representation.representation_id
            if representation_id in evidence_by_representation_id:
                raise ValueError(
                    f"duplicate evidence representation_id {representation_id!r}"
                )
            if item.source.namespace != claim.namespace:
                raise ValueError(
                    "evidence namespace does not match the claim namespace"
                )
            if item.source.source_id != claim.source_id:
                raise ValueError(
                    "evidence source_id does not match the claim source_id"
                )
            evidence_by_representation_id[representation_id] = item
        expected_representation_ids = {span.representation_id for span in claim.spans}
        if set(evidence_by_representation_id) != expected_representation_ids:
            raise ValueError(
                "evidence inventory must exactly equal the set of span "
                "representation_ids (no extra or missing evidence)"
            )
        for span in claim.spans:
            verify_document_citation(
                evidence_by_representation_id[span.representation_id],
                span,
                namespace=claim.namespace,
            )
        if not isinstance(self.premises, tuple):
            raise ValueError("premises must be a tuple of VerifiedSourceClaim values")
        premise_ids: list[str] = []
        premise_source_ids: set[str] = set()
        for premise in self.premises:
            if not isinstance(premise, VerifiedSourceClaim):
                raise ValueError(
                    "premises entries must be VerifiedSourceClaim values"
                )
            premise_ids.append(premise.claim.claim_id)
            if premise.claim.namespace != claim.namespace:
                raise ValueError(
                    "premise namespace does not match the claim namespace"
                )
            if premise.claim.interpretation != "source_statement":
                raise ValueError(
                    "premises must be source_statement claims; recursive "
                    "inference is not allowed"
                )
            premise_source_ids.add(premise.claim.source_id)
        _require_unique("premise claim_ids", tuple(premise_ids))
        if set(premise_ids) != set(claim.premise_claim_ids):
            raise ValueError(
                "verified premise IDs must exactly equal the claim's "
                "premise_claim_ids (no extra or missing premises)"
            )
        if (
            claim.interpretation == "inference"
            and not claim.spans
            and claim.source_id not in premise_source_ids
        ):
            raise ValueError(
                "an inference without direct spans must carry the source_id "
                "of at least one premise; no arbitrary unverified source may "
                "be invented"
            )

    @property
    def sources(self) -> tuple[SourceProvenance, ...]:
        """Deduplicated, sorted provenance for the claim and its premises."""
        by_key: dict[tuple[str, str], SourceProvenance] = {}
        own = SourceProvenance(self.claim.source_id, "document_source")
        by_key[own.source_key] = own
        for premise in self.premises:
            for provenance in premise.sources:
                by_key.setdefault(provenance.source_key, provenance)
        return tuple(sorted(by_key.values()))
