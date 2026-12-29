"""Online parity tests for FalkorDB 4.22.1's 512-byte ``+`` text buffer.

FalkorDB joins strings with ``+`` in a 512-byte buffer and returns wrong text when the left side
is 512 bytes of UTF-8. Each test renders its statement through ``dialect_for(store)`` and checks
the same engine-independent value, computed in Python, on both Neo4j and FalkorDB.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.merge_snapshot import decode_node, mention_surface_tokens
from menhir.infrastructure.correlation_queries import CorrelationRepository
from menhir.infrastructure.correlation_queries_merge import _mention_tokens_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
from menhir.infrastructure.graph_text_inventory import ABSORBED_BLOCK_SEPARATOR
from menhir.infrastructure.memory_queries_derived import _absorbed_block_cut

pytestmark = pytest.mark.online

_BYTE_LENGTHS = (511, 512, 513)
_MENTION_SEP = "\n"
_RIGHT_TEXT = "right-é"


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "text_joins.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def tag(store: Any) -> Iterator[str]:
    value = f"test-text-joins-{uuidlib.uuid4()}"
    yield value
    store.execute("MATCH (n {dialect_tag: $t}) DETACH DELETE n", params={"t": value})


def _utf8_text(n_bytes: int) -> str:
    """A string of exactly ``n_bytes`` UTF-8 bytes that includes a multi-byte character."""
    text = "é" + "a" * (n_bytes - len("é".encode()))
    assert len(text.encode("utf-8")) == n_bytes
    return text


def _single_row(store: Any, query: str, params: dict[str, Any]) -> dict[str, Any]:
    rows = store.execute(query, params=params)
    assert len(rows) == 1
    return rows[0]


def _joined(
    store: Any, dialect: CypherDialect, parts: list[str], params: dict[str, Any]
) -> Any:
    query = f"RETURN {dialect.join_text(parts)} AS joined"
    return _single_row(store, query, params)["joined"]


@pytest.mark.parametrize("n_bytes", _BYTE_LENGTHS)
def test_join_text_left_side_and_total_of_n_bytes(store: Any, n_bytes: int) -> None:
    dialect = dialect_for(store)
    right = _RIGHT_TEXT
    left = _utf8_text(n_bytes)
    prefix = _utf8_text(n_bytes - len(right.encode("utf-8")))
    assert len((prefix + right).encode("utf-8")) == n_bytes

    # The left side alone is n bytes; the joined value exceeds it.
    joined_left = _joined(store, dialect, ["$left", "$right"], {"left": left, "right": right})
    assert joined_left == left + right
    # The two parts add up to exactly n bytes.
    joined_total = _joined(
        store, dialect, ["$prefix", "$right"], {"prefix": prefix, "right": right}
    )
    assert joined_total == prefix + right
    # A null part makes the whole join null rather than dropping that part.
    joined_null = _joined(
        store, dialect, ["$left", "$nullable"], {"left": left, "nullable": None}
    )
    assert joined_null is None


@pytest.mark.parametrize("n_bytes", _BYTE_LENGTHS)
def test_absorbed_block_cut_keeps_n_byte_head_and_kept_block(
    store: Any, tag: str, n_bytes: int
) -> None:
    dialect = dialect_for(store)
    head = _utf8_text(n_bytes)
    source_uuid = f"{tag}-source"
    carrier_uuid = f"{tag}-carrier"
    kept_uuid = f"{tag}-kept"
    kept_block = f"{ABSORBED_BLOCK_SEPARATOR}{kept_uuid}) on 2026-01-01 ---\nkept body é"
    cut_block = f"{ABSORBED_BLOCK_SEPARATOR}{carrier_uuid}) on 2026-01-01 ---\ncut body é"
    content = head + kept_block + cut_block
    cut_uuids = [source_uuid]
    absorbed_via = [f"{source_uuid}>{carrier_uuid}"]

    store.execute(
        "CREATE (:AbsorbedBlockProbe {dialect_tag: $t, absorbed_via: $absorbed_via})",
        params={"t": tag, "absorbed_via": absorbed_via},
    )
    query = (
        "MATCH (h:AbsorbedBlockProbe {dialect_tag: $t}) "
        "WITH h, $cut_uuids AS cut_uuids, $content AS content "
        f"RETURN {_absorbed_block_cut('content', dialect)} AS cut"
    )
    base_params = {"t": tag, "cut_uuids": cut_uuids}

    cut = _single_row(store, query, {**base_params, "content": content})["cut"]
    assert cut == head + kept_block
    assert _single_row(store, query, {**base_params, "content": ""})["cut"] == ""
    assert _single_row(store, query, {**base_params, "content": None})["cut"] is None


@pytest.mark.parametrize("n_bytes", _BYTE_LENGTHS)
def test_absorbed_block_cut_result_total_of_n_bytes(
    store: Any, tag: str, n_bytes: int
) -> None:
    """Head plus kept block — the cut result itself — is exactly n_bytes."""
    dialect = dialect_for(store)
    source_uuid = f"{tag}-source"
    carrier_uuid = f"{tag}-carrier"
    kept_uuid = f"{tag}-kept"
    kept_block = f"{ABSORBED_BLOCK_SEPARATOR}{kept_uuid}) on 2026-01-01 ---\nkept body é"
    cut_block = f"{ABSORBED_BLOCK_SEPARATOR}{carrier_uuid}) on 2026-01-01 ---\ncut body é"
    head = _utf8_text(n_bytes - len(kept_block.encode("utf-8")))
    kept_total = head + kept_block
    content = kept_total + cut_block
    assert len(kept_total.encode("utf-8")) == n_bytes
    assert len(content.encode("utf-8")) > n_bytes

    store.execute(
        "CREATE (:AbsorbedBlockProbe {dialect_tag: $t, absorbed_via: $absorbed_via})",
        params={"t": tag, "absorbed_via": [f"{source_uuid}>{carrier_uuid}"]},
    )
    query = (
        "MATCH (h:AbsorbedBlockProbe {dialect_tag: $t}) "
        "WITH h, $cut_uuids AS cut_uuids, $content AS content "
        f"RETURN {_absorbed_block_cut('content', dialect)} AS cut"
    )

    cut = _single_row(
        store, query, {"t": tag, "cut_uuids": [source_uuid], "content": content}
    )["cut"]
    assert cut == kept_total
    assert len(cut.encode("utf-8")) == n_bytes


def _token_surfaces(side: str, episode_uuid: str, n_bytes: int) -> list[str]:
    """Surfaces whose token is exactly n_bytes before the last one is appended (the left side)."""
    token_prefix = _MENTION_SEP.join([side, episode_uuid, "é"])
    pad_bytes = n_bytes - len(token_prefix.encode("utf-8")) - len(_MENTION_SEP)
    surfaces = ["é", _utf8_text(pad_bytes), "tail"]
    left_side = _MENTION_SEP.join([side, episode_uuid, *surfaces[:-1]])
    assert len(left_side.encode("utf-8")) == n_bytes
    return surfaces


def _mentions_relationship(episode_uuid: str, surfaces: list[str]) -> dict[str, Any]:
    return {
        "type": "MENTIONS",
        "direction": "in",
        "peer_labels": ["Episodic"],
        "peer_uuid": episode_uuid,
        "properties": {"surfaces": list(surfaces)},
    }


@pytest.mark.parametrize("n_bytes", _BYTE_LENGTHS)
def test_mention_tokens_cross_n_bytes_and_match_merge_snapshot(
    store: Any, tag: str, n_bytes: int
) -> None:
    dialect = dialect_for(store)
    absorbed_uuid = f"{tag}-absorbed"
    survivor_uuid = f"{tag}-survivor"
    shared_ep = f"ep-shared-{tag}"
    unshared_ep = f"ep-unshared-{tag}"
    absorbed_surfaces = _token_surfaces("a", shared_ep, n_bytes)
    survivor_surfaces = _token_surfaces("s", shared_ep, n_bytes)
    unshared_surfaces = _token_surfaces("s", unshared_ep, n_bytes)

    store.execute(
        """
        CREATE (a:Entity {uuid: $absorbed_uuid, dialect_tag: $t})
        CREATE (s:Entity {uuid: $survivor_uuid, dialect_tag: $t})
        CREATE (ep:Episodic {uuid: $shared_ep, dialect_tag: $t})
        CREATE (other:Episodic {uuid: $unshared_ep, dialect_tag: $t})
        CREATE (ep)-[:MENTIONS {surfaces: $absorbed_surfaces}]->(a)
        CREATE (ep)-[:MENTIONS {surfaces: $survivor_surfaces}]->(s)
        CREATE (other)-[:MENTIONS {surfaces: $unshared_surfaces}]->(s)
        """,
        params={
            "t": tag,
            "absorbed_uuid": absorbed_uuid,
            "survivor_uuid": survivor_uuid,
            "shared_ep": shared_ep,
            "unshared_ep": unshared_ep,
            "absorbed_surfaces": absorbed_surfaces,
            "survivor_surfaces": survivor_surfaces,
            "unshared_surfaces": unshared_surfaces,
        },
    )

    expected = mention_surface_tokens(
        {
            "uuid": survivor_uuid,
            "relationships": [
                _mentions_relationship(shared_ep, survivor_surfaces),
                _mentions_relationship(unshared_ep, unshared_surfaces),
            ],
        },
        {
            "uuid": absorbed_uuid,
            "relationships": [_mentions_relationship(shared_ep, absorbed_surfaces)],
        },
    )

    query = (
        "MATCH (absorbed:Entity {uuid: $absorbed_uuid}) "
        "MATCH (survivor:Entity {uuid: $survivor_uuid}) "
        "WITH survivor, absorbed, "
        "[(mep:Episodic)-[:MENTIONS]->(absorbed) | mep.uuid] AS absorbed_mention_eps "
        f"{_mention_tokens_cypher(dialect, 'survivor, absorbed, absorbed_mention_eps')} "
        "RETURN live_mention_tokens AS tokens"
    )
    tokens = _single_row(
        store,
        query,
        {
            "absorbed_uuid": absorbed_uuid,
            "survivor_uuid": survivor_uuid,
            "mention_sep": _MENTION_SEP,
        },
    )["tokens"]
    assert sorted(tokens) == expected


def _total_token_surfaces(side: str, episode_uuid: str, n_bytes: int) -> list[str]:
    """Surfaces whose whole token, side and episode uuid included, is exactly n_bytes."""
    fixed = _MENTION_SEP.join([side, episode_uuid, "é"])
    pad_bytes = n_bytes - len(fixed.encode("utf-8")) - 2 * len(_MENTION_SEP) - len("tail")
    surfaces = ["é", _utf8_text(pad_bytes), "tail"]
    token = _MENTION_SEP.join([side, episode_uuid, *surfaces])
    assert len(token.encode("utf-8")) == n_bytes
    return surfaces


@pytest.mark.parametrize("n_bytes", _BYTE_LENGTHS)
def test_mention_token_total_of_n_bytes_matches_merge_snapshot(
    store: Any, tag: str, n_bytes: int
) -> None:
    """Each whole MENTIONS token — fully assembled — is exactly n_bytes."""
    dialect = dialect_for(store)
    absorbed_uuid = f"{tag}-absorbed"
    survivor_uuid = f"{tag}-survivor"
    shared_ep = f"ep-shared-{tag}"
    absorbed_surfaces = _total_token_surfaces("a", shared_ep, n_bytes)
    survivor_surfaces = _total_token_surfaces("s", shared_ep, n_bytes)

    store.execute(
        """
        CREATE (a:Entity {uuid: $absorbed_uuid, dialect_tag: $t})
        CREATE (s:Entity {uuid: $survivor_uuid, dialect_tag: $t})
        CREATE (ep:Episodic {uuid: $shared_ep, dialect_tag: $t})
        CREATE (ep)-[:MENTIONS {surfaces: $absorbed_surfaces}]->(a)
        CREATE (ep)-[:MENTIONS {surfaces: $survivor_surfaces}]->(s)
        """,
        params={
            "t": tag,
            "absorbed_uuid": absorbed_uuid,
            "survivor_uuid": survivor_uuid,
            "shared_ep": shared_ep,
            "absorbed_surfaces": absorbed_surfaces,
            "survivor_surfaces": survivor_surfaces,
        },
    )

    expected = mention_surface_tokens(
        {
            "uuid": survivor_uuid,
            "relationships": [_mentions_relationship(shared_ep, survivor_surfaces)],
        },
        {
            "uuid": absorbed_uuid,
            "relationships": [_mentions_relationship(shared_ep, absorbed_surfaces)],
        },
    )
    assert len(expected) == 2
    for token in expected:
        assert len(token.encode("utf-8")) == n_bytes

    query = (
        "MATCH (absorbed:Entity {uuid: $absorbed_uuid}) "
        "MATCH (survivor:Entity {uuid: $survivor_uuid}) "
        "WITH survivor, absorbed, "
        "[(mep:Episodic)-[:MENTIONS]->(absorbed) | mep.uuid] AS absorbed_mention_eps "
        f"{_mention_tokens_cypher(dialect, 'survivor, absorbed, absorbed_mention_eps')} "
        "RETURN live_mention_tokens AS tokens"
    )
    tokens = _single_row(
        store,
        query,
        {
            "absorbed_uuid": absorbed_uuid,
            "survivor_uuid": survivor_uuid,
            "mention_sep": _MENTION_SEP,
        },
    )["tokens"]
    assert sorted(tokens) == expected
    for token in tokens:
        assert len(token.encode("utf-8")) == n_bytes


_SURVIVOR_LAST_SURFACE = "seam"


def _token_bytes(
    side: str, episode_uuid: str, surfaces: list[str], *, boundary: str
) -> int:
    """UTF-8 bytes of the token's left side (before the last surface) or of the whole token."""
    parts = [side, episode_uuid, *surfaces]
    measured = _MENTION_SEP.join(parts if boundary == "total" else parts[:-1])
    return len(measured.encode("utf-8"))


def _last_surface_replaced(surfaces: list[str], last: str) -> list[str]:
    """The same surfaces with the final one swapped for an equally sized, distinct surface."""
    assert len(last.encode("utf-8")) == len(surfaces[-1].encode("utf-8"))
    return [*surfaces[:-1], last]


def _captured_mention_tokens(
    repo: CorrelationRepository, survivor_uuid: str, absorbed_uuid: str
) -> list[str]:
    """The PREPARE snapshot's MENTIONS tokens, read through the production snapshot path."""
    survivor = repo.capture_node_state(survivor_uuid)
    absorbed = repo.capture_node_state(absorbed_uuid)
    assert survivor is not None and absorbed is not None
    return mention_surface_tokens(decode_node(survivor), decode_node(absorbed))


def _surfaces_of(store: Any, episode_uuid: str, entity_uuid: str) -> list[list[str] | None]:
    """The ``surfaces`` of every MENTIONS edge from the episode to the entity."""
    rows = store.execute(
        "MATCH (e:Episodic {uuid: $ep})-[m:MENTIONS]->(n:Entity {uuid: $ent}) "
        "RETURN m.surfaces AS surfaces",
        params={"ep": episode_uuid, "ent": entity_uuid},
    )
    return [list(row["surfaces"]) if row["surfaces"] is not None else None for row in rows]


@pytest.mark.parametrize("n_bytes", _BYTE_LENGTHS)
@pytest.mark.parametrize("boundary", ["left_side", "total"])
def test_merge_accepts_boundary_mention_tokens_and_keeps_surfaces_intact(
    store: Any, tag: str, n_bytes: int, boundary: str
) -> None:
    """A REAL merge whose MENTIONS surfaces put the mention token on the 512-byte ``+`` boundary.

    The token's left side (the part before the last surface) is exactly n_bytes, or the whole token
    is. ``merge_entity`` compares its live tokens with the PREPARE snapshot's, so a join truncated
    on the boundary refuses the merge; accepted, the survivor must keep its surfaces -- the appended
    ones included -- byte for byte.
    """
    build = _total_token_surfaces if boundary == "total" else _token_surfaces
    survivor_uuid = f"{tag}-survivor"
    absorbed_uuid = f"{tag}-absorbed"
    shared_ep = f"ep-shared-{tag}"
    absorbed_surfaces = build("a", shared_ep, n_bytes)
    survivor_surfaces = _last_surface_replaced(
        build("s", shared_ep, n_bytes), _SURVIVOR_LAST_SURFACE
    )
    for side, surfaces in (("a", absorbed_surfaces), ("s", survivor_surfaces)):
        assert _token_bytes(side, shared_ep, surfaces, boundary=boundary) == n_bytes

    store.execute(
        """
        CREATE (s:Entity {uuid: $survivor_uuid, dialect_tag: $t, name: 'survivor entity',
                          scope: 'PERSISTENT', freshness: 'ACTIVE'})
        CREATE (a:Entity {uuid: $absorbed_uuid, dialect_tag: $t, name: 'absorbed entity',
                          scope: 'PERSISTENT', freshness: 'ACTIVE'})
        CREATE (ep:Episodic {uuid: $shared_ep, dialect_tag: $t})
        CREATE (ep)-[:MENTIONS {surfaces: $absorbed_surfaces}]->(a)
        CREATE (ep)-[:MENTIONS {surfaces: $survivor_surfaces}]->(s)
        """,
        params={
            "t": tag,
            "survivor_uuid": survivor_uuid,
            "absorbed_uuid": absorbed_uuid,
            "shared_ep": shared_ep,
            "absorbed_surfaces": absorbed_surfaces,
            "survivor_surfaces": survivor_surfaces,
        },
    )

    repo = CorrelationRepository(store)
    expected = _captured_mention_tokens(repo, survivor_uuid, absorbed_uuid)
    assert sorted(expected) == sorted([
        _MENTION_SEP.join(["a", shared_ep, *absorbed_surfaces]),
        _MENTION_SEP.join(["s", shared_ep, *survivor_surfaces]),
    ])

    result = repo.merge_entity(
        survivor_uuid,
        absorbed_uuid,
        similarity=0.99,
        read_epoch=repo.read_merge_copy_epoch(survivor_uuid) or 0,
        expected_mention_surfaces=expected,
    )
    assert result["merged"] == 1, result
    assert result["deleted"] == 1, result

    added = [surface for surface in absorbed_surfaces if surface not in survivor_surfaces]
    assert added == [absorbed_surfaces[-1]]
    merged_surfaces = _surfaces_of(store, shared_ep, survivor_uuid)
    assert merged_surfaces == [[*survivor_surfaces, *added]]
    assert [surface.encode("utf-8") for surface in merged_surfaces[0] or []] == [
        surface.encode("utf-8") for surface in [*survivor_surfaces, *added]
    ]
    assert _surfaces_of(store, shared_ep, absorbed_uuid) == []
