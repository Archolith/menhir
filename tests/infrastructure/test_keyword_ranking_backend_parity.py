"""Keyword search returns the SAME ordered results on Neo4j and FalkorDB.

Each test seeds both databases at once, runs Graphiti's keyword search
primitives through each backend's ``driver.search_ops``, and compares the
ordered results.  The database only narrows candidates with a substring filter;
Menhir ranks them in Python following Neo4j's Lucene BM25 formula with counts
over the whole database, so the engine-independent order must agree.
"""

from __future__ import annotations

import asyncio
import unicodedata
import uuid as uuidlib
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from graphiti_core.search import search_utils
from graphiti_core.search.search_filters import (
    ComparisonOperator,
    DateFilter,
    SearchFilters,
)

from menhir.domain import keyword_ranking
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.search_step_records import (
    SearchStepRecord,
    search_step_sink,
    set_search_step_sink,
)

pytestmark = [pytest.mark.online]

_CREATED_AT = "2025-03-01T12:00:00+00:00"
_BMP_BATCH = 4096
_NODE_FULLTEXT_INDEX = (
    "CREATE FULLTEXT INDEX node_name_and_summary IF NOT EXISTS "
    "FOR (n:Entity) ON EACH [n.name, n.summary, n.group_id]"
)

_SearchSpec = tuple[str, str, SearchFilters | None, list[str] | None, int]


@pytest.fixture
def stores(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[tuple[Any, Any]]:
    """The live Neo4j test repository and one embedded FalkorDBLite repository."""
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    neo4j_repo = request.getfixturevalue("test_neo4j_repo")
    falkor_repo = FalkorLiteRepository(tmp_path / "keyword-ranking.rdb")
    try:
        yield neo4j_repo, falkor_repo
    finally:
        falkor_repo.close()


@pytest.fixture
def ns(stores: tuple[Any, Any]) -> Iterator[str]:
    """One unique namespace per test; everything created with it is deleted on both."""
    value = f"parity-{uuidlib.uuid4()}"
    yield value
    for store in stores:
        store.execute(
            "MATCH (n) WHERE n.test_tag = $ns OR n.namespace = $ns OR n.group_id = $ns "
            "DETACH DELETE n",
            params={"ns": value},
        )


def _is_neo4j(store: Any) -> bool:
    from menhir.infrastructure.neo4j import Neo4jRepository

    return isinstance(store, Neo4jRepository)


def _entity(
    store: Any,
    *,
    uuid: str,
    name: str,
    summary: Any,
    group_id: str,
    tag: str,
    extra_label: str | None = None,
    created_at: str = _CREATED_AT,
) -> None:
    labels = "Entity" if extra_label is None else f"Entity:{extra_label}"
    store.execute(
        f"CREATE (n:{labels} {{uuid: $uuid, name: $name, summary: $summary, "
        "group_id: $group_id, namespace: $group_id, created_at: $created_at, "
        "test_tag: $tag})",
        params={
            "uuid": uuid,
            "name": name,
            "summary": summary,
            "group_id": group_id,
            "created_at": created_at,
            "tag": tag,
        },
    )


def _fact(
    store: Any,
    *,
    uuid: str,
    name: str,
    fact: Any,
    source_uuid: str,
    target_uuid: str,
    group_id: str,
    tag: str,
    created_at: str = _CREATED_AT,
) -> None:
    store.execute(
        "MATCH (a:Entity {uuid: $source_uuid}), (b:Entity {uuid: $target_uuid}) "
        "CREATE (a)-[:RELATES_TO {uuid: $uuid, name: $name, fact: $fact, "
        "group_id: $group_id, created_at: $created_at, valid_at: $created_at, "
        "episodes: [], test_tag: $tag}]->(b)",
        params={
            "uuid": uuid,
            "name": name,
            "fact": fact,
            "source_uuid": source_uuid,
            "target_uuid": target_uuid,
            "group_id": group_id,
            "created_at": created_at,
            "tag": tag,
        },
    )


def _episode(
    store: Any,
    *,
    uuid: str,
    name: str,
    content: str,
    source_description: str,
    group_id: str,
    tag: str,
    created_at: str = _CREATED_AT,
) -> None:
    store.execute(
        "CREATE (e:Episodic {uuid: $uuid, name: $name, content: $content, "
        "source_description: $source_description, source: 'text', "
        "group_id: $group_id, namespace: $group_id, created_at: $created_at, "
        "valid_at: $created_at, entity_edges: [], test_tag: $tag})",
        params={
            "uuid": uuid,
            "name": name,
            "content": content,
            "source_description": source_description,
            "group_id": group_id,
            "created_at": created_at,
            "tag": tag,
        },
    )


def _community(
    store: Any,
    *,
    uuid: str,
    name: str,
    summary: str,
    group_id: str,
    tag: str,
    created_at: str = _CREATED_AT,
) -> None:
    store.execute(
        "CREATE (c:Community {uuid: $uuid, name: $name, summary: $summary, "
        "group_id: $group_id, namespace: $group_id, created_at: $created_at, "
        "test_tag: $tag})",
        params={
            "uuid": uuid,
            "name": name,
            "summary": summary,
            "group_id": group_id,
            "created_at": created_at,
            "tag": tag,
        },
    )


def _native_instants(store: Any, tag: str) -> None:
    """Store dates as native datetimes on Neo4j; FalkorDB keeps the ISO strings."""
    if not _is_neo4j(store):
        return
    for label in ("Entity", "Episodic", "Community"):
        store.execute(
            f"MATCH (n:{label}) WHERE n.test_tag = $tag "
            "SET n.created_at = datetime(n.created_at)",
            params={"tag": tag},
        )
    store.execute(
        "MATCH (e:Episodic) WHERE e.test_tag = $tag "
        "SET e.valid_at = datetime(e.valid_at)",
        params={"tag": tag},
    )
    store.execute(
        "MATCH ()-[e:RELATES_TO]->() WHERE e.test_tag = $tag "
        "SET e.created_at = datetime(e.created_at), e.valid_at = datetime(e.valid_at)",
        params={"tag": tag},
    )


def _spec(
    lane: str,
    query: str,
    *,
    search_filter: SearchFilters | None = None,
    group_ids: list[str] | None = None,
    limit: int = 50,
) -> _SearchSpec:
    return (lane, query, search_filter, group_ids, limit)


async def _items(driver: Any, spec: _SearchSpec) -> list[Any]:
    lane, query, search_filter, group_ids, limit = spec
    filters = SearchFilters() if search_filter is None else search_filter
    if lane == "node":
        return await search_utils.node_fulltext_search(driver, query, filters, group_ids, limit)
    if lane == "edge":
        return await search_utils.edge_fulltext_search(driver, query, filters, group_ids, limit)
    if lane == "episode":
        return await search_utils.episode_fulltext_search(driver, query, group_ids, limit)
    if lane == "community":
        return await search_utils.community_fulltext_search(driver, query, group_ids, limit)
    raise ValueError(f"unknown keyword lane: {lane!r}")


async def _run_specs(
    drivers: tuple[Any, Any], specs: Sequence[_SearchSpec]
) -> list[tuple[list[Any], list[Any]]]:
    neo4j_driver, falkor_driver = drivers
    try:
        pairs: list[tuple[list[Any], list[Any]]] = []
        for spec in specs:
            neo4j_items = await _items(neo4j_driver, spec)
            falkor_items = await _items(falkor_driver, spec)
            pairs.append((neo4j_items, falkor_items))
        return pairs
    finally:
        await neo4j_driver.close()


def _run(
    stores: tuple[Any, Any], *specs: _SearchSpec
) -> list[tuple[list[Any], list[Any]]]:
    neo4j_repo, falkor_repo = stores
    drivers = (
        build_graph_backend(neo4j_repo).build_graphiti_driver(),
        build_graph_backend(falkor_repo).build_graphiti_driver(),
    )
    return asyncio.run(_run_specs(drivers, specs))


def _assert_same_uuids(
    pairs: Sequence[tuple[list[Any], list[Any]]],
) -> list[list[str]]:
    results: list[list[str]] = []
    for neo4j_items, falkor_items in pairs:
        neo4j_uuids = [item.uuid for item in neo4j_items]
        assert neo4j_uuids == [item.uuid for item in falkor_items]
        assert neo4j_uuids
        results.append(neo4j_uuids)
    return results


def _ranked_text(lane: str, item: Any) -> tuple[str, ...]:
    if lane == "node":
        return (item.name, item.summary)
    if lane == "edge":
        return (item.name, item.fact)
    if lane == "episode":
        return (item.source_description, item.content)
    return (item.name,)


def _text_exactly_512_bytes(prefix: str) -> str:
    remaining = 512 - len(prefix.encode("utf-8"))
    assert remaining >= 0 and remaining % 2 == 0
    value = prefix + "\u00e9" * (remaining // 2)
    assert len(value.encode("utf-8")) == 512
    return value


def test_same_texts_with_different_uuids_and_reversed_insertion_order(
    stores: tuple[Any, Any], ns: str
) -> None:
    neo4j, falkor = stores
    entity_texts = [
        ("alpha", "alpha alpha alpha"),
        ("alpha beta", "alpha beta"),
        ("alpha gamma", "alpha gamma gamma gamma"),
        ("alpha delta epsilon", "alpha"),
    ]
    fact_texts = [
        ("alpha", "alpha one"),
        ("alpha beta", "alpha beta two"),
        ("alpha gamma", "alpha gamma gamma"),
        ("alpha delta", "alpha delta delta delta"),
    ]
    for store, prefix, reverse in ((neo4j, "neo4j", False), (falkor, "falkor", True)):
        source = f"{prefix}-source-{ns}"
        target = f"{prefix}-target-{ns}"
        _entity(store, uuid=source, name="source anchor", summary="", group_id=ns, tag=ns)
        _entity(store, uuid=target, name="target anchor", summary="", group_id=ns, tag=ns)
        order = list(range(len(entity_texts)))
        if reverse:
            order.reverse()
        for index in order:
            name, summary = entity_texts[index]
            _entity(
                store,
                uuid=f"{prefix}-entity-{index}-{ns}",
                name=name,
                summary=summary,
                group_id=ns,
                tag=ns,
            )
        for index in order:
            name, fact = fact_texts[index]
            _fact(
                store,
                uuid=f"{prefix}-fact-{index}-{ns}",
                name=name,
                fact=fact,
                source_uuid=source,
                target_uuid=target,
                group_id=ns,
                tag=ns,
            )
    _native_instants(neo4j, ns)
    query = "alpha beta gamma delta epsilon"
    pairs = _run(
        stores,
        _spec("node", query, group_ids=[ns]),
        _spec("edge", query, group_ids=[ns]),
    )
    for (neo4j_items, falkor_items), lane in zip(pairs, ("node", "edge")):
        neo4j_texts = [_ranked_text(lane, item) for item in neo4j_items]
        falkor_texts = [_ranked_text(lane, item) for item in falkor_items]
        assert neo4j_texts == falkor_texts
        assert neo4j_texts


def test_code_index_rows_take_no_places_from_memories(
    stores: tuple[Any, Any], ns: str
) -> None:
    """Better-matching file, symbol and legacy project-scan rows never fill a small limit."""
    marks = {
        "file": "n.structure_role = 'file'",
        "symbol": "n.structure_role = 'symbol'",
        "legacy": "n.source = 'project-scan', n.content = 'File: src/ledger.py'",
        "merged": "n.source = 'claude-code', n.sources = ['claude-code', 'project-scan'], "
        "n.content = 'File: src/ledger.py'",
        "evidence": "n.is_evidence_projection = true",
    }
    word = f"ledger{uuidlib.uuid4().hex}"
    for store in stores:
        _entity(
            store,
            uuid=f"memory-{ns}",
            name=f"{word} export",
            summary=f"the quarterly export of the {word} was moved to Friday evenings",
            group_id=ns,
            tag=ns,
        )
        for role, mark in marks.items():
            for index in range(4):
                _entity(
                    store,
                    uuid=f"{role}-{index}-{ns}",
                    name=word,
                    summary=word,
                    group_id=ns,
                    tag=ns,
                )
            store.execute(
                "MATCH (n:Entity) WHERE n.test_tag = $tag AND n.uuid STARTS WITH $prefix "
                f"SET {mark}",
                params={"tag": ns, "prefix": f"{role}-"},
            )
    _native_instants(stores[0], ns)
    results = _assert_same_uuids(
        _run(
            stores,
            _spec("node", word, group_ids=[ns], limit=3),
            _spec("node", word, group_ids=[ns]),
            _spec("node", word, group_ids=None, limit=3),
        )
    )
    assert results == [[f"memory-{ns}"]] * 3


def test_unrelated_namespace_records_added_to_one_database_only(
    stores: tuple[Any, Any], ns: str
) -> None:
    neo4j, _falkor = stores
    other = f"{ns}-other"
    for store in stores:
        _entity(
            store, uuid=f"source-{ns}", name="source anchor", summary="", group_id=ns, tag=ns
        )
        _entity(
            store, uuid=f"target-{ns}", name="target anchor", summary="", group_id=ns, tag=ns
        )
        _entity(
            store,
            uuid=f"entity-{ns}",
            name="alpha entity",
            summary="alpha summary",
            group_id=ns,
            tag=ns,
        )
        _fact(
            store,
            uuid=f"fact-{ns}",
            name="alpha fact",
            fact="alpha alpha fact",
            source_uuid=f"source-{ns}",
            target_uuid=f"target-{ns}",
            group_id=ns,
            tag=ns,
        )
    _entity(
        neo4j,
        uuid=f"other-source-{ns}",
        name="other source anchor",
        summary="",
        group_id=other,
        tag=ns,
    )
    _entity(
        neo4j,
        uuid=f"other-target-{ns}",
        name="other target anchor",
        summary="",
        group_id=other,
        tag=ns,
    )
    _entity(
        neo4j,
        uuid=f"other-entity-{ns}",
        name="alpha unrelated",
        summary="alpha unrelated",
        group_id=other,
        tag=ns,
    )
    _fact(
        neo4j,
        uuid=f"other-fact-{ns}",
        name="alpha unrelated fact",
        fact="alpha alpha unrelated",
        source_uuid=f"other-source-{ns}",
        target_uuid=f"other-target-{ns}",
        group_id=other,
        tag=ns,
    )
    _native_instants(neo4j, ns)
    pairs = _run(
        stores,
        _spec("node", "alpha", group_ids=[ns]),
        _spec("edge", "alpha", group_ids=[ns]),
    )
    results = _assert_same_uuids(pairs)
    assert f"other-entity-{ns}" not in results[0]
    assert f"other-fact-{ns}" not in results[1]


def test_every_record_rewritten_with_one_text_on_one_database_only(
    stores: tuple[Any, Any], ns: str
) -> None:
    neo4j, falkor = stores
    texts = [
        "alpha",
        "alpha alpha",
        "alpha alpha alpha",
        "alpha alpha alpha alpha",
    ]
    entity_uuids = [f"rewrite-entity-{index}-{ns}" for index in range(len(texts))]
    fact_uuids = [f"rewrite-fact-{index}-{ns}" for index in range(len(texts))]
    for store, reverse in ((neo4j, False), (falkor, True)):
        order = list(range(len(texts)))
        if reverse:
            order.reverse()
        for index in order:
            _entity(
                store,
                uuid=entity_uuids[index],
                name=texts[index],
                summary=texts[index],
                group_id=ns,
                tag=ns,
            )
        for index in order:
            _fact(
                store,
                uuid=fact_uuids[index],
                name=texts[index],
                fact=texts[index],
                source_uuid=entity_uuids[0],
                target_uuid=entity_uuids[1],
                group_id=ns,
                tag=ns,
            )
    neo4j.execute(
        "MATCH (n:Entity) WHERE n.test_tag = $tag SET n.name = n.name, n.summary = n.summary",
        params={"tag": ns},
    )
    neo4j.execute(
        "MATCH ()-[e:RELATES_TO]->() WHERE e.test_tag = $tag "
        "SET e.name = e.name, e.fact = e.fact",
        params={"tag": ns},
    )
    _native_instants(neo4j, ns)
    pairs = _run(
        stores,
        _spec("node", "alpha", group_ids=[ns]),
        _spec("edge", "alpha", group_ids=[ns]),
    )
    results = _assert_same_uuids(pairs)
    assert results[0] == list(reversed(entity_uuids))
    assert results[1] == list(reversed(fact_uuids))


def test_facts_of_the_first_entity_are_found_after_a_falkor_restart(tmp_path: Path) -> None:
    """After a restart, the facts of the first entity are still found by an indexed lookup that also matches the ends."""
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    path = tmp_path / "first-entity.rdb"
    group = "first-entity"
    repo = FalkorLiteRepository(path)
    try:
        driver: Any = build_graph_backend(repo).build_graphiti_driver()
        asyncio.run(driver.build_indices_and_constraints())
        for index in range(3):
            _entity(
                repo,
                uuid=f"entity-{index}",
                name="alpha",
                summary="",
                group_id=group,
                tag=group,
            )
        assert repo.execute("MATCH (n:Entity {uuid: 'entity-0'}) RETURN id(n) AS id") == [
            {"id": 0}
        ]
        for source, target in ((0, 1), (1, 2), (2, 0)):
            _fact(
                repo,
                uuid=f"fact-{source}",
                name="alpha",
                fact="alpha",
                source_uuid=f"entity-{source}",
                target_uuid=f"entity-{target}",
                group_id=group,
                tag=group,
            )
    finally:
        repo.close()

    repo = FalkorLiteRepository(path)
    try:
        driver = build_graph_backend(repo).build_graphiti_driver()
        found = asyncio.run(_items(driver, _spec("edge", "alpha", group_ids=[group])))
        assert sorted(fact.uuid for fact in found) == ["fact-0", "fact-1", "fact-2"]
    finally:
        repo.close()


def test_summary_and_fact_of_exactly_512_bytes(
    stores: tuple[Any, Any], ns: str
) -> None:
    neo4j, _falkor = stores
    long_text = _text_exactly_512_bytes("alpha ")
    for store in stores:
        _entity(
            store,
            uuid=f"long-entity-{ns}",
            name="alpha entity",
            summary=long_text,
            group_id=ns,
            tag=ns,
        )
        _entity(
            store,
            uuid=f"short-entity-{ns}",
            name="alpha short",
            summary="alpha short summary",
            group_id=ns,
            tag=ns,
        )
        _fact(
            store,
            uuid=f"long-fact-{ns}",
            name="alpha fact",
            fact=long_text,
            source_uuid=f"short-entity-{ns}",
            target_uuid=f"long-entity-{ns}",
            group_id=ns,
            tag=ns,
        )
        _fact(
            store,
            uuid=f"short-fact-{ns}",
            name="alpha short fact",
            fact="alpha short fact text",
            source_uuid=f"long-entity-{ns}",
            target_uuid=f"short-entity-{ns}",
            group_id=ns,
            tag=ns,
        )
    _native_instants(neo4j, ns)
    pairs = _run(
        stores,
        _spec("node", "alpha", group_ids=[ns]),
        _spec("edge", "alpha", group_ids=[ns]),
    )
    results = _assert_same_uuids(pairs)
    assert f"long-entity-{ns}" in results[0]
    assert f"long-fact-{ns}" in results[1]


def test_sigma_dotted_i_chinese_and_decomposed_accents(
    stores: tuple[Any, Any], ns: str
) -> None:
    neo4j, _falkor = stores
    sigma_words = (
        "\u03bb\u03bf\u03c6\u03bf\u03c2 \u03c3\u03bf\u03c6\u03af\u03b1 "
        "\u0391\u039b\u03a6\u0391\u03a3"
    )
    dotted_i = "\u0130stanbul"
    chinese = "\u6f22\u5b57\u691c\u7d22"
    decomposed = "cafe\u0301"
    texts = [sigma_words, dotted_i, chinese, decomposed]
    query = " ".join(texts)
    for store in stores:
        for index, text in enumerate(texts):
            _entity(
                store,
                uuid=f"word-entity-{index}-{ns}",
                name=text,
                summary="alpha words",
                group_id=ns,
                tag=ns,
            )
        for index, text in enumerate(texts):
            _fact(
                store,
                uuid=f"word-fact-{index}-{ns}",
                name="relation",
                fact=text,
                source_uuid=f"word-entity-0-{ns}",
                target_uuid=f"word-entity-1-{ns}",
                group_id=ns,
                tag=ns,
            )
    _native_instants(neo4j, ns)
    pairs = _run(
        stores,
        _spec("node", query, group_ids=[ns]),
        _spec("edge", query, group_ids=[ns]),
    )
    _assert_same_uuids(pairs)


def test_group_ids_label_and_fact_filters(
    stores: tuple[Any, Any], ns: str
) -> None:
    neo4j, _falkor = stores
    second = f"{ns}-second"
    early = "2025-01-15T00:00:00+00:00"
    middle = "2025-04-15T00:00:00+00:00"
    late = "2025-08-15T00:00:00+00:00"
    for store in stores:
        _entity(
            store,
            uuid=f"entity-a-{ns}",
            name="alpha pinned",
            summary="alpha summary",
            group_id=ns,
            tag=ns,
            extra_label="Pinned",
        )
        _entity(
            store,
            uuid=f"entity-c-{ns}",
            name="alpha plain",
            summary="alpha plain",
            group_id=ns,
            tag=ns,
        )
        _entity(
            store,
            uuid=f"entity-b-{ns}",
            name="alpha other",
            summary="alpha other",
            group_id=second,
            tag=ns,
        )
        _entity(
            store,
            uuid=f"anchor-source-a-{ns}",
            name="source anchor",
            summary="",
            group_id=ns,
            tag=ns,
        )
        _entity(
            store,
            uuid=f"anchor-target-a-{ns}",
            name="target anchor",
            summary="",
            group_id=ns,
            tag=ns,
        )
        _entity(
            store,
            uuid=f"anchor-source-b-{ns}",
            name="source anchor",
            summary="",
            group_id=second,
            tag=ns,
        )
        _entity(
            store,
            uuid=f"anchor-target-b-{ns}",
            name="target anchor",
            summary="",
            group_id=second,
            tag=ns,
        )
        for name, created_at in (
            ("fact-a-early", early),
            ("fact-a-middle", middle),
            ("fact-a-late", late),
        ):
            _fact(
                store,
                uuid=f"{name}-{ns}",
                name="alpha fact",
                fact=f"alpha {name}",
                source_uuid=f"anchor-source-a-{ns}",
                target_uuid=f"anchor-target-a-{ns}",
                group_id=ns,
                tag=ns,
                created_at=created_at,
            )
        _fact(
            store,
            uuid=f"fact-b-{ns}",
            name="alpha fact",
            fact="alpha fact second",
            source_uuid=f"anchor-source-b-{ns}",
            target_uuid=f"anchor-target-b-{ns}",
            group_id=second,
            tag=ns,
            created_at=middle,
        )
    _native_instants(neo4j, ns)
    date_filter = SearchFilters(
        created_at=[
            [
                DateFilter(
                    date=datetime(2025, 2, 1, tzinfo=UTC),
                    comparison_operator=ComparisonOperator.greater_than,
                ),
                DateFilter(
                    date=datetime(2025, 6, 1, tzinfo=UTC),
                    comparison_operator=ComparisonOperator.less_than,
                ),
            ]
        ]
    )
    pairs = _run(
        stores,
        _spec("node", "alpha"),
        _spec("edge", "alpha"),
        _spec("node", "alpha", group_ids=[ns]),
        _spec("edge", "alpha", group_ids=[ns]),
        _spec("node", "alpha", group_ids=[ns, second]),
        _spec("edge", "alpha", group_ids=[ns, second]),
        _spec(
            "node",
            "alpha",
            group_ids=[ns],
            search_filter=SearchFilters(node_labels=["Pinned"]),
        ),
        _spec(
            "edge",
            "alpha",
            group_ids=[ns],
            search_filter=SearchFilters(edge_uuids=[f"fact-a-middle-{ns}"]),
        ),
        _spec("edge", "alpha", group_ids=[ns], search_filter=date_filter),
    )
    results = _assert_same_uuids(pairs)
    assert f"entity-a-{ns}" in results[0]
    assert f"entity-b-{ns}" in results[0]
    assert f"entity-b-{ns}" not in results[2]
    assert f"fact-b-{ns}" not in results[3]
    assert f"entity-b-{ns}" in results[4]
    assert f"fact-b-{ns}" in results[5]
    assert results[6] == [f"entity-a-{ns}"]
    assert results[7] == [f"fact-a-middle-{ns}"]
    assert results[8] == [f"fact-a-middle-{ns}"]


def test_episodes_and_communities(stores: tuple[Any, Any], ns: str) -> None:
    neo4j, _falkor = stores
    for store in stores:
        _episode(
            store,
            uuid=f"episode-a-{ns}",
            name="episode one",
            content="alpha episode alpha",
            source_description="alpha source",
            group_id=ns,
            tag=ns,
        )
        _episode(
            store,
            uuid=f"episode-b-{ns}",
            name="episode two",
            content="beta episode alpha",
            source_description="beta source",
            group_id=ns,
            tag=ns,
        )
        _community(
            store,
            uuid=f"community-a-{ns}",
            name="alpha community",
            summary="alpha summary",
            group_id=ns,
            tag=ns,
        )
        _community(
            store,
            uuid=f"community-b-{ns}",
            name="beta community",
            summary="beta summary",
            group_id=ns,
            tag=ns,
        )
    _native_instants(neo4j, ns)
    pairs = _run(
        stores,
        _spec("episode", "alpha", group_ids=[ns]),
        _spec("community", "alpha", group_ids=[ns]),
    )
    _assert_same_uuids(pairs)


def test_non_string_summary_and_fact_do_not_fail_the_search(
    stores: tuple[Any, Any], ns: str
) -> None:
    neo4j, _falkor = stores
    for store in stores:
        _entity(
            store,
            uuid=f"entity-normal-{ns}",
            name="alpha normal",
            summary="alpha normal summary",
            group_id=ns,
            tag=ns,
        )
        _entity(
            store,
            uuid=f"entity-number-{ns}",
            name="numeric carrier",
            summary=7,
            group_id=ns,
            tag=ns,
        )
        _entity(
            store,
            uuid=f"entity-list-{ns}",
            name="list carrier",
            summary=["alpha", "beta"],
            group_id=ns,
            tag=ns,
        )
        _entity(
            store,
            uuid=f"anchor-source-{ns}",
            name="source anchor",
            summary="",
            group_id=ns,
            tag=ns,
        )
        _entity(
            store,
            uuid=f"anchor-target-{ns}",
            name="target anchor",
            summary="",
            group_id=ns,
            tag=ns,
        )
        _fact(
            store,
            uuid=f"fact-normal-{ns}",
            name="alpha fact",
            fact="alpha normal fact",
            source_uuid=f"anchor-source-{ns}",
            target_uuid=f"anchor-target-{ns}",
            group_id=ns,
            tag=ns,
        )
        _fact(
            store,
            uuid=f"fact-number-{ns}",
            name="numeric edge",
            fact=11,
            source_uuid=f"anchor-source-{ns}",
            target_uuid=f"anchor-target-{ns}",
            group_id=ns,
            tag=ns,
        )
        _fact(
            store,
            uuid=f"fact-list-{ns}",
            name="list edge",
            fact=["alpha", "beta"],
            source_uuid=f"anchor-source-{ns}",
            target_uuid=f"anchor-target-{ns}",
            group_id=ns,
            tag=ns,
        )
    _native_instants(neo4j, ns)
    pairs = _run(
        stores,
        _spec("node", "alpha", group_ids=[ns]),
        _spec("edge", "alpha", group_ids=[ns]),
    )
    results = _assert_same_uuids(pairs)
    assert results == [
        [f"entity-normal-{ns}"],
        [f"fact-normal-{ns}"],
    ]


def _bmp_characters() -> list[str]:
    return [
        chr(codepoint)
        for codepoint in range(0x10000)
        if codepoint != 0 and not 0xD800 <= codepoint <= 0xDFFF
    ]


def _database_lower(store: Any, characters: Sequence[str]) -> dict[str, str]:
    lowered: dict[str, str] = {}
    for start in range(0, len(characters), _BMP_BATCH):
        batch = list(characters[start : start + _BMP_BATCH])
        rows = store.execute(
            "UNWIND $chars AS c RETURN c AS c, toLower(c) AS lowered",
            params={"chars": batch},
        )
        for row in rows:
            lowered[row["c"]] = row["lowered"]
    return lowered


def _all_characters_removed_by_unsafe_rule(lowered: str) -> bool:
    """True when database_needles removes every character of ``lowered``."""
    for index, char in enumerate(lowered):
        if char in keyword_ranking.UNSAFE_CHARS:
            continue
        if char == "i" and index + 1 < len(lowered) and lowered[index + 1] == "\u0307":
            continue
        return False
    return True


def _never_in_a_term(lowered: str) -> bool:
    """True when the tokenizer splits on ``lowered``, so no needle can hold it.

    Holds for letters newer than Python's Unicode data, which a database may already lower.
    """
    return keyword_ranking.tokenize(f"ab{lowered}cd") == ["ab", "cd"]


def _describe_mismatch(
    engine: str, char: str, python_lower: str, database_lower: str
) -> str:
    py_codes = " ".join(f"U+{ord(ch):04X}" for ch in python_lower)
    db_codes = " ".join(f"U+{ord(ch):04X}" for ch in database_lower)
    return (
        f"{engine} U+{ord(char):04X} {unicodedata.name(char, 'unnamed')}: "
        f"Python lower {python_lower!r} [{py_codes}] "
        f"vs toLower {database_lower!r} [{db_codes}]"
    )


def test_bmp_to_lower_differences_stay_within_unsafe_characters(
    stores: tuple[Any, Any],
) -> None:
    neo4j, falkor = stores
    characters = _bmp_characters()
    lowered = {
        "neo4j": _database_lower(neo4j, characters),
        "falkordb": _database_lower(falkor, characters),
    }
    for engine, mapping in lowered.items():
        assert set(mapping) == set(characters), f"{engine} did not lower every BMP character"
    mismatches: list[tuple[str, str, str, str]] = []
    for char in characters:
        python_lower = char.lower()
        for engine, mapping in lowered.items():
            database_lower = mapping[char]
            if database_lower != python_lower and not _never_in_a_term(python_lower):
                mismatches.append((engine, char, python_lower, database_lower))
    offenders = [
        mismatch
        for mismatch in mismatches
        if not _all_characters_removed_by_unsafe_rule(mismatch[2])
    ]
    assert not offenders, (
        "toLower differs from Python lower outside UNSAFE_CHARS:\n"
        + "\n".join(_describe_mismatch(*mismatch) for mismatch in offenders)
    )
    for mismatch in mismatches:
        engine, char, python_lower, database_lower = mismatch
        for needle in keyword_ranking.database_needles([python_lower]):
            contained = sorted(set(needle) & set(python_lower))
            assert not contained, (
                f"{_describe_mismatch(engine, char, python_lower, database_lower)}: "
                f"needle {needle!r} contains {contained!r}"
            )


def test_search_scored_default_and_empty_groups_returns_same_order(
    stores: tuple[Any, Any], ns: str
) -> None:
    """Both drivers run one search over ['default', ''] and order the rows identically."""
    from graphiti_core.graphiti_types import GraphitiClients

    from menhir.infrastructure.graphiti_client import GraphitiClient

    class _Embedder:
        async def create(self, input_data: list[str]) -> list[float]:
            return [0.1, 0.2]

    class _Client:
        def __init__(self, driver: Any) -> None:
            self.driver = driver
            self.embedder = _Embedder()
            self.clients = GraphitiClients.model_construct(
                driver=driver,
                embedder=self.embedder,
                cross_encoder=object(),
                llm_client=object(),
                tracer=None,
            )

    neo4j, falkor = stores
    for store in stores:
        _entity(
            store,
            uuid=f"weak-{ns}",
            name="alpha weak",
            summary="alpha",
            group_id="default",
            tag=ns,
        )
        for index in range(6):
            _entity(
                store,
                uuid=f"strong-{index}-{ns}",
                name=f"alpha strong {index} " + "alpha " * (index + 1),
                summary="alpha " * (index + 2),
                group_id="",
                tag=ns,
            )
    drivers = [
        build_graph_backend(store).build_graphiti_driver() for store in (neo4j, falkor)
    ]
    ordered: list[list[str]] = []
    for driver in drivers:
        results = asyncio.run(
            GraphitiClient(client=_Client(driver)).search_scored(
                "alpha", num_results=5, group_ids=["default", ""]
            )
        )
        ordered.append([uuid for uuid, _name, _score in results])
    assert ordered[0] == ordered[1]
    assert ordered[0][0] != f"weak-{ns}"


def test_stop_words_and_a_repeated_word_give_the_same_order_on_both_databases(
    stores: tuple[Any, Any], ns: str
) -> None:
    neo4j, _falkor = stores
    texts = [
        ("the zebra herd", "the zebra of the herd"),
        ("zebra of the herd", "zebra herd of zebra"),
        ("zebra zebra", "the herd of the zebra"),
        ("the quiet herd", "of the zebra"),
        ("zebra of the herd", "the zebra"),
        ("the zebra zebra herd herd", "the of the zebra"),
    ]
    uuids = [f"zebra-entity-{index}-{ns}" for index in range(len(texts))]
    for store in stores:
        for uuid, (name, summary) in zip(uuids, texts):
            _entity(
                store,
                uuid=uuid,
                name=name,
                summary=summary,
                group_id=ns,
                tag=ns,
            )
    _native_instants(neo4j, ns)
    pairs = _run(stores, _spec("node", "the zebra of the zebra herd", group_ids=[ns]))
    results = _assert_same_uuids(pairs)
    assert sorted(results[0]) == sorted(uuids)


def test_entity_scores_equal_neo4j_fulltext_scores_on_clean_data(
    stores: tuple[Any, Any], ns: str
) -> None:
    """Menhir's entity scores match Neo4j's Lucene BM25 scores.

    Needs clean data: no other row may hold the query words, because Neo4j scores with counts
    over the whole database, and Menhir matches those counts only then.
    """
    neo4j, _falkor = stores
    group = uuidlib.uuid4().hex
    query = "quartz lantern meadow"
    texts = [
        ("quartz lantern", "meadow quartz quartz lantern"),
        ("quartz quartz quartz", "meadow"),
        ("lantern meadow", "quartz lantern meadow meadow"),
        ("meadow lantern quartz", "quartz"),
        ("quartz", "lantern meadow lantern meadow lantern"),
        ("lantern", "meadow quartz meadow"),
    ]
    for index, (name, summary) in enumerate(texts):
        _entity(
            neo4j,
            uuid=f"score-entity-{index}-{ns}",
            name=name,
            summary=summary,
            group_id=group,
            tag=ns,
        )
    _native_instants(neo4j, ns)
    # Neo4j's index counts rows that were deleted or updated until it merges them away, which
    # shifts its scores. An index built after the writes holds the live rows only.
    neo4j.execute("DROP INDEX node_name_and_summary IF EXISTS")
    neo4j.execute(_NODE_FULLTEXT_INDEX)
    neo4j.execute("CALL db.awaitIndexes(300)")
    rows = neo4j.execute(
        "CALL db.index.fulltext.queryNodes('node_name_and_summary', $q) YIELD node, score "
        "WHERE node.group_id = $group RETURN node.uuid AS uuid, score",
        params={"q": query, "group": group},
    )
    neo4j_scores = {str(row["uuid"]): float(row["score"]) for row in rows}
    assert len(neo4j_scores) == len(texts)
    captured: list[SearchStepRecord] = []
    previous = search_step_sink()
    set_search_step_sink(captured.append)
    try:
        pairs = _run(stores, _spec("node", query, group_ids=[group]))
    finally:
        set_search_step_sink(previous)
    menhir_uuids = [item.uuid for item in pairs[0][0]]
    assert captured and isinstance(captured[0], SearchStepRecord)
    record = captured[0]
    assert record.lane == "keyword_entity"
    assert [result[0] for result in record.results] == menhir_uuids
    menhir_scores = {
        uuid: score for uuid, _text_hash, score in record.results if score is not None
    }
    assert set(menhir_scores) == set(neo4j_scores)
    for uuid, expected in neo4j_scores.items():
        assert menhir_scores[uuid] == pytest.approx(expected, abs=1e-3)
