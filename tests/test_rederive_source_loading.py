"""Source loading for the derived re-derive job (#201/#204/#206 loader part).

Offline tests pin the Cypher text and the Python handling (filter before the bound, the
``MAX_REDERIVE_SOURCES`` limit param, ``source_times`` alignment, ``sources_truncated``, and the
NULL-safe CAS guard) against scripted stores. The online tests run the same behaviour against
real Neo4j and FalkorDBLite, parametrized like
``tests/infrastructure/test_falkor_operation_matrix_parity.py``:

* 25 empty-content episodes plus 3 valid ones load the 3 valid sources (empty episodes cannot
  shadow valid ones behind a LIMIT);
* 30 valid sources all load, and more than the bound loads the bound with
  ``sources_truncated`` set;
* a fact edge whose ``rederive_flagged_at`` is NULL applies successfully when the caller passes
  ``flagged_at=None`` (not ``cas_failed`` forever);
* ``source_times`` is aligned with ``sources`` (``valid_at`` or ``created_at``, else None);
* a blocked cited episode still fences the whole item (no sources), preserving the fence
  contract the job relies on to avoid deleting/blanking on top of an erase.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure import memory_queries_rederive as rederive_module
from menhir.infrastructure.falkor import FalkorLiteRepository, NamespaceFenceLocks
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.memory_queries_rederive import MAX_REDERIVE_SOURCES

NAMESPACE = "ns-a"

EPOCH = 4
FLAGGED_AT = "2026-01-01T00:00:00Z"


# --------------------------------------------------------------------------- scripted stores
class ScriptedStore:
    """Records every statement and replays one scripted row list per ``execute`` call."""

    cypher_engine = "neo4j"

    def __init__(self, script: list[list[dict[str, Any]]]) -> None:
        self._script = list(script)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any):
        self.calls.append((query, dict(params or {})))
        return self._script.pop(0) if self._script else []


class ScriptedFalkorStore(ScriptedStore):
    """The same store under the FalkorDB dialect."""

    cypher_engine = "falkor"


class FencedStore(ScriptedStore):
    """A store whose ``execute_write`` runs ``work`` against itself (the copy-fence transaction)."""

    def execute_write(self, work: Any) -> Any:
        return work(self)


class FencedFalkorStore(FencedStore):
    """Under the FalkorDB dialect the copy fence takes the in-process lock (no lock statement),
    as a real FalkorLiteRepository does."""

    cypher_engine = "falkor"

    def __init__(self, script: list[list[dict[str, Any]]]) -> None:
        super().__init__(script)
        self.fence_locks = NamespaceFenceLocks()


def item_row(episodes: list[str]) -> dict[str, Any]:
    return {
        "pending": True, "flagged_at": FLAGGED_AT, "episodes": episodes,
        "text": "old fact", "name": "A RELATES_TO B", "fence_key": NAMESPACE,
    }


def load_fact(store: Any, native: bool = False) -> Any:
    return MemoryQueryRepository(store)._load_derived_rederive_item_impl(
        "fact", "e1", NAMESPACE, native=native
    )


def source_row(uuid: str, content: str, source_time: Any = None) -> dict[str, Any]:
    return {"uuid": uuid, "blocked": False, "content": content, "source_time": source_time}


# --------------------------------------------------------------------------- offline: load
@pytest.mark.parametrize("store_cls,native", [(ScriptedStore, False), (ScriptedFalkorStore, True)],
                         ids=["neo4j", "falkor"])
def test_load_filters_blocked_and_empty_before_the_bound_limit(store_cls, native):
    """The content statement filters blocked and empty/NULL content in Cypher before
    ``LIMIT $source_limit`` (bound + 1), so empty episodes cannot shadow valid ones."""
    episodes = [f"ep-empty-{i:02d}" for i in range(25)] + [f"ep-valid-{i}" for i in range(3)]
    store = store_cls([
        [item_row(episodes)],
        [{"epoch": EPOCH, "erasing_ops": 0}],
        [source_row(f"ep-valid-{i}", f"valid source {i}", f"2026-01-0{i + 1}T00:00:00Z")
         for i in range(3)],
        [{"blocked": False}],
        [item_row(episodes)],  # read again: unchanged
    ])

    item = load_fact(store, native=native)

    assert item is not None
    assert item["fenced"] is False
    assert item["sources"] == [f"valid source {i}" for i in range(3)]
    assert item["source_times"] == [f"2026-01-0{i + 1}T00:00:00Z" for i in range(3)]
    assert not item.get("sources_truncated")
    content_query, content_params = store.calls[2]
    assert "n.content IS NOT NULL" in content_query
    assert "n.content <> ''" in content_query
    assert "NOT blocked" in content_query
    assert content_query.index("n.content <> ''") < content_query.index("LIMIT")
    assert "LIMIT $source_limit" in content_query
    assert "LIMIT 20" not in content_query
    assert content_params["source_limit"] == MAX_REDERIVE_SOURCES + 1
    assert MAX_REDERIVE_SOURCES == 200


def test_load_returns_thirty_valid_sources_up_to_the_bound():
    episodes = [f"ep-{i:02d}" for i in range(30)]
    store = ScriptedStore([
        [item_row(episodes)],
        [{"epoch": EPOCH, "erasing_ops": 0}],
        [source_row(u, f"source {u}", "2026-01-01T00:00:00Z") for u in episodes],
        [{"blocked": False}],
        [item_row(episodes)],  # read again: unchanged
    ])

    item = load_fact(store)

    assert item is not None
    assert item["sources"] == [f"source {u}" for u in episodes]
    assert item["source_times"] == ["2026-01-01T00:00:00Z"] * 30
    assert not item.get("sources_truncated")


def test_load_marks_sources_truncated_above_the_bound(monkeypatch):
    monkeypatch.setattr(rederive_module, "MAX_REDERIVE_SOURCES", 2)
    episodes = ["ep-0", "ep-1", "ep-2"]
    store = ScriptedStore([
        [item_row(episodes)],
        [{"epoch": EPOCH, "erasing_ops": 0}],
        [source_row(u, f"source {u}", "2026-01-01T00:00:00Z") for u in episodes],
        [{"blocked": False}],
        [item_row(episodes)],  # read again: unchanged
    ])

    item = load_fact(store)

    assert item is not None
    assert item["sources"] == ["source ep-0", "source ep-1"]
    assert item["source_times"] == ["2026-01-01T00:00:00Z"] * 2
    assert item["sources_truncated"] is True
    assert store.calls[2][1]["source_limit"] == 3


def test_source_times_aligned_with_none_for_a_missing_timestamp():
    episodes = ["ep-0", "ep-1", "ep-2"]
    store = ScriptedStore([
        [item_row(episodes)],
        [{"epoch": EPOCH, "erasing_ops": 0}],
        [
            source_row("ep-0", "first", "2026-01-01T00:00:00Z"),
            source_row("ep-1", "second", None),
            {"uuid": "ep-2", "blocked": False, "content": "third",
             "valid_at": "2026-01-03T00:00:00Z"},
        ],
        [{"blocked": False}],
        [item_row(episodes)],  # read again: unchanged
    ])

    item = load_fact(store)

    assert item is not None
    assert item["sources"] == ["first", "second", "third"]
    assert item["source_times"] == ["2026-01-01T00:00:00Z", None, "2026-01-03T00:00:00Z"]


def test_blocked_probe_fences_the_item_even_when_valid_sources_exist():
    """Filtering blocked episodes before the limit must not lose the fence signal: any blocked
    cited episode fences the whole item with no sources (the job then defers, never deletes)."""
    store = ScriptedStore([
        [item_row(["ep-0", "ep-1"])],
        [{"epoch": EPOCH, "erasing_ops": 0}],
        [source_row("ep-1", "surviving source", "2026-01-01T00:00:00Z")],
        [{"blocked": True}],
    ])

    item = load_fact(store)

    assert item is not None
    assert item["fenced"] is True
    assert item["sources"] == []
    assert item["source_times"] == []


def test_blocked_source_row_still_fences_the_item():
    store = ScriptedStore([
        [item_row(["ep-1"])],
        [{"epoch": EPOCH, "erasing_ops": 0}],
        [{"uuid": "ep-1", "blocked": True, "content": None}],
        [],
    ])

    item = load_fact(store)

    assert item is not None
    assert item["fenced"] is True
    assert item["sources"] == [] and item["source_times"] == []


def test_genuinely_empty_valid_set_keeps_current_behaviour():
    store = ScriptedStore([
        [item_row(["ep-0"])],
        [{"epoch": EPOCH, "erasing_ops": 0}],
        [],
        [{"blocked": False}],
        [item_row(["ep-0"])],  # read again: unchanged
    ])

    item = load_fact(store)

    assert item is not None
    assert item["fenced"] is False
    assert item["sources"] == [] and item["source_times"] == []
    assert not item.get("sources_truncated")


# --------------------------------------------------------------------------- offline: apply guard
_APPLY_BASE: dict[str, Any] = {
    "repair_key": "k1", "item_uuid": "e1", "episodes": ["ep-1"],
    "namespace": NAMESPACE, "fence_key": NAMESPACE, "read_epoch": EPOCH,
}


@pytest.mark.parametrize("store_cls", [FencedStore, FencedFalkorStore], ids=["neo4j", "falkor"])
@pytest.mark.parametrize("flagged_at", [None, ""], ids=["none", "empty"])
@pytest.mark.parametrize("kind,var", [("fact", "r"), ("entity", "e")], ids=["fact", "entity"])
def test_apply_guard_is_null_safe_on_both_dialects(store_cls, flagged_at, kind, var):
    """``coalesce(toString(x['rederive_flagged_at']), '') = coalesce($flagged_at, '')`` on both
    dialect paths, so a NULL stored value matches a None/'' param instead of failing CAS forever.
    No ``datetime()`` may appear on the Falkor path."""
    # S1 W4: an entity apply first reads the Entity's own fence key (key_from_uuid) and verifies it
    # against the loaded key; that lookup is not part of the fence sequence asserted below.
    lead = [[{"fence_key": NAMESPACE}]] if kind == "entity" else []
    # The Neo4j copy fence locks with a statement; the native (FalkorDB) one holds fence_locks.
    lock = [] if store_cls is FencedFalkorStore else [[]]
    store = store_cls(lead + lock + [
        [{"epoch": EPOCH, "erasing_ops": 0, "marked": []}],  # COPY_RECHECK_CYPHER
        [{"c": 1}],  # the write
    ])
    extra = (
        {"item_kind": "fact", "new_text": "new fact", "embedding": [0.1, 0.2]}
        if kind == "fact" else {"item_kind": "entity", "new_text": "new summary"}
    )

    applied = MemoryQueryRepository(store).apply_derived_rederive(
        **_APPLY_BASE, flagged_at=flagged_at, **extra
    )

    assert applied is True
    store.calls = store.calls[len(lead):]
    write_query = store.calls[-1][0]
    guard = f"coalesce(toString({var}['rederive_flagged_at']), '') = coalesce($flagged_at, '')"
    assert guard in write_query
    assert f"toString({var}['rederive_flagged_at']) = $flagged_at" not in write_query
    if store_cls is FencedFalkorStore:
        assert "datetime(" not in write_query


# --------------------------------------------------------------------------- online: both engines
@pytest.fixture(params=["neo4j", "falkor"])
def source_repo(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        repo = FalkorLiteRepository(tmp_path / "rederive-source-loading.rdb")
        try:
            yield repo
        finally:
            repo.close()


def seed_episodes(repo: Any, tag: str, ns: str, rows: list[dict[str, Any]]) -> None:
    repo.execute(
        """
        UNWIND $rows AS r
        CREATE (:Episodic {uuid: r.uuid, group_id: $ns, content: r.content,
                           valid_at: r.valid_at, created_at: r.created_at,
                           erased_at: r.erased_at, test_tag: $tag})
        """,
        {"rows": rows, "ns": ns, "tag": tag},
    )


def episode_row(uuid: str, content: str, **kw: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "uuid": uuid, "content": content, "valid_at": None, "created_at": None, "erased_at": None,
    }
    row.update(kw)
    return row


def seed_fact(
    repo: Any, tag: str, ns: str, edge: str, episodes: list[str], *,
    with_flagged_at: bool = True, with_repair: bool = False,
) -> str:
    """A flagged fact edge over ``episodes``; optionally without ``rederive_flagged_at`` (NULL)."""
    repair_key = f"{tag}\x1f{edge}"
    flagged_fragment = "rederive_flagged_at: $at," if with_flagged_at else ""
    repo.execute(
        f"""
        CREATE (a:Entity {{uuid: $ea, name: 'source loading probe', group_id: $ns, test_tag: $tag}})
        CREATE (b:Entity {{uuid: $eb, name: 'target', group_id: $ns, test_tag: $tag}})
        CREATE (a)-[:RELATES_TO {{uuid: $edge, name: 'HAS_VALUE', fact: 'old fact',
                                  episodes: $episodes, group_id: $ns, rederive_pending: true,
                                  rederive_reason: 'source_erased', {flagged_fragment}
                                  test_tag: $tag}}]->(b)
        """
        + (
            """
            CREATE (:DerivedRederiveRepair {repair_key: $key, item_uuid: $edge,
                                            item_kind: 'fact', namespace: $ns,
                                            status: 'pending', created_at: $at, test_tag: $tag})
            """
            if with_repair else ""
        ),
        {
            "tag": tag, "ns": ns, "ea": f"{tag}-ea", "eb": f"{tag}-eb", "edge": edge,
            "episodes": episodes, "at": FLAGGED_AT, "key": repair_key,
        },
    )
    return repair_key


def cleanup(repo: Any, tag: str) -> None:
    repo.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", {"t": tag})
    repo.execute(
        "MATCH (r:DerivedRederiveRepair) WHERE r.repair_key CONTAINS $t DETACH DELETE r",
        {"t": tag},
    )
    repo.execute(
        "MATCH (f:EvidenceNamespaceFence) WHERE f.namespace_key STARTS WITH $t DETACH DELETE f",
        {"t": tag},
    )


def load_item(repo: Any, ns: str, edge: str) -> dict[str, Any]:
    item = MemoryGraphAdapter(neo4j=repo).load_derived_rederive_item("fact", edge, namespace=ns)
    assert item is not None
    return item


@pytest.mark.online
def test_load_returns_valid_sources_beyond_twenty_empty_episodes(source_repo) -> None:
    """25 empty-content episodes (uuid-sorted first) plus 3 valid ones: the load returns the 3
    valid sources instead of the empty first page the old LIMIT 20 produced."""
    repo = source_repo
    tag = f"test-rsl-empty-{uuidlib.uuid4()}"
    ns = f"{tag}-ns"
    try:
        empty = [episode_row(f"{tag}-a-empty-{i:02d}", "") for i in range(25)]
        valid = [
            episode_row(f"{tag}-z-valid-{i}", f"valid source {i}",
                        valid_at=f"2026-01-0{i + 1}T00:00:00Z",
                        created_at="2026-02-01T00:00:00Z")
            for i in range(3)
        ]
        seed_episodes(repo, tag, ns, empty + valid)
        edge = f"{tag}-edge"
        seed_fact(repo, tag, ns, edge, [r["uuid"] for r in empty + valid])

        item = load_item(repo, ns, edge)

        assert item["fenced"] is False
        assert item["sources"] == [f"valid source {i}" for i in range(3)]
        assert item["source_times"] == [f"2026-01-0{i + 1}T00:00:00Z" for i in range(3)]
        assert not item.get("sources_truncated")
    finally:
        cleanup(repo, tag)


@pytest.mark.online
def test_load_returns_thirty_valid_sources(source_repo) -> None:
    repo = source_repo
    tag = f"test-rsl-thirty-{uuidlib.uuid4()}"
    ns = f"{tag}-ns"
    try:
        rows = [
            episode_row(f"{tag}-ep-{i:02d}", f"source {i}", created_at="2026-01-01T00:00:00Z")
            for i in range(30)
        ]
        seed_episodes(repo, tag, ns, rows)
        edge = f"{tag}-edge"
        seed_fact(repo, tag, ns, edge, [r["uuid"] for r in rows])

        item = load_item(repo, ns, edge)

        assert item["sources"] == [f"source {i}" for i in range(30)]
        assert item["source_times"] == ["2026-01-01T00:00:00Z"] * 30
        assert not item.get("sources_truncated")
    finally:
        cleanup(repo, tag)


@pytest.mark.online
def test_load_truncates_above_the_bound_and_flags_it(source_repo) -> None:
    repo = source_repo
    tag = f"test-rsl-trunc-{uuidlib.uuid4()}"
    ns = f"{tag}-ns"
    try:
        rows = [
            episode_row(f"{tag}-ep-{i:03d}", f"source {i}")
            for i in range(MAX_REDERIVE_SOURCES + 5)
        ]
        seed_episodes(repo, tag, ns, rows)
        edge = f"{tag}-edge"
        seed_fact(repo, tag, ns, edge, [r["uuid"] for r in rows])

        item = load_item(repo, ns, edge)

        assert len(item["sources"]) == MAX_REDERIVE_SOURCES
        assert len(item["source_times"]) == MAX_REDERIVE_SOURCES
        assert item["sources_truncated"] is True
    finally:
        cleanup(repo, tag)


@pytest.mark.online
def test_source_times_aligned_valid_at_then_created_at_then_none(source_repo) -> None:
    repo = source_repo
    tag = f"test-rsl-times-{uuidlib.uuid4()}"
    ns = f"{tag}-ns"
    try:
        rows = [
            episode_row(f"{tag}-a-ep", "first", valid_at="2026-01-01T00:00:00Z",
                        created_at="2026-02-01T00:00:00Z"),
            episode_row(f"{tag}-b-ep", "second", created_at="2026-02-02T00:00:00Z"),
            episode_row(f"{tag}-c-ep", "third"),
        ]
        seed_episodes(repo, tag, ns, rows)
        edge = f"{tag}-edge"
        seed_fact(repo, tag, ns, edge, [r["uuid"] for r in rows])

        item = load_item(repo, ns, edge)

        assert item["sources"] == ["first", "second", "third"]
        assert item["source_times"] == [
            "2026-01-01T00:00:00Z", "2026-02-02T00:00:00Z", None,
        ]
    finally:
        cleanup(repo, tag)


@pytest.mark.online
def test_apply_succeeds_when_rederive_flagged_at_is_null(source_repo) -> None:
    """A fact edge flagged without ``rederive_flagged_at`` (NULL): the load reports
    ``flagged_at=None`` and the apply CAS must match it, not fail forever."""
    repo = source_repo
    tag = f"test-rsl-null-{uuidlib.uuid4()}"
    ns = f"{tag}-ns"
    try:
        seed_episodes(repo, tag, ns, [episode_row(f"{tag}-ep", "surviving source")])
        edge = f"{tag}-edge"
        repair_key = seed_fact(
            repo, tag, ns, edge, [f"{tag}-ep"], with_flagged_at=False, with_repair=True
        )
        adapter = MemoryGraphAdapter(neo4j=repo)
        item = adapter.load_derived_rederive_item("fact", edge, namespace=ns)
        assert item is not None
        assert item["flagged_at"] is None
        assert item["sources"] == ["surviving source"]

        applied = adapter.apply_derived_rederive(
            repair_key=repair_key, item_kind="fact", item_uuid=edge,
            flagged_at=item["flagged_at"], episodes=item["episodes_raw"],
            new_text="rewritten fact", embedding=[0.1, 0.2], namespace=ns,
            fence_key=item["fence_key"], read_epoch=item["epoch"],
        )

        assert applied is True
        rows = repo.execute(
            "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r.fact AS fact, "
            "coalesce(r.rederive_pending, false) AS pending",
            {"u": edge},
        )
        assert rows and rows[0]["fact"] == "rewritten fact"
        assert rows[0]["pending"] is False
        repairs = repo.execute(
            "MATCH (r:DerivedRederiveRepair {repair_key: $k}) RETURN r.status AS status",
            {"k": repair_key},
        )
        assert repairs and repairs[0]["status"] == "done"
    finally:
        cleanup(repo, tag)


@pytest.mark.online
def test_blocked_episodes_beyond_the_limit_still_fence_the_item(source_repo) -> None:
    """25 erased episodes plus 3 valid ones: filtering blocked episodes before the limit must
    not lose the fence -- the item is fenced with no sources, so nothing is deleted/blanked."""
    repo = source_repo
    tag = f"test-rsl-blocked-{uuidlib.uuid4()}"
    ns = f"{tag}-ns"
    try:
        blocked = [
            episode_row(f"{tag}-a-blocked-{i:02d}", "sealed text", erased_at=FLAGGED_AT)
            for i in range(25)
        ]
        valid = [episode_row(f"{tag}-z-valid-{i}", f"valid source {i}") for i in range(3)]
        seed_episodes(repo, tag, ns, blocked + valid)
        edge = f"{tag}-edge"
        seed_fact(repo, tag, ns, edge, [r["uuid"] for r in blocked + valid])

        item = load_item(repo, ns, edge)

        assert item["fenced"] is True
        assert item["sources"] == []
        assert item["source_times"] == []
    finally:
        cleanup(repo, tag)
