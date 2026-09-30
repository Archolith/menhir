"""Domain tests for the pure documentary record match classifier."""

from __future__ import annotations

from dataclasses import replace
from decimal import localcontext

import pytest

from menhir.domain.document_claim import (
    ActorMention,
    ConfirmPayload,
    EntityLink,
    ReviewEntry,
    ReviewState,
    VerifiedSourceClaim,
)
from menhir.domain.document_collection import (
    DocumentCollection,
    collection_identity,
)
from menhir.domain.document_money import MoneyValue
from menhir.domain.document_record_match import RecordMatch, classify_record_match
from menhir.domain.document_records_query import (
    ActorFilter,
    MoneyFilter,
    RecordsQuery,
)
from menhir.domain.document_time import IntervalEndpoint, TimeValue
from menhir.domain.document_time_query import TimeFilter

from tests.domain.test_document_claim import (
    NAMESPACE,
    PAYLOAD_KIND,
    PAYLOAD_VERSION,
    _claim,
    _native_verified,
    _registry,
)

CREATED_AT = "2026-09-29T00:00:00+00:00"


def _build_verified_claim(verified=None, premises=(), **overrides):
    if verified is None:
        verified = _native_verified("Record match text one")
    claim = _claim(verified=verified, **overrides)
    evidence = (verified,) if not premises else ()
    return VerifiedSourceClaim(claim=claim, evidence=evidence,
                               premises=tuple(premises), schemas=_registry())


def _premises():
    first = _native_verified("Premise source alpha")
    second = _native_verified("Premise source beta")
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


def _collection(verified, *, name="alpha", source_ids=None):
    if source_ids is None:
        source_ids = {p.source_id for p in verified.sources}
    else:
        source_ids = set(source_ids)
    ordered = tuple(sorted(source_ids))
    return DocumentCollection(
        collection_id=collection_identity(NAMESPACE, name),
        namespace=NAMESPACE,
        name=name,
        source_ids=ordered,
        created_at=CREATED_AT,
        revision=1,
    )


def _query(collection, **overrides):
    return RecordsQuery(collection_id=collection.collection_id, **overrides)


def _time_filter(
    period="2026-01-01", period_end="2026-12-31",
    period_precision="day", period_end_precision="day",
):
    return TimeFilter(
        period=IntervalEndpoint(period, period_precision),
        period_end=IntervalEndpoint(period_end, period_end_precision),
    )


def _interval_time(start, end):
    return TimeValue(
        kind="interval",
        interval_start=IntervalEndpoint(start, "day"),
        interval_end=IntervalEndpoint(end, "day"),
        basis="record-match-test-basis",
    )


def _confirmed_review():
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
    return ReviewState(status="confirmed", history=(entry,))


def _money(**overrides):
    values = {
        "amount": "1.50",
        "currency": "USD",
        "original_display": "1.50 USD",
        "category": "fee",
        "role": "expense",
    }
    values.update(overrides)
    return MoneyValue(**values)


class TestRecordMatchConstructor:
    def test_matching_dispositions_require_no_reason(self) -> None:
        for disposition in ("definite", "possible", "unknown_time"):
            assert RecordMatch(disposition, None).disposition == disposition
            with pytest.raises(ValueError):
                RecordMatch(disposition, "non_time_filter")  # type: ignore[arg-type]

    def test_excluded_accepts_exactly_three_reasons(self) -> None:
        for reason in ("outside_collection", "non_time_filter", "time_outside_period"):
            assert RecordMatch("excluded", reason).reason == reason
        with pytest.raises(ValueError):
            RecordMatch("excluded", "money_semantics_unavailable")
        with pytest.raises(ValueError):
            RecordMatch("excluded", None)
        with pytest.raises(ValueError):
            RecordMatch("excluded", "some_other_reason")

    def test_unsupported_only_money_semantics_unavailable(self) -> None:
        assert RecordMatch("unsupported", "money_semantics_unavailable") == (
            RecordMatch("unsupported", "money_semantics_unavailable")
        )
        with pytest.raises(ValueError):
            RecordMatch("unsupported", None)
        with pytest.raises(ValueError):
            RecordMatch("unsupported", "non_time_filter")
        with pytest.raises(ValueError):
            RecordMatch("no_such_disposition", None)  # type: ignore[arg-type]


class TestScopeAndBoundaries:
    def test_unfiltered_query_matches_definite(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        match = classify_record_match(verified, _query(collection), collection=collection)
        assert match == RecordMatch("definite", None)

    def test_source_outside_collection_excluded(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified, name="narrow", source_ids=("src-other",))
        match = classify_record_match(verified, _query(collection), collection=collection)
        assert match == RecordMatch("excluded", "outside_collection")

    def test_complete_premise_closure_all_inside_matches(self) -> None:
        premise_a, premise_b = _premises()
        inference = _build_verified_claim(
            premises=(premise_a, premise_b),
            claim_id="inf-1",
            interpretation="inference",
            spans=(),
            premise_claim_ids=("premise-a", "premise-b"),
            source_id=premise_a.claim.source_id,
        )
        collection = _collection(inference)
        match = classify_record_match(inference, _query(collection), collection=collection)
        assert match == RecordMatch("definite", None)

    def test_premise_source_outside_collection_excluded(self) -> None:
        premise_a, premise_b = _premises()
        inference = _build_verified_claim(
            premises=(premise_a, premise_b),
            claim_id="inf-2",
            interpretation="inference",
            spans=(),
            premise_claim_ids=("premise-a", "premise-b"),
            source_id=premise_a.claim.source_id,
        )
        collection = _collection(
            inference,
            name="partial",
            source_ids={premise_a.claim.source_id},
        )
        match = classify_record_match(inference, _query(collection), collection=collection)
        assert match == RecordMatch("excluded", "outside_collection")

    def test_wrong_collection_id_raises(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        other = DocumentCollection(
            collection_id=collection_identity(NAMESPACE, "beta"),
            namespace=NAMESPACE,
            name="beta",
            source_ids=collection.source_ids,
            created_at=CREATED_AT,
            revision=1,
        )
        with pytest.raises(ValueError):
            classify_record_match(verified, _query(collection), collection=other)

    def test_cross_namespace_collection_raises(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        foreign = DocumentCollection(
            collection_id=collection_identity("other-namespace", collection.name),
            namespace="other-namespace",
            name=collection.name,
            source_ids=collection.source_ids,
            created_at=CREATED_AT,
            revision=1,
        )
        with pytest.raises(ValueError):
            classify_record_match(verified, _query(foreign), collection=foreign)


class TestOptionalFilters:
    def test_unset_none_matches_empty_tuple_excludes(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        cases = [
            {"payload_kind": None},
            {"payload_schema_versions": None},
            {"interpretations": None},
            {"source_classifications": None},
            {"review_statuses": None},
        ]
        for overrides in cases:
            match = classify_record_match(
                verified, _query(collection, **overrides), collection=collection
            )
            assert match == RecordMatch("definite", None)
        empty_cases = [
            {"payload_kind": PAYLOAD_KIND},
            {"payload_schema_versions": (PAYLOAD_VERSION,)},
            {"interpretations": ("source_statement",)},
            {"source_classifications": ("synthetic-classification",)},
            {"review_statuses": ("unreviewed",)},
        ]
        for overrides in empty_cases:
            match = classify_record_match(
                verified, _query(collection, **overrides), collection=collection
            )
            assert match == RecordMatch("definite", None)
        for overrides in [
            {"payload_schema_versions": ()},
            {"interpretations": ()},
            {"source_classifications": ()},
            {"review_statuses": ()},
        ]:
            match = classify_record_match(
                verified, _query(collection, **overrides), collection=collection
            )
            assert match == RecordMatch("excluded", "non_time_filter")

    def test_non_matching_values_exclude(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        for overrides in [
            {"payload_kind": "other-kind"},
            {"payload_schema_versions": ("2.0.0",)},
            {"interpretations": ("inference",)},
            {"source_classifications": ("other-classification",)},
        ]:
            match = classify_record_match(
                verified, _query(collection, **overrides), collection=collection
            )
            assert match == RecordMatch("excluded", "non_time_filter")

    def test_review_status_confirmed_matches(self) -> None:
        verified = _build_verified_claim(review=_confirmed_review(), revision=2)
        collection = _collection(verified)
        match = classify_record_match(
            verified,
            _query(collection, review_statuses=("confirmed",)),
            collection=collection,
        )
        assert match == RecordMatch("definite", None)


class TestActorFilter:
    def _actors(self) -> tuple[ActorMention, ActorMention]:
        return (
            ActorMention("m1", "Ada Lovelace", None, EntityLink("e1", "d1", "linked")),
            ActorMention("m2", "Bob", None, EntityLink("e2", "d2", "unlinked")),
        )

    def test_empty_actor_filter_imposes_no_restriction(self) -> None:
        verified = _build_verified_claim()
        no_actor_collection = _collection(verified)
        match = classify_record_match(
            verified,
            _query(no_actor_collection, actor=ActorFilter()),
            collection=no_actor_collection,
        )
        assert match == RecordMatch("definite", None)
        actors = self._actors()
        with_actors = _build_verified_claim(actors=actors)
        actor_collection = _collection(with_actors)
        match = classify_record_match(
            with_actors,
            _query(actor_collection, actor=ActorFilter()),
            collection=actor_collection,
        )
        assert match == RecordMatch("definite", None)

    def test_name_exact_preserved_no_fuzzy_or_case(self) -> None:
        actors = self._actors()
        verified = _build_verified_claim(actors=actors)
        collection = _collection(verified)
        match = classify_record_match(
            verified,
            _query(collection, actor=ActorFilter(name="Ada Lovelace")),
            collection=collection,
        )
        assert match == RecordMatch("definite", None)
        for wrong in ("ada lovelace", "Ada  Lovelace", "Ada", " Ada Lovelace"):
            match = classify_record_match(
                verified,
                _query(collection, actor=ActorFilter(name=wrong)),
                collection=collection,
            )
            assert match == RecordMatch("excluded", "non_time_filter")

    def test_entity_id_requires_linked_exact_id(self) -> None:
        actors = self._actors()
        verified = _build_verified_claim(actors=actors)
        collection = _collection(verified)
        match = classify_record_match(
            verified,
            _query(collection, actor=ActorFilter(entity_id="e1")),
            collection=collection,
        )
        assert match == RecordMatch("definite", None)
        match = classify_record_match(
            verified,
            _query(collection, actor=ActorFilter(entity_id="e2")),
            collection=collection,
        )
        assert match == RecordMatch("excluded", "non_time_filter")
        match = classify_record_match(
            verified,
            _query(collection, actor=ActorFilter(entity_id="e9")),
            collection=collection,
        )
        assert match == RecordMatch("excluded", "non_time_filter")

    def test_two_actors_cannot_cross_match(self) -> None:
        actors = self._actors()
        verified = _build_verified_claim(actors=actors)
        collection = _collection(verified)
        match = classify_record_match(
            verified,
            _query(
                collection,
                actor=ActorFilter(name="Ada Lovelace", entity_id="e2"),
            ),
            collection=collection,
        )
        assert match == RecordMatch("excluded", "non_time_filter")
        match = classify_record_match(
            verified,
            _query(
                collection,
                actor=ActorFilter(name="Bob", entity_id="e1"),
            ),
            collection=collection,
        )
        assert match == RecordMatch("excluded", "non_time_filter")
        match = classify_record_match(
            verified,
            _query(
                collection,
                actor=ActorFilter(name="Ada Lovelace", entity_id="e1"),
            ),
            collection=collection,
        )
        assert match == RecordMatch("definite", None)


class TestMoneyFilter:
    def test_empty_money_filter_unrestricted_even_without_values(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        match = classify_record_match(
            verified,
            _query(collection, money=MoneyFilter()),
            collection=collection,
            money_values=None,
        )
        assert match == RecordMatch("definite", None)
        match = classify_record_match(
            verified,
            _query(collection, money=MoneyFilter()),
            collection=collection,
            money_values=(),
        )
        assert match == RecordMatch("definite", None)

    def test_none_money_values_is_unsupported(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        match = classify_record_match(
            verified,
            _query(collection, money=MoneyFilter(category="fee")),
            collection=collection,
            money_values=None,
        )
        assert match == RecordMatch("unsupported", "money_semantics_unavailable")

    def test_empty_money_values_interpreted_no_observations(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        match = classify_record_match(
            verified,
            _query(collection, money=MoneyFilter(category="fee")),
            collection=collection,
            money_values=(),
        )
        assert match == RecordMatch("excluded", "non_time_filter")

    def test_all_fields_must_match_same_money_value(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        split = (
            _money(category="fee", role="expense"),
            _money(amount="9.99", currency="EUR", category="penalty", role="fine"),
        )
        match = classify_record_match(
            verified,
            _query(collection, money=MoneyFilter(category="fee", currency="EUR")),
            collection=collection,
            money_values=split,
        )
        assert match == RecordMatch("excluded", "non_time_filter")
        single = (_money(category="fee", role="expense", currency="USD"),)
        match = classify_record_match(
            verified,
            _query(
                collection,
                money=MoneyFilter(category="fee", role="expense", currency="USD"),
            ),
            collection=collection,
            money_values=single,
        )
        assert match == RecordMatch("definite", None)

    def test_amount_exact_numeric_equality_without_scale(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        match = classify_record_match(
            verified,
            _query(collection, money=MoneyFilter(amount="1.5")),
            collection=collection,
            money_values=(_money(amount="1.50"),),
        )
        assert match == RecordMatch("definite", None)
        match = classify_record_match(
            verified,
            _query(collection, money=MoneyFilter(amount="1.51")),
            collection=collection,
            money_values=(_money(amount="1.50"),),
        )
        assert match == RecordMatch("excluded", "non_time_filter")

    def test_low_decimal_context_does_not_change_equality(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        with localcontext() as context:
            context.prec = 2
            match = classify_record_match(
                verified,
                _query(collection, money=MoneyFilter(amount="1.5")),
                collection=collection,
                money_values=(_money(amount="1.50"),),
            )
        assert match == RecordMatch("definite", None)
        with localcontext() as context:
            context.prec = 2
            match = classify_record_match(
                verified,
                _query(collection, money=MoneyFilter(amount="1.500001")),
                collection=collection,
                money_values=(_money(amount="1.50"),),
            )
        assert match == RecordMatch("excluded", "non_time_filter")

    def test_currency_and_category_exact(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        values = (_money(),)
        match = classify_record_match(
            verified,
            _query(collection, money=MoneyFilter(currency="USD")),
            collection=collection,
            money_values=values,
        )
        assert match == RecordMatch("definite", None)
        match = classify_record_match(
            verified,
            _query(collection, money=MoneyFilter(currency="EUR")),
            collection=collection,
            money_values=values,
        )
        assert match == RecordMatch("excluded", "non_time_filter")
        match = classify_record_match(
            verified,
            _query(collection, money=MoneyFilter(role="expense")),
            collection=collection,
            money_values=values,
        )
        assert match == RecordMatch("definite", None)
        match = classify_record_match(
            verified,
            _query(collection, money=MoneyFilter(role="fine")),
            collection=collection,
            money_values=values,
        )
        assert match == RecordMatch("excluded", "non_time_filter")

    def test_no_money_field_names_assumed_in_payload(self) -> None:
        verified = _build_verified_claim(payload={"value": 1})
        collection = _collection(verified)
        match = classify_record_match(
            verified,
            _query(collection, money=MoneyFilter(category="fee")),
            collection=collection,
            money_values=(_money(),),
        )
        assert match == RecordMatch("definite", None)


class TestTimeMatch:
    def test_no_time_filter_is_definite(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        match = classify_record_match(verified, _query(collection), collection=collection)
        assert match == RecordMatch("definite", None)

    def test_unknown_claim_time_is_unknown_time(self) -> None:
        verified = _build_verified_claim(time=_interval_time("2026-03-01", "2026-03-31"))
        collection = _collection(verified)
        match = classify_record_match(
            verified,
            _query(collection, time=_time_filter()),
            collection=collection,
        )
        assert match == RecordMatch("definite", None)
        unknown = _build_verified_claim(
            time=TimeValue(kind="unknown", basis="record-match-test-basis")
        )
        match = classify_record_match(
            unknown,
            _query(collection, time=_time_filter()),
            collection=collection,
        )
        assert match == RecordMatch("unknown_time", None)

    def test_definite_possible_and_excluded_intervals(self) -> None:
        collection = _collection(_build_verified_claim())
        inside = _build_verified_claim(time=_interval_time("2026-03-01", "2026-03-31"))
        match = classify_record_match(
            inside,
            _query(collection, time=_time_filter()),
            collection=collection,
        )
        assert match == RecordMatch("definite", None)
        overlapping = _build_verified_claim(
            time=_interval_time("2025-12-15", "2026-01-05")
        )
        match = classify_record_match(
            overlapping,
            _query(collection, time=_time_filter()),
            collection=collection,
        )
        assert match == RecordMatch("possible", None)
        outside = _build_verified_claim(time=_interval_time("2020-01-01", "2020-01-31"))
        match = classify_record_match(
            outside,
            _query(collection, time=_time_filter()),
            collection=collection,
        )
        assert match == RecordMatch("excluded", "time_outside_period")

    def test_non_time_filters_apply_before_time(self) -> None:
        verified = _build_verified_claim(time=_interval_time("2020-01-01", "2020-01-31"))
        collection = _collection(verified)
        match = classify_record_match(
            verified,
            _query(
                collection,
                interpretations=(),
                time=_time_filter(),
            ),
            collection=collection,
        )
        assert match == RecordMatch("excluded", "non_time_filter")
        match = classify_record_match(
            verified,
            _query(
                collection,
                money=MoneyFilter(category="missing"),
                time=_time_filter(),
            ),
            collection=collection,
            money_values=(_money(),),
        )
        assert match == RecordMatch("excluded", "non_time_filter")


class TestMalformedBoundaries:
    def test_wrong_verified_query_collection_types_raise(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        with pytest.raises(ValueError):
            classify_record_match("claim", _query(collection), collection=collection)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            classify_record_match(verified, {"collection_id": "x"}, collection=collection)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            classify_record_match(verified, _query(collection), collection="collection")  # type: ignore[arg-type]

    def test_money_values_must_be_tuple_or_none(self) -> None:
        verified = _build_verified_claim()
        collection = _collection(verified)
        with pytest.raises(ValueError):
            classify_record_match(
                verified,
                _query(collection, money=MoneyFilter(category="fee")),
                collection=collection,
                money_values=[_money()],  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError):
            classify_record_match(
                verified,
                _query(collection, money=MoneyFilter(category="fee")),
                collection=collection,
                money_values=(_money(), "not-money"),  # type: ignore[arg-type]
            )
        match = classify_record_match(
            verified,
            _query(collection),
            collection=collection,
            money_values=(_money(),),
        )
        assert match == RecordMatch("definite", None)

    def test_record_match_is_frozen(self) -> None:
        match = RecordMatch("definite", None)
        with pytest.raises(Exception):
            match.disposition = "excluded"  # type: ignore[misc]
        assert match == RecordMatch("definite", None)
        assert replace(match, disposition="possible") == RecordMatch("possible", None)
