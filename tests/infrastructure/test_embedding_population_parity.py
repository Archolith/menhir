"""Embedding-population surfaces return the SAME answers on BOTH engines.

Each test seeds one unique namespace, drives a real repository call through
``build_graph_backend``, and asserts one
engine-independent expected value (hard-coded, not merely no-exception).
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.secret_scrub import SOURCE_EMBEDDING_INPUT_VERSION
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.graph_backend import build_graph_backend

pytestmark = [pytest.mark.online]


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "parity.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def ns(store: Any) -> Iterator[str]:
    """One unique namespace per test; every node stamped with it is deleted on teardown."""
    value = f"parity-{uuidlib.uuid4()}"
    yield value
    store.execute(
        "MATCH (n) WHERE n.namespace = $ns OR n.group_id = $ns DETACH DELETE n",
        params={"ns": value},
    )


def _is_falkor(store: Any) -> bool:
    return type(store).__name__ == "FalkorLiteRepository"


def _instant(store: Any, value: datetime) -> Any:
    """FalkorDB stores instants as encoded strings; Neo4j takes datetimes."""
    return encode_instant(value) if _is_falkor(store) else value


def _seed(store: Any, ns: str, suffix: str, **overrides: Any) -> str:
    uuid_value = f"{ns}-{suffix}"
    properties: dict[str, Any] = {
        "uuid": uuid_value,
        "namespace": ns,
        "group_id": ns,
        "content": "hello",
        "processing_state": "READY",
        "scope": "PERSISTENT",
        "freshness": "ACTIVE",
        **overrides,
    }
    store.execute("CREATE (n:Episodic) SET n = $p", params={"p": properties})
    return uuid_value


@pytest.fixture
def population(store: Any, ns: str) -> dict[str, str]:
    """The full embedding-population dataset in one namespace, as suffix -> uuid."""
    now = datetime.now(UTC)
    uuids = {
        "a_ok": _seed(store, ns, "a_ok"),
        "b_cand": _seed(store, ns, "b_cand", scope="CANDIDATE"),
        "c_gone": _seed(store, ns, "c_gone", freshness="GONE"),
        "d_retired": _seed(store, ns, "d_retired", memory_retired=True),
        "e_erased": _seed(store, ns, "e_erased", erased_at="2026-01-01T00:00:00+00:00"),
        "f_marked": _seed(store, ns, "f_marked"),
        "g_blank": _seed(store, ns, "g_blank", content="   "),
        "h_fail2d": _seed(
            store, ns, "h_fail2d",
            source_embedding_failures=5,
            source_embedding_last_failed_at=_instant(store, now - timedelta(days=2)),
        ),
        "i_fail8d": _seed(
            store, ns, "i_fail8d",
            source_embedding_failures=5,
            source_embedding_last_failed_at=_instant(store, now - timedelta(days=8)),
        ),
        "j_under": _seed(
            store, ns, "j_under",
            source_embedding_failures=2,
            source_embedding_last_failed_at=_instant(store, now - timedelta(hours=1)),
        ),
        "k_nulllast": _seed(store, ns, "k_nulllast", source_embedding_failures=5),
        "l_pending": _seed(store, ns, "l_pending", processing_state="PENDING"),
        "m_failedst": _seed(store, ns, "m_failedst", processing_state="FAILED"),
        "n_current": _seed(
            store, ns, "n_current",
            content_embedding=[0.1, 0.2],
            content_embedding_model="m",
            content_embedding_at="2026-01-02T00:00:00+00:00",
            ingest_embedding_input_version=SOURCE_EMBEDDING_INPUT_VERSION,
            ingest_embedding_input_sha256="a" * 64,
            ingest_embedding_input_at="2026-01-02T00:00:00+00:00",
        ),
    }
    store.execute(
        "CREATE (m:ErasureMarker {subject_uuid: $uuid, namespace: $ns, group_id: $ns})",
        params={"uuid": uuids["f_marked"], "ns": ns},
    )
    return uuids


#: The population rows the default missing-content listing must return, in uuid order.
_DEFAULTS = ["a_ok", "d_retired", "h_fail2d", "i_fail8d", "j_under", "k_nulllast",
             "l_pending", "m_failedst"]
#: The settled rows the re-embed listing must return for the current model.
_SETTLED = ["a_ok", "d_retired", "h_fail2d", "i_fail8d", "j_under", "k_nulllast",
            "m_failedst"]


def _suffixes(rows: list[dict[str, object]], ns: str) -> list[str]:
    return sorted(str(row["uuid"]).removeprefix(f"{ns}-") for row in rows)


def _missing(store: Any, ns: str, **overrides: Any) -> list[dict[str, object]]:
    return build_graph_backend(store).episodes().list_episodes_missing_content_embedding(
        namespace=ns,
        limit=100,
        after_uuid=overrides.pop("after_uuid", None),
        model=overrides.pop("model", None),
        ready_only=overrides.pop("ready_only", False),
        settled_only=overrides.pop("settled_only", False),
        max_failures=overrides.pop("max_failures", None),
    )


def _reembed(store: Any, ns: str, **overrides: Any) -> list[dict[str, object]]:
    return build_graph_backend(store).episodes().list_episodes_needing_reembed(
        [ns],
        model=overrides.pop("model"),
        uuids=overrides.pop("uuids", None),
        after_uuid=overrides.pop("after_uuid", None),
        limit=500,
    )


def test_missing_content_embedding_defaults(
    store: Any, ns: str, population: dict[str, str],
) -> None:
    assert _suffixes(_missing(store, ns), ns) == _DEFAULTS


@pytest.mark.parametrize("max_failures", [5, 3])
def test_missing_content_embedding_max_failures(
    store: Any, ns: str, population: dict[str, str], max_failures: int,
) -> None:
    # h_fail2d (2 days old) is inside the 7-day cooldown and stays listed; i_fail8d and
    # k_nulllast (no stamp at all) are excluded once the count reaches the cap.
    assert _suffixes(_missing(store, ns, max_failures=max_failures), ns) == [
        "a_ok", "d_retired", "i_fail8d", "j_under", "l_pending", "m_failedst",
    ]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("m", _DEFAULTS),
        ("other", [*_DEFAULTS, "n_current"]),
    ],
)
def test_missing_content_embedding_model_filter(
    store: Any, ns: str, population: dict[str, str], model: str, expected: list[str],
) -> None:
    assert _suffixes(_missing(store, ns, model=model), ns) == expected


def test_missing_content_embedding_ready_only(
    store: Any, ns: str, population: dict[str, str],
) -> None:
    assert _suffixes(_missing(store, ns, ready_only=True), ns) == [
        "a_ok", "d_retired", "h_fail2d", "i_fail8d", "j_under", "k_nulllast",
    ]


def test_missing_content_embedding_settled_only(
    store: Any, ns: str, population: dict[str, str],
) -> None:
    assert _suffixes(_missing(store, ns, settled_only=True), ns) == _SETTLED


def test_missing_content_embedding_after_uuid(
    store: Any, ns: str, population: dict[str, str],
) -> None:
    assert _suffixes(_missing(store, ns, after_uuid=f"{ns}-d_retired"), ns) == [
        "h_fail2d", "i_fail8d", "j_under", "k_nulllast", "l_pending", "m_failedst",
    ]


def test_missing_content_embedding_limit(
    store: Any, ns: str, population: dict[str, str],
) -> None:
    rows = build_graph_backend(store).episodes().list_episodes_missing_content_embedding(
        namespace=ns, limit=3, after_uuid=None, model=None,
        ready_only=False, settled_only=False, max_failures=None,
    )
    assert _suffixes(rows, ns) == ["a_ok", "d_retired", "h_fail2d"]


def test_reembed_listing_current_model(
    store: Any, ns: str, population: dict[str, str],
) -> None:
    # n_current carries a current receipt for "m"; l_pending is not settled.
    assert _suffixes(_reembed(store, ns, model="m"), ns) == _SETTLED


def test_reembed_listing_other_model(
    store: Any, ns: str, population: dict[str, str],
) -> None:
    assert _suffixes(_reembed(store, ns, model="other"), ns) == [*_SETTLED, "n_current"]


def test_reembed_listing_uuid_restriction(
    store: Any, ns: str, population: dict[str, str],
) -> None:
    rows = _reembed(
        store, ns,
        model="other",
        uuids=[population["a_ok"], population["n_current"], population["b_cand"]],
    )
    assert _suffixes(rows, ns) == ["a_ok", "n_current"]


def test_reembed_listing_after_uuid(
    store: Any, ns: str, population: dict[str, str],
) -> None:
    assert _suffixes(_reembed(store, ns, model="m", after_uuid=f"{ns}-h_fail2d"), ns) == [
        "i_fail8d", "j_under", "k_nulllast", "m_failedst",
    ]


def test_snapshot_coverage_counts_only_the_embedding_population(
    store: Any, ns: str, population: dict[str, str],
) -> None:
    _inventory, coverage = build_graph_backend(store).read_snapshot_receipts(
        [ns], max_embedding_failures=3, embedding_model="m"
    )
    assert coverage is not None
    # a_ok, d_retired, h_fail2d, i_fail8d, j_under, k_nulllast, l_pending, m_failedst,
    # n_current: CANDIDATE, GONE, erased, marked and blank episodes are not counted.
    assert coverage.expected == 9


def test_population_excludes_candidate_and_gone_from_every_listing(
    store: Any, ns: str, population: dict[str, str],
) -> None:
    _inventory, coverage = build_graph_backend(store).read_snapshot_receipts(
        [ns], max_embedding_failures=3, embedding_model="m"
    )
    assert coverage is not None
    assert coverage.expected == 9
    for rows in (_missing(store, ns), _reembed(store, ns, model="other")):
        suffixes = _suffixes(rows, ns)
        assert "b_cand" not in suffixes
        assert "c_gone" not in suffixes


def test_record_source_embedding_failures(store: Any, ns: str) -> None:
    eps = build_graph_backend(store).episodes()
    r_a = _seed(store, ns, "r_a")
    r_b = _seed(store, ns, "r_b", source_embedding_failures=2)
    r_c = _seed(store, ns, "r_c", source_embedding_failures=4)

    def counts() -> list[object]:
        rows = store.execute(
            "MATCH (n:Episodic {uuid: $u}) "
            "RETURN n.source_embedding_failures AS f, "
            "n.source_embedding_last_failed_at IS NOT NULL AS stamped",
            params={"u": r_a},
        )
        rows_b = store.execute(
            "MATCH (n:Episodic {uuid: $u}) "
            "RETURN n.source_embedding_failures AS f, "
            "n.source_embedding_last_failed_at IS NOT NULL AS stamped",
            params={"u": r_b},
        )
        rows_c = store.execute(
            "MATCH (n:Episodic {uuid: $u}) "
            "RETURN n.source_embedding_failures AS f, "
            "n.source_embedding_last_failed_at IS NOT NULL AS stamped",
            params={"u": r_c},
        )
        return [rows[0]["f"], rows_b[0]["f"], rows_c[0]["f"],
                rows[0]["stamped"], rows_b[0]["stamped"], rows_c[0]["stamped"]]

    assert eps.record_source_embedding_failures([r_a, r_b, r_c], 3) == {r_b: 3, r_c: 5}
    assert counts() == [1, 3, 5, True, True, True]
    # Without a limit every episode is bumped again and nothing is reported.
    assert eps.record_source_embedding_failures([r_a, r_b, r_c], None) == {}
    assert counts() == [2, 4, 6, True, True, True]
    assert eps.record_source_embedding_failures([], 3) == {}
