"""Independent match-priority and invalid-result boundary regressions."""
import pytest
from menhir.domain.document_record_match import RecordMatch, classify_record_match
from menhir.domain.document_records_query import ActorFilter, MoneyFilter
from tests.domain.test_document_record_match import _build_verified_claim, _collection, _query


@pytest.mark.parametrize("filters", [
    {"payload_kind": "different"}, {"payload_schema_versions": ()},
    {"interpretations": ()}, {"source_classifications": ()},
    {"review_statuses": ()}, {"actor": ActorFilter(name="absent")},
])
def test_known_nonmatches_do_not_become_unsupported_money(filters):
    verified = _build_verified_claim()
    collection = _collection(verified)
    result = classify_record_match(
        verified, _query(collection, money=MoneyFilter(currency="USD"), **filters),
        collection=collection, money_values=None,
    )
    assert result == RecordMatch("excluded", "non_time_filter")


@pytest.mark.parametrize("disposition,reason", [([],None), ({},None), ("excluded", []), ("unsupported", {})])
def test_invalid_result_containers_raise_value_error(disposition,reason):
    with pytest.raises(ValueError):
        RecordMatch(disposition,reason)
