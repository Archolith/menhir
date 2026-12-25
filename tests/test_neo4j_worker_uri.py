"""Worker-to-Neo4j URI selection used by tests/conftest.py pytest_configure."""
from types import SimpleNamespace

import pytest

from tests._neo4j_worker_uri import (
    apply_worker_uri,
    forbid_worker_replacement,
    select_worker_uri,
)

URIS = "bolt://a:7687,bolt://b:7687,bolt://c:7687"


@pytest.mark.parametrize(
    ("worker", "expected"),
    [("gw0", "bolt://a:7687"), ("gw1", "bolt://b:7687"), ("gw2", "bolt://c:7687")],
)
def test_workers_map_to_their_index(worker: str, expected: str) -> None:
    assert select_worker_uri(URIS, worker) == expected


@pytest.mark.parametrize(("worker", "expected"), [("gw3", "bolt://a:7687"), ("gw7", "bolt://b:7687")])
def test_worker_index_wraps_around(worker: str, expected: str) -> None:
    assert select_worker_uri(URIS, worker) == expected


@pytest.mark.parametrize("worker", [None, ""])
def test_no_worker_uses_first_entry(worker: str | None) -> None:
    assert select_worker_uri(URIS, worker) == "bolt://a:7687"


@pytest.mark.parametrize("uris", [None, "", "  ", " , "])
def test_unset_or_empty_list_selects_nothing(uris: str | None) -> None:
    assert select_worker_uri(uris, "gw1") is None


def test_entries_are_stripped() -> None:
    assert select_worker_uri(" bolt://a:7687 , bolt://b:7687 ", "gw1") == "bolt://b:7687"


def test_apply_sets_uri_for_worker() -> None:
    env = {"MENHIR_TEST_NEO4J_URIS": URIS, "PYTEST_XDIST_WORKER": "gw2"}
    assert apply_worker_uri(env) == "bolt://c:7687"
    assert env["MENHIR_TEST_NEO4J_URI"] == "bolt://c:7687"


@pytest.mark.parametrize("uris", [None, ""])
def test_apply_leaves_uri_untouched_without_list(uris: str | None) -> None:
    env = {"MENHIR_TEST_NEO4J_URI": "bolt://keep:7687", "PYTEST_XDIST_WORKER": "gw1"}
    if uris is not None:
        env["MENHIR_TEST_NEO4J_URIS"] = uris
    assert apply_worker_uri(env) is None
    assert env["MENHIR_TEST_NEO4J_URI"] == "bolt://keep:7687"


@pytest.mark.parametrize(
    ("uris", "given", "expected"),
    [(URIS, None, "0"), (URIS, "2", "2"), (None, None, None), (" , ", None, None)],
)
def test_a_crashed_worker_is_not_replaced_when_each_has_a_database(
    uris: str | None, given: str | None, expected: str | None
) -> None:
    option = SimpleNamespace(maxworkerrestart=given)
    forbid_worker_replacement(option, {} if uris is None else {"MENHIR_TEST_NEO4J_URIS": uris})
    assert option.maxworkerrestart == expected


def test_no_restart_option_without_xdist() -> None:
    option = SimpleNamespace()
    forbid_worker_replacement(option, {"MENHIR_TEST_NEO4J_URIS": URIS})
    assert not hasattr(option, "maxworkerrestart")
