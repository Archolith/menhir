from decimal import Decimal, localcontext

import pytest

from menhir.domain.document_money import MoneyValue
from menhir.domain.document_records_query import (
    ActorFilter,
    MoneyFilter,
    RecordsQuery,
    records_query_bytes,
    records_query_digest,
)
from menhir.domain.document_time import IntervalEndpoint
from menhir.domain.document_time_query import TimeFilter

NS = "tenant-a"


def day_filter(start="2024-01-01", end="2024-12-31"):
    return TimeFilter(
        IntervalEndpoint(start, "day"), IntervalEndpoint(end, "day")
    )


def full_query(**overrides):
    fields = {
        "collection_id": "col-1",
        "page_size": 100,
    }
    fields.update(overrides)
    return RecordsQuery(**fields)


# --- defaults and frozen validation ----------------------------------------


def test_defaults_are_unset_with_default_page_size():
    query = RecordsQuery(collection_id="col-1")
    assert query.payload_kind is None
    assert query.payload_schema_versions is None
    assert query.money is None
    assert query.time is None
    assert query.actor is None
    assert query.interpretations is None
    assert query.source_classifications is None
    assert query.review_statuses is None
    assert query.page_size == 100
    assert query.cursor is None


def test_frozen_dataclasses_refuse_mutation():
    query = full_query()
    money = MoneyFilter(amount="1.50", currency="USD")
    with pytest.raises(Exception):
        query.collection_id = "other"
    with pytest.raises(Exception):
        money.amount = "2.00"


def test_empty_money_filter_is_accepted_and_restricts_nothing_by_itself():
    query = full_query(money=MoneyFilter())
    assert query.money.amount is None
    assert query.money.currency is None
    assert query.money.amount_decimal is None
    assert records_query_digest(query, namespace=NS)


def test_blank_and_wrong_scalar_types_are_refused():
    with pytest.raises(ValueError):
        RecordsQuery(collection_id="")
    with pytest.raises(ValueError):
        RecordsQuery(collection_id="   ")
    with pytest.raises(ValueError):
        RecordsQuery(collection_id=7)
    with pytest.raises(ValueError):
        full_query(payload_kind="")
    with pytest.raises(ValueError):
        full_query(actor=ActorFilter(name="  "))
    with pytest.raises(ValueError):
        full_query(cursor=" ")


def test_optional_strings_preserved_verbatim():
    money = MoneyFilter(category=" invoice ", role="total")
    assert money.category == " invoice "
    actor = ActorFilter(name="  Acme  Co ")
    assert actor.name == "  Acme  Co "


# --- tuple filters: actual tuples, entries, duplicates, empty vs None ------


def test_lists_are_refused_but_tuples_accepted():
    with pytest.raises(ValueError):
        full_query(interpretations=["source_statement"])
    query = full_query(interpretations=("source_statement", "allegation"))
    assert query.interpretations == ("source_statement", "allegation")


@pytest.mark.parametrize("field", [
    "payload_schema_versions",
    "interpretations",
    "source_classifications",
    "review_statuses",
])
def test_duplicate_entries_are_refused(field):
    with pytest.raises(ValueError, match="duplicate"):
        full_query(**{field: ("x", "x")})


def test_empty_tuple_is_distinct_from_none():
    query = full_query(interpretations=())
    assert query.interpretations == ()
    assert query.interpretations is not None
    other = full_query()
    assert other.interpretations is None
    assert (
        records_query_digest(query, namespace=NS)
        != records_query_digest(other, namespace=NS)
    )


def test_blank_tuple_entries_refused():
    with pytest.raises(ValueError):
        full_query(source_classifications=("scan", ""))
    with pytest.raises(ValueError):
        full_query(source_classifications=("scan", 4))


def test_interpretation_and_review_status_vocabularies():
    with pytest.raises(ValueError):
        full_query(interpretations=("rumor",))
    with pytest.raises(ValueError):
        full_query(review_statuses=("maybe",))
    assert full_query(interpretations=("source_statement", "inference", "allegation"))
    assert full_query(review_statuses=("unreviewed", "confirmed", "rejected", "corrected"))


def test_schema_versions_strict_grammar():
    with pytest.raises(ValueError):
        full_query(payload_schema_versions=("1.0",))
    with pytest.raises(ValueError):
        full_query(payload_schema_versions=("01.2.3",))
    with pytest.raises(ValueError):
        full_query(payload_schema_versions=("1.2.3\n",))
    with pytest.raises(ValueError):
        full_query(payload_schema_versions=("1.2.3-beta",))
    with pytest.raises(ValueError):
        full_query(payload_schema_versions=("1.2.x",))
    assert full_query(payload_schema_versions=("0.0.1", "10.20.30"))


def test_nested_filter_types_are_refused():
    with pytest.raises(ValueError):
        full_query(money={"amount": "1.00"})
    with pytest.raises(ValueError):
        full_query(time=("2024-01-01", "2024-12-31"))
    with pytest.raises(ValueError):
        full_query(actor="Acme")


# --- money filter -----------------------------------------------------------


def test_money_amount_grammar_shared_with_money_value():
    with pytest.raises(ValueError):
        MoneyFilter(amount="1.5e3")
    with pytest.raises(ValueError):
        MoneyFilter(amount="+1.50")
    with pytest.raises(ValueError):
        MoneyFilter(amount="01.50")
    with pytest.raises(ValueError):
        MoneyFilter(amount=1.5)
    assert MoneyFilter(amount="1.50").amount == "1.50"


def test_money_currency_shared_validation_no_iso_claim():
    with pytest.raises(ValueError):
        MoneyFilter(currency="usd")
    with pytest.raises(ValueError):
        MoneyFilter(currency="USDX")
    assert MoneyFilter(currency="USD").currency == "USD"


def test_amount_decimal_exact_even_with_low_context_precision():
    with localcontext() as context:
        context.prec = 2
        money = MoneyFilter(amount="1000.01", currency="USD")
        assert money.amount_decimal == Decimal("1000.01")
        assert money.amount_decimal.as_tuple() == Decimal("1000.01").as_tuple()


def test_amount_decimal_none_when_unset():
    assert MoneyFilter().amount_decimal is None


def test_no_dummy_money_value_is_required():
    query = full_query(money=MoneyFilter(amount="2", currency="EUR"))
    assert not isinstance(query.money, MoneyValue)


# --- actor filter -----------------------------------------------------------


def test_actor_filter_is_data_only():
    actor = ActorFilter(name="Acme", entity_id="ent-9")
    assert actor.name == "Acme"
    assert actor.entity_id == "ent-9"
    query = full_query(actor=actor)
    assert query.actor is actor


# --- page size and cursor ----------------------------------------------------


@pytest.mark.parametrize("page_size", [1, 100, 1000])
def test_page_size_bounds_accepted(page_size):
    assert full_query(page_size=page_size).page_size == page_size


@pytest.mark.parametrize("page_size", [0, 1001, -5, True, 2.5, "100"])
def test_page_size_bounds_and_bool_refused(page_size):
    with pytest.raises(ValueError):
        full_query(page_size=page_size)


def test_cursor_optional_nonblank_and_bounded():
    assert full_query(cursor="opaque-token").cursor == "opaque-token"
    with pytest.raises(ValueError):
        full_query(cursor="")
    with pytest.raises(ValueError):
        full_query(cursor="x" * 4097)
    assert full_query(cursor="x" * 4096).cursor is not None


# --- canonical bytes and digest ----------------------------------------------


def test_bytes_are_canonical_and_namespace_is_bound():
    query = full_query()
    encoded = records_query_bytes(query, namespace=NS)
    assert encoded == (
        b'{"namespace":"tenant-a","query":{"actor":null,"collection_id":"col-1",'
        b'"interpretations":null,"money":null,"page_size":100,'
        b'"payload_kind":null,"payload_schema_versions":null,'
        b'"review_statuses":null,"source_classifications":null,"time":null},'
        b'"query_schema_version":1}'
    )
    assert encoded.decode("utf-8")


def test_cursor_is_excluded_from_bytes_and_digest():
    base = full_query()
    with_cursor = full_query(cursor="opaque-token")
    assert (
        records_query_digest(base, namespace=NS)
        == records_query_digest(with_cursor, namespace=NS)
    )
    assert (
        records_query_bytes(base, namespace=NS)
        == records_query_bytes(with_cursor, namespace=NS)
    )


def test_every_filter_field_and_page_size_affects_digest():
    base = full_query()
    changed = [
        full_query(collection_id="col-2"),
        full_query(payload_kind="invoice"),
        full_query(payload_schema_versions=("1.0.0",)),
        full_query(money=MoneyFilter(amount="1.00", currency="USD")),
        full_query(time=day_filter()),
        full_query(actor=ActorFilter(name="Acme")),
        full_query(interpretations=("inference",)),
        full_query(source_classifications=("scanned",)),
        full_query(review_statuses=("confirmed",)),
        full_query(page_size=101),
    ]
    base_digest = records_query_digest(base, namespace=NS)
    for other in changed:
        assert records_query_digest(other, namespace=NS) != base_digest


def test_namespaces_are_bound_and_validated():
    query = full_query()
    assert (
        records_query_digest(query, namespace="tenant-a")
        != records_query_digest(query, namespace="tenant-b")
    )
    with pytest.raises(ValueError):
        records_query_bytes(query, namespace="")
    with pytest.raises(ValueError):
        records_query_bytes(query, namespace="bad namespace!")
    with pytest.raises(ValueError):
        records_query_bytes(query, namespace=None)


def test_set_like_ordering_is_sorted_for_digest_but_duplicates_refused():
    ordered = full_query(interpretations=("allegation", "source_statement"))
    sorted_same = full_query(interpretations=("source_statement", "allegation"))
    assert ordered.interpretations == ("allegation", "source_statement")
    assert (
        records_query_digest(ordered, namespace=NS)
        == records_query_digest(sorted_same, namespace=NS)
    )
    with pytest.raises(ValueError):
        full_query(interpretations=("inference", "inference"))


def test_time_filter_serializes_value_and_precision():
    query = full_query(
        time=TimeFilter(IntervalEndpoint("2024-01", "month"),
                        IntervalEndpoint("2024-03-26", "day"))
    )
    encoded = records_query_bytes(query, namespace=NS)
    assert b'"period":{"precision":"month","value":"2024-01"}' in encoded
    assert b'"period_end":{"precision":"day","value":"2024-03-26"}' in encoded


def test_money_amount_original_spelling_preserved_in_bytes():
    query = full_query(money=MoneyFilter(amount="1.50", currency="USD"))
    encoded = records_query_bytes(query, namespace=NS)
    assert b'"amount":"1.50"' in encoded


def test_unicode_is_preserved_verbatim():
    query = full_query(actor=ActorFilter(name="Acme \u00e9\u00fc"))
    encoded = records_query_bytes(query, namespace=NS)
    assert "Acme \u00e9\u00fc".encode("utf-8") in encoded


def test_unpaired_surrogate_refused_as_value_error():
    with pytest.raises(ValueError):
        full_query(actor=ActorFilter(name="bad \ud800 actor"))


def test_canonical_byte_bounds_refuse_oversized_queries():
    big_collection = "c" * 70_000
    with pytest.raises(ValueError, match="query node"):
        RecordsQuery(collection_id=big_collection)
    with pytest.raises(ValueError, match="encoding exceeds"):
        records_query_bytes(full_query(), namespace="n" * 70_000)


def test_bytes_reject_non_records_query():
    with pytest.raises(ValueError):
        records_query_bytes("not a query", namespace=NS)


def test_cursor_unicode_is_validated_even_though_it_is_not_hashed():
    with pytest.raises(ValueError, match="UTF-8"):
        full_query(cursor="bad \ud800")


@pytest.mark.parametrize("field,values", [
    ("payload_schema_versions", ("1.0.0", "2.0.0")),
    ("source_classifications", ("primary", "secondary")),
    ("review_statuses", ("confirmed", "rejected")),
])
def test_each_set_filter_has_order_independent_identity(field, values):
    first = full_query(**{field: values})
    second = full_query(**{field: tuple(reversed(values))})
    assert records_query_bytes(first, namespace=NS) == records_query_bytes(second, namespace=NS)
    assert getattr(second, field) == tuple(reversed(values))
