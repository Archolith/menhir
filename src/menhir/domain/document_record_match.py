"""Pure documentary record match classification over verified claims.

This module classifies whether one already-verified advisory source claim
matches one :class:`RecordsQuery` inside one explicit
:class:`DocumentCollection`. The result is a :class:`RecordMatch` advisory
value only: classification never executes the query, computes pages or
totals, freezes a snapshot, grants access or infers truth about the claim.
The caller must authorize the query before invoking; no I/O, database or
network access happens here and no extension-specific payload keys are read.

Money interpretation is a host obligation: a future core host semantic
adapter derives ``money_values`` from the verified claim payload through its
registered payload version. ``money_values=None`` means that interpretation
is unavailable; an empty tuple means it ran and observed no money values.
The classifier never inspects payload keys and never picks a callback.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from menhir.domain.document_claim import VerifiedSourceClaim
from menhir.domain.document_collection import DocumentCollection
from menhir.domain.document_money import MoneyValue
from menhir.domain.document_records_query import (
    ActorFilter,
    MoneyFilter,
    RecordsQuery,
)
from menhir.domain.document_time_query import classify_time_match

__all__ = [
    "RecordMatch",
    "classify_record_match",
]

RecordMatchDisposition = Literal[
    "definite", "possible", "unknown_time", "excluded", "unsupported"
]

_MATCHING_DISPOSITIONS: frozenset[str] = frozenset(
    {"definite", "possible", "unknown_time"}
)

_EXCLUDED_REASONS: frozenset[str] = frozenset(
    {"outside_collection", "non_time_filter", "time_outside_period"}
)

_UNSUPPORTED_REASONS: frozenset[str] = frozenset({"money_semantics_unavailable"})


@dataclass(frozen=True)
class RecordMatch:
    """Advisory classification of one verified claim against one query.

    ``disposition`` is one of ``definite``, ``possible``, ``unknown_time``,
    ``excluded`` or ``unsupported``. Matching dispositions carry
    ``reason=None``; ``excluded`` carries exactly one of
    ``outside_collection``, ``non_time_filter`` or
    ``time_outside_period``; ``unsupported`` carries only
    ``money_semantics_unavailable``.
    """

    disposition: RecordMatchDisposition
    reason: str | None

    def __post_init__(self) -> None:
        if not isinstance(self.disposition, str) or (self.reason is not None and not isinstance(self.reason, str)):
            raise ValueError("disposition and reason must be typed text")
        if self.disposition in _MATCHING_DISPOSITIONS:
            if self.reason is not None:
                raise ValueError(
                    f"disposition {self.disposition!r} must carry reason=None"
                )
            return
        if self.disposition == "excluded":
            if self.reason not in _EXCLUDED_REASONS:
                raise ValueError(
                    f"disposition 'excluded' requires one of "
                    f"{sorted(_EXCLUDED_REASONS)}, got {self.reason!r}"
                )
            return
        if self.disposition == "unsupported":
            if self.reason not in _UNSUPPORTED_REASONS:
                raise ValueError(
                    f"disposition 'unsupported' requires reason "
                    f"{sorted(_UNSUPPORTED_REASONS)[0]}, got {self.reason!r}"
                )
            return
        raise ValueError(f"disposition must be a known disposition, got {self.disposition!r}")


def _require_type(name: str, value: object, expected: type) -> None:
    if not isinstance(value, expected):
        raise ValueError(f"{name} must be a {expected.__name__}")


def _validate_money_values(
    money_values: tuple[MoneyValue, ...] | None,
) -> None:
    if money_values is None:
        return
    if isinstance(money_values, list) or not isinstance(money_values, tuple):
        raise ValueError(
            "money_values must be a tuple of MoneyValue values or None, not a list"
        )
    for index, value in enumerate(money_values):
        if not isinstance(value, MoneyValue):
            raise ValueError(f"money_values[{index}] must be a MoneyValue")


def _scope_source_ids(verified: VerifiedSourceClaim) -> set[str]:
    return {provenance.source_id for provenance in verified.sources}


def _money_filter_set(filter_: MoneyFilter) -> bool:
    return (
        filter_.category is not None
        or filter_.role is not None
        or filter_.amount is not None
        or filter_.currency is not None
    )


def _money_value_matches(filter_: MoneyFilter, value: MoneyValue) -> bool:
    if filter_.category is not None and filter_.category != value.category:
        return False
    if filter_.role is not None and filter_.role != value.role:
        return False
    if filter_.currency is not None and filter_.currency != value.currency:
        return False
    if filter_.amount is not None and filter_.amount_decimal != value.amount_decimal:
        return False
    return True


def _actor_filter_set(filter_: ActorFilter) -> bool:
    return filter_.name is not None or filter_.entity_id is not None


def classify_record_match(
    verified: VerifiedSourceClaim,
    query: RecordsQuery,
    *,
    collection: DocumentCollection,
    money_values: tuple[MoneyValue, ...] | None = None,
) -> RecordMatch:
    """Classify one verified claim against one query inside one collection.

    Malformed boundary inputs (wrong types, cross-namespace collection,
    mismatched ``query.collection_id``) raise ``ValueError`` before any
    matching. ``money_values`` must be a tuple of :class:`MoneyValue` or
    ``None``; a list is refused.
    """
    _require_type("verified", verified, VerifiedSourceClaim)
    _require_type("query", query, RecordsQuery)
    _require_type("collection", collection, DocumentCollection)
    _validate_money_values(money_values)
    if collection.namespace != verified.claim.namespace:
        raise ValueError(
            "collection namespace must equal the verified claim namespace"
        )
    if query.collection_id != collection.collection_id:
        raise ValueError("query collection_id must equal the collection_id")

    claim = verified.claim

    scope = _scope_source_ids(verified)
    if not scope.issubset(set(collection.source_ids)):
        return RecordMatch("excluded", "outside_collection")

    if query.payload_kind is not None and claim.payload_kind != query.payload_kind:
        return RecordMatch("excluded", "non_time_filter")
    if query.payload_schema_versions is not None:
        if claim.payload_schema_version not in query.payload_schema_versions:
            return RecordMatch("excluded", "non_time_filter")
    if query.interpretations is not None:
        if claim.interpretation not in query.interpretations:
            return RecordMatch("excluded", "non_time_filter")
    if query.source_classifications is not None:
        if claim.source_classification not in query.source_classifications:
            return RecordMatch("excluded", "non_time_filter")
    if query.review_statuses is not None:
        if claim.review.status not in query.review_statuses:
            return RecordMatch("excluded", "non_time_filter")

    actor: ActorFilter | None = query.actor
    if actor is not None and _actor_filter_set(actor):
        matched = False
        for mention in claim.actors:
            if actor.name is not None and mention.name != actor.name:
                continue
            if actor.entity_id is not None:
                link = mention.entity_link
                if (
                    link is None
                    or link.status != "linked"
                    or link.entity_id != actor.entity_id
                ):
                    continue
            matched = True
            break
        if not matched:
            return RecordMatch("excluded", "non_time_filter")

    money: MoneyFilter | None = query.money
    if money is not None and _money_filter_set(money):
        if money_values is None:
            return RecordMatch("unsupported", "money_semantics_unavailable")
        if not any(_money_value_matches(money, value) for value in money_values):
            return RecordMatch("excluded", "non_time_filter")

    time_match = classify_time_match(claim.time, query.time)
    if time_match == "excluded":
        return RecordMatch("excluded", "time_outside_period")
    return RecordMatch(time_match, None)
