"""Offline checks of the rendered text and the safety checks in ``cypher_dialect`` (#1220)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J, dialect_for, literal_identifier
from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.memory_queries import MemoryQueryRepository


def test_dialect_for_picks_falkor_only_for_a_falkor_repository(tmp_path: Path) -> None:
    assert dialect_for(FalkorLiteRepository(tmp_path / "g.rdb")) is FALKOR
    assert dialect_for(object()) is NEO4J
    assert FALKOR.native and not NEO4J.native


def test_element_id() -> None:
    assert NEO4J.element_id("r") == "elementId(r)"
    assert FALKOR.element_id("r") == "toString(id(r))"


def test_now_binds_a_parameter_only_on_falkor() -> None:
    assert NEO4J.now("merge_now") == "datetime()"
    assert NEO4J.now_params("merge_now") == {}
    assert FALKOR.now("merge_now") == "$merge_now"
    params = FALKOR.now_params("merge_now")
    assert list(params) == ["merge_now"] and isinstance(params["merge_now"], str)


def test_now_shifted_binds_the_instant_only_on_falkor() -> None:
    assert NEO4J.now_shifted("lease_seconds", param="deadline", later=True) == (
        "datetime() + duration({seconds: $lease_seconds})"
    )
    assert NEO4J.now_shifted("recheck_s", param="cutoff", later=False) == (
        "datetime() - duration({seconds: $recheck_s})"
    )
    assert FALKOR.now_shifted("lease_seconds", param="deadline", later=True) == "$deadline"
    assert FALKOR.now_shifted("recheck_s", param="cutoff", later=False) == "$cutoff"


@pytest.mark.parametrize("bad", ["", "1x", "a-b", "x; MATCH (n) DELETE n", "$p"])
def test_now_shifted_validates_both_parameter_names(bad: str) -> None:
    with pytest.raises(ValueError):
        NEO4J.now_shifted(bad, param="ok", later=True)
    with pytest.raises(ValueError):
        FALKOR.now_shifted("ok", param=bad, later=True)


@pytest.mark.parametrize("bad", ["", "1x", "a-b", "x; MATCH (n) DELETE n", "$p"])
def test_parameter_names_are_validated(bad: str) -> None:
    with pytest.raises(ValueError):
        FALKOR.now(bad)
    with pytest.raises(ValueError):
        NEO4J.labels(bad, ["A"])


def test_is_string_not_null() -> None:
    assert NEO4J.is_string_not_null("f.uuid") == "(f.uuid IS :: STRING NOT NULL)"
    assert FALKOR.is_string_not_null("f.uuid") == "(f.uuid IS NOT NULL AND typeOf(f.uuid) = 'String')"


def test_bound_instant_and_stored_type() -> None:
    assert NEO4J.instant_parameter("cutoff") == "datetime($cutoff)"
    assert FALKOR.instant_parameter("cutoff") == "$cutoff"
    assert NEO4J.is_stored_instant_type("a.valid_at") == "a.valid_at IS :: ZONED DATETIME NOT NULL"
    assert FALKOR.is_stored_instant_type("a.valid_at") == FALKOR.is_string_not_null("a.valid_at")
    for dialect in (NEO4J, FALKOR):
        with pytest.raises(ValueError):
            dialect.instant_parameter("$cutoff")


def test_labels() -> None:
    assert NEO4J.labels("ls", ["Entity", "Person"]) == (":$($ls)", {"ls": ["Entity", "Person"]})
    assert FALKOR.labels("ls", ["Entity", "Person"]) == (":`Entity`:`Person`", {})
    with pytest.raises(ValueError):
        FALKOR.labels("ls", [])


@pytest.mark.parametrize("bad", ["", "A B", "A`) DETACH DELETE (n", "A:B", "1A", None, 3])
def test_literal_identifier_refuses_anything_but_a_plain_identifier(bad: object) -> None:
    with pytest.raises(ValueError):
        literal_identifier(bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        FALKOR.labels("ls", ["Entity", bad])  # type: ignore[list-item]


def test_literal_identifier_backticks_a_plain_identifier() -> None:
    assert literal_identifier("RELATES_TO") == "`RELATES_TO`"


def test_falkor_now_is_encode_instant_spelling() -> None:
    from datetime import UTC, datetime

    from menhir.infrastructure.cypher_dialect import _falkor_now
    from menhir.infrastructure.falkor import decode_instant, encode_instant

    value = _falkor_now()
    assert encode_instant(value) == value
    assert abs((decode_instant(value) - datetime.now(UTC)).total_seconds()) < 5


def test_vector() -> None:
    assert NEO4J.vector("row.emb") == "row.emb"
    assert FALKOR.vector("row.emb") == "vecf32(row.emb)"


def test_instant_value_encodes_only_on_falkor() -> None:
    aware = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert NEO4J.instant_value(aware) is aware
    assert FALKOR.instant_value(aware) == encode_instant(aware)
    assert FALKOR.instant_value("2026-01-02T03:04:05Z") == encode_instant(aware)
    assert FALKOR.instant_value(None) is None
    assert NEO4J.instant_value(None) is None
    with pytest.raises(TypeError):
        FALKOR.instant_value(5)


def test_remove_keys() -> None:
    assert (
        NEO4J.remove_keys("n", ["a", "b"])
        == 'FOREACH (k IN [k IN keys(n) WHERE k IN ["a", "b"]] | REMOVE n[k])'
    )
    assert FALKOR.remove_keys("n", ["a", "b"]) == "REMOVE n.`a`, n.`b`"


def test_remove_keys_with_no_keys_is_a_no_op_on_both_engines() -> None:
    assert NEO4J.remove_keys("n", []) == "SET n += {}"
    assert FALKOR.remove_keys("n", []) == "SET n += {}"


def test_keep_only_keys() -> None:
    assert (
        NEO4J.keep_only_keys("n", ["b", "a"], prefix="tmp_", prefixed=["tmp_x"])
        == "FOREACH (k IN [k IN keys(n) WHERE NOT k IN [\"a\", \"b\"]"
        " AND NOT k STARTS WITH 'tmp_'] | REMOVE n[k])"
    )
    assert (
        FALKOR.keep_only_keys("n", ["b", "a"], prefix="tmp_", prefixed=["tmp_x"])
        == "SET n = {`a`: n.`a`, `b`: n.`b`, `tmp_x`: n.`tmp_x`}"
    )


def test_keep_only_keys_with_nothing_to_keep() -> None:
    assert (
        NEO4J.keep_only_keys("n", [], prefix="tmp_", prefixed=[])
        == "FOREACH (k IN [k IN keys(n) WHERE NOT k IN [] AND NOT k STARTS WITH 'tmp_']"
        " | REMOVE n[k])"
    )
    assert FALKOR.keep_only_keys("n", [], prefix="tmp_", prefixed=[]) == "SET n = {}"


@pytest.mark.parametrize("bad", ["", "a`b", "a b", "1a"])
def test_remove_keys_and_keep_only_keys_refuse_unsafe_names(bad: str) -> None:
    with pytest.raises(ValueError):
        NEO4J.remove_keys(bad, ["a"])
    with pytest.raises(ValueError):
        FALKOR.remove_keys("n", [bad])
    with pytest.raises(ValueError):
        NEO4J.keep_only_keys("n", [bad], prefix="p", prefixed=[])
    with pytest.raises(ValueError):
        FALKOR.keep_only_keys("n", [], prefix=bad, prefixed=["x"])
    with pytest.raises(ValueError):
        FALKOR.keep_only_keys("n", [], prefix="p", prefixed=[bad])


class _StubGraphStore:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def execute(self, query: str, params: dict[str, object] | None = None, **_kw: object) -> list[dict[str, object]]:
        self.calls.append((query, dict(params or {})))
        return []


class _StubFalkorStore(_StubGraphStore):
    cypher_engine = "falkor"


class _StubNeo4jStore(_StubGraphStore):
    cypher_engine = "neo4j"


def test_shared_repositories_follow_cypher_engine_marker_not_isinstance() -> None:
    """#1220: scalar_view, temporal, and tool_event repositories dispatch via dialect_for."""
    from menhir.infrastructure.temporal_repository import TemporalRepository
    from menhir.infrastructure.tool_event_repository import ToolEventRepository
    from menhir.infrastructure.view_repository import ViewRepository

    falkor_store = _StubFalkorStore()
    neo4j_store = _StubNeo4jStore()

    # TemporalRepository
    assert TemporalRepository(falkor_store)._instant_parameter("now") == "$now"
    assert TemporalRepository(neo4j_store)._instant_parameter("now") == "datetime($now)"
    TemporalRepository(falkor_store).list_in_window(window_days=7)
    TemporalRepository(neo4j_store).list_in_window(window_days=7)
    assert "window_start" in falkor_store.calls[-1][1]
    assert "duration(" in neo4j_store.calls[-1][0]

    # ToolEventRepository
    ToolEventRepository(falkor_store)._stale_anchored_memories_impl()
    ToolEventRepository(neo4j_store)._stale_anchored_memories_impl()
    assert "_sem_active" in falkor_store.calls[-1][0]
    assert "_sem_active" not in neo4j_store.calls[-1][0]
    ToolEventRepository(falkor_store).dirty_stats()
    ToolEventRepository(neo4j_store).dirty_stats()
    assert "CALL () {" not in falkor_store.calls[-1][0]
    assert "CALL () {" in neo4j_store.calls[-1][0]

    # ScalarViewRepositoryMixin (via ViewRepository)
    falkor_views = ViewRepository(falkor_store)
    neo4j_views = ViewRepository(neo4j_store)
    assert "view_evidence" in falkor_views._view_evidence_lookup
    assert falkor_views._view_evidence_lookup != ""
    assert neo4j_views._view_evidence_lookup == ""
    assert "n, view_evidence" in falkor_views._view_visibility_filter
    assert "view_evidence" not in neo4j_views._view_visibility_filter


def test_cosine_similarity() -> None:
    # Both engines round to 6 decimals so mathematically tied scores compare equal.
    assert NEO4J.cosine_similarity("n.v", "$q") == (
        "round((vector.similarity.cosine(n.v, $q)) * 1000000.0) / 1000000.0"
    )
    assert FALKOR.cosine_similarity("n.v", "$q") == (
        "round(((2 - vec.cosineDistance(n.v, vecf32($q))) / 2) * 1000000.0) / 1000000.0"
    )


def test_assertion_search_uses_dialect_cosine_similarity() -> None:
    falkor = _StubFalkorStore()
    repo = MemoryQueryRepository(falkor)
    assert repo._search_assertion_embeddings_impl([1.0, 0.0], native=True) == []
    query, params = falkor.calls[-1]
    assert (
        "(2 - vec.cosineDistance(a.name_embedding, vecf32($query_vector))) / 2"
        in query
    )
    assert "vecf32(a.name_embedding)" not in query
    assert params["query_vector"] == [1.0, 0.0]

    neo4j = _StubNeo4jStore()
    repo = MemoryQueryRepository(neo4j)
    assert repo._search_assertion_embeddings_impl([1.0, 0.0]) == []
    query, params = neo4j.calls[-1]
    assert "vector.similarity.cosine(a.name_embedding, $query_vector)" in query
    assert params["query_vector"] == [1.0, 0.0]


def test_episode_search_uses_dialect_cosine_similarity() -> None:
    falkor = _StubFalkorStore()
    repo = MemoryQueryRepository(falkor)
    assert repo._search_episode_embeddings_impl([1.0, 0.0], native=True) == []
    query, params = falkor.calls[-1]
    assert (
        "(2 - vec.cosineDistance(vecf32(n.content_embedding), vecf32($query_vector))) / 2"
        in query
    )
    assert params["query_vector"] == [1.0, 0.0]

    neo4j = _StubNeo4jStore()
    repo = MemoryQueryRepository(neo4j)
    assert repo._search_episode_embeddings_impl([1.0, 0.0]) == []
    query, params = neo4j.calls[-1]
    assert "vector.similarity.cosine(n.content_embedding, $query_vector)" in query
    assert params["query_vector"] == [1.0, 0.0]


def test_cosine_similarity_py_uses_neo4j_scale() -> None:
    py = MemoryQueryRepository._cosine_similarity_py
    assert py([1.0, 0.0], [1.0, 0.0]) == 1.0
    assert py([1.0, 0.0], [0.0, 1.0]) == 0.5
    assert py([1.0, 0.0], [-1.0, 0.0]) == 0.0
    assert py([0.0, 0.0], [1.0, 0.0]) is None
    assert py([1.0], [1.0, 0.0]) is None


def test_no_reader_hands_a_stored_target_date_to_date() -> None:
    """#1979: Neo4j's date() raises on one bad stored value and fails the query for every namespace."""
    import re
    from pathlib import Path

    import menhir

    parses = re.compile(r"\bdate(time)?\(\s*\w+\.target_date")
    root = Path(menhir.__file__).parent
    found = [
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if parses.search(path.read_text(encoding="utf-8"))
    ]
    assert found == [], "compare target_day_cypher() from menhir.infrastructure.cypher instead"
