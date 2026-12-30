"""Every rendered construct in ``cypher_dialect`` runs on BOTH engines with the same answer (#1220).

The fixture yields the Neo4j test instance and a FalkorDBLite store; each test renders its query
through ``dialect_for(store)`` and checks one engine-independent expected value.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.falkor import decode_instant

pytestmark = [pytest.mark.online]


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "dialect.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def tag(store: Any) -> Iterator[str]:
    value = f"test-dialect-{uuidlib.uuid4()}"
    yield value
    store.execute("MATCH (n {dialect_tag: $t}) DETACH DELETE n", params={"t": value})


def test_element_id_is_a_string_that_identifies_one_relationship(store: Any, tag: str) -> None:
    d = dialect_for(store)
    store.execute(
        "CREATE (a:DialectProbe {dialect_tag: $t})-[:DIALECT_R {k: 1}]->(:DialectProbe {dialect_tag: $t}),"
        " (a)-[:DIALECT_R {k: 2}]->(:DialectProbe {dialect_tag: $t})",
        params={"t": tag},
    )
    rows = store.execute(
        f"MATCH (:DialectProbe {{dialect_tag: $t}})-[r:DIALECT_R]->() "
        f"WITH r.k AS k, {d.element_id('r')} AS rid "
        f"MATCH (:DialectProbe {{dialect_tag: $t}})-[r2:DIALECT_R]->() WHERE {d.element_id('r2')} = rid "
        "RETURN k, rid, collect(r2.k) AS matched ORDER BY k",
        params={"t": tag},
    )
    assert [(row["k"], row["matched"]) for row in rows] == [(1, [1]), (2, [2])]
    ids = [row["rid"] for row in rows]
    assert all(isinstance(i, str) for i in ids)
    assert len(set(ids)) == 2


def test_element_id_of_nodes_is_distinct(store: Any, tag: str) -> None:
    d = dialect_for(store)
    store.execute(
        "CREATE (:DialectProbe {dialect_tag: $t}), (:DialectProbe {dialect_tag: $t})",
        params={"t": tag},
    )
    rows = store.execute(
        f"MATCH (n:DialectProbe {{dialect_tag: $t}}) RETURN {d.element_id('n')} AS nid",
        params={"t": tag},
    )
    ids = [row["nid"] for row in rows]
    assert len(ids) == 2 and len(set(ids)) == 2 and all(isinstance(i, str) for i in ids)


def test_now_is_the_current_instant(store: Any, tag: str) -> None:
    d = dialect_for(store)
    before = datetime.now(UTC).replace(microsecond=0)
    store.execute(
        f"CREATE (:DialectProbe {{dialect_tag: $t, at: {d.now('probe_now')}}})",
        params={"t": tag, **d.now_params("probe_now")},
    )
    rows = store.execute(
        "MATCH (n:DialectProbe {dialect_tag: $t}) RETURN n.at AS at", params={"t": tag}
    )
    raw = rows[0]["at"]
    if hasattr(raw, "to_native"):
        raw = raw.to_native()
    at = decode_instant(raw)
    assert before <= at <= datetime.now(UTC)


def test_now_shifted_is_the_current_instant_moved_by_the_seconds(store: Any, tag: str) -> None:
    d = dialect_for(store)
    shift = 3600
    now = datetime.now(UTC)
    # FalkorDB reads the bound instants; Neo4j reads the seconds. Each binds what its form needs.
    params = {"t": tag, "shift_s": shift}
    if d.native:
        params["later_at"] = (now + timedelta(seconds=shift)).isoformat()
        params["earlier_at"] = (now - timedelta(seconds=shift)).isoformat()
    store.execute(
        "CREATE (:DialectProbe {dialect_tag: $t, "
        f"later: {d.now_shifted('shift_s', param='later_at', later=True)}, "
        f"earlier: {d.now_shifted('shift_s', param='earlier_at', later=False)}}})",
        params=params,
    )
    rows = store.execute(
        "MATCH (n:DialectProbe {dialect_tag: $t}) RETURN n.later AS later, n.earlier AS earlier",
        params={"t": tag},
    )
    got = {}
    for key in ("later", "earlier"):
        raw = rows[0][key]
        if hasattr(raw, "to_native"):
            raw = raw.to_native()
        got[key] = decode_instant(raw)
    slack = timedelta(seconds=60)
    assert abs(got["later"] - (now + timedelta(seconds=shift))) < slack
    assert abs(got["earlier"] - (now - timedelta(seconds=shift))) < slack


def test_is_string_not_null_matches_only_non_null_strings(store: Any, tag: str) -> None:
    d = dialect_for(store)
    store.execute(
        "CREATE (:DialectProbe {dialect_tag: $t, s: 'x', e: '', n: 1, f: 1.5, b: true, l: ['a']})",
        params={"t": tag},
    )
    checks = {key: d.is_string_not_null(f"n.{key}") for key in ("s", "e", "n", "f", "b", "l", "missing")}
    rows = store.execute(
        "MATCH (n:DialectProbe {dialect_tag: $t}) RETURN "
        + ", ".join(f"{expr} AS {key}" for key, expr in checks.items()),
        params={"t": tag},
    )
    assert rows[0] == {
        "s": True, "e": True, "n": False, "f": False, "b": False, "l": False, "missing": False,
    }


def test_vector_stores_the_list_and_reads_it_back(store: Any, tag: str) -> None:
    d = dialect_for(store)
    store.execute(
        f"CREATE (:DialectProbe {{dialect_tag: $t, v: {d.vector('$v')}}})",
        params={"t": tag, "v": [0.5, -0.25]},
    )
    rows = store.execute("MATCH (n:DialectProbe {dialect_tag: $t}) RETURN n.v AS v", params={"t": tag})
    assert [float(x) for x in rows[0]["v"]] == [0.5, -0.25]


def test_vector_stores_a_vector_and_clears_on_null(store: Any, tag: str) -> None:
    d = dialect_for(store)
    write = (
        "MERGE (n:DialectProbe {dialect_tag: $t}) "
        f"SET n.v = {d.vector('$v')}, n.w = {d.vector('row.v')} "
        "RETURN n.v AS v, n.w AS w"
    )
    for value in ([0.5, -0.25], None):
        row = store.execute(
            f"UNWIND $rows AS row {write}", params={"t": tag, "v": value, "rows": [{"v": value}]}
        )[0]
        for stored in (row["v"], row["w"]):
            assert (stored if stored is None else [float(x) for x in stored]) == value
        if value is not None:
            # A plain list would fail or score differently here on FalkorDB.
            score = store.execute(
                "MATCH (n:DialectProbe {dialect_tag: $t}) "
                f"RETURN {d.cosine_similarity('n.v', '$q')} AS cosine",
                params={"t": tag, "q": value},
            )[0]["cosine"]
            assert score == pytest.approx(1.0, abs=1e-6)


def test_cosine_similarity_is_on_the_one_plus_cos_scale(store: Any, tag: str) -> None:
    d = dialect_for(store)
    cases = {
        "identical": ([1.0, 0.0], 1.0),
        "orthogonal": ([0.0, 1.0], 0.5),
        "opposite": ([-1.0, 0.0], 0.0),
    }
    forms = {
        "stored_vector": (d.vector("$v"), "n.v"),
        "plain_list": ("$v", d.vector("n.v")),
    }
    for form, (write, stored) in forms.items():
        for name, (vector, expected) in cases.items():
            store.execute(
                f"CREATE (:DialectProbe {{dialect_tag: $t, form: $form, k: $k, v: {write}}})",
                params={"t": tag, "form": form, "k": name, "v": vector},
            )
            rows = store.execute(
                f"MATCH (n:DialectProbe {{dialect_tag: $t, form: $form, k: $k}}) "
                f"RETURN {d.cosine_similarity(stored, '$q')} AS cosine",
                params={"t": tag, "form": form, "k": name, "q": [1.0, 0.0]},
            )
            assert rows[0]["cosine"] == pytest.approx(expected, abs=1e-6), (form, name)


def test_instant_value_binds_what_instant_parameter_reads(store: Any, tag: str) -> None:
    d = dialect_for(store)
    when = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC).isoformat()
    store.execute(
        f"CREATE (:DialectProbe {{dialect_tag: $t, at: {d.instant_parameter('at')}}})",
        params={"t": tag, "at": d.instant_value(when)},
    )
    rows = store.execute(
        f"MATCH (n:DialectProbe {{dialect_tag: $t}}) RETURN n.at = {d.instant_parameter('at')} AS same",
        params={"t": tag, "at": d.instant_value(when)},
    )
    assert rows[0]["same"] is True


def test_regex_equals_tilde_an_anchored_pattern_matches_the_whole_string(store: Any, tag: str) -> None:
    store.execute(
        "CREATE (:DialectProbe {dialect_tag: $t, hit: 'src/app.py', miss: 'see src/app.py now'})",
        params={"t": tag},
    )
    rows = store.execute(
        "MATCH (n:DialectProbe {dialect_tag: $t}) RETURN n.hit =~ $rx AS hit, n.miss =~ $rx AS miss",
        params={"t": tag, "rx": r"^src/[a-z]+\.py$"},
    )
    assert rows[0] == {"hit": True, "miss": False}


@pytest.mark.parametrize(
    "name",
    ["src/menhir/foo.py", "see foo.py now", "Node.js", "docs/plans", "CI/CD", "first line\nsrc/menhir/foo", "Charles"],
)
def test_ineligible_path_regex_agrees_with_python_on_both_engines(store: Any, tag: str, name: str) -> None:
    import re

    from menhir.infrastructure.correlation_queries import CorrelationRepository

    pattern = CorrelationRepository._INELIGIBLE_PATH_REGEX
    store.execute("CREATE (:DialectProbe {dialect_tag: $t, name: $name})", params={"t": tag, "name": name})
    rows = store.execute(
        "MATCH (n:DialectProbe {dialect_tag: $t}) RETURN n.name =~ $rx AS hit",
        params={"t": tag, "rx": pattern},
    )
    assert rows[0]["hit"] is bool(re.compile(pattern).fullmatch(name))


def test_labels_create_a_node_with_every_label(store: Any, tag: str) -> None:
    d = dialect_for(store)
    labels, params = d.labels("probe_labels", ["DialectProbe", "DialectExtra"])
    store.execute(
        f"CREATE (n{labels}) SET n.dialect_tag = $t", params={"t": tag, **params},
    )
    rows = store.execute(
        "MATCH (n:DialectExtra {dialect_tag: $t}) RETURN labels(n) AS labels", params={"t": tag}
    )
    assert len(rows) == 1
    assert sorted(rows[0]["labels"]) == ["DialectExtra", "DialectProbe"]


def test_tostringornull_stringifies_and_nulls(store: Any, tag: str) -> None:
    store.execute(
        "CREATE (:DialectProbe {dialect_tag: $t, s: 'x', i: 7})",
        params={"t": tag},
    )
    rows = store.execute(
        "MATCH (n:DialectProbe {dialect_tag: $t}) RETURN "
        "toStringOrNull(n.s) AS s, toStringOrNull(n.i) AS i, "
        "toStringOrNull(n.missing) AS missing",
        params={"t": tag},
    )
    assert rows[0] == {"s": "x", "i": "7", "missing": None}


def test_remove_keys_removes_only_the_named_properties(store: Any, tag: str) -> None:
    d = dialect_for(store)
    store.execute(
        "CREATE (:DialectProbe {dialect_tag: $t, a: 1, b: 2, c: 3})",
        params={"t": tag},
    )
    store.execute(
        f"MATCH (n:DialectProbe {{dialect_tag: $t}}) {d.remove_keys('n', ['a', 'b'])}",
        params={"t": tag},
    )
    store.execute(
        f"MATCH (n:DialectProbe {{dialect_tag: $t}}) {d.remove_keys('n', ['ghost'])}",
        params={"t": tag},
    )
    rows = store.execute(
        "MATCH (n:DialectProbe {dialect_tag: $t}) RETURN n.c AS c, n.a AS a", params={"t": tag}
    )
    assert rows[0] == {"c": 3, "a": None}


def test_keep_only_keys_keeps_named_and_prefixed_properties(store: Any, tag: str) -> None:
    d = dialect_for(store)
    store.execute(
        "CREATE (:DialectProbe:DialectKeep {dialect_tag: $t, a: 1, b: 2, c: 3, tmp_x: 4})",
        params={"t": tag},
    )
    store.execute(
        f"MATCH (n:DialectProbe {{dialect_tag: $t}}) "
        # Neo4j keeps every `tmp_` key; FalkorDB keeps the listed ones, so list every one present.
        f"{d.keep_only_keys('n', ['a', 'dialect_tag', 'ghost'], prefix='tmp_', prefixed=['tmp_x'])}",
        params={"t": tag},
    )
    rows = store.execute(
        "MATCH (n:DialectProbe {dialect_tag: $t}) RETURN labels(n) AS labels, keys(n) AS keys",
        params={"t": tag},
    )
    assert len(rows) == 1
    assert sorted(rows[0]["keys"]) == ["a", "dialect_tag", "tmp_x"]
    assert sorted(rows[0]["labels"]) == ["DialectKeep", "DialectProbe"]
