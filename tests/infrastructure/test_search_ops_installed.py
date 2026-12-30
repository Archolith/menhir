"""Offline tests for Unit 2: one MenhirSearchOperations installed on both real drivers.

No database and no network: only the client/connection is stubbed.

* The Neo4j driver is the real ``graphiti_core.driver.neo4j_driver.Neo4jDriver`` built by
  ``Neo4jBackend.build_graphiti_driver`` with a simple store object holding uri, user,
  password and database.  Only ``neo4j.AsyncGraphDatabase.driver`` is replaced, so any
  attempt to open a connection fails.
* The Falkor driver is the real ``FalkorLiteRepository.graphiti_driver`` built with the
  embedded server, redis and the ``falkordb`` client modules stubbed (as
  ``tests/test_keyword_search_wiring.py`` does).  ``falkordb`` is not installed on this
  machine, so the falkordb client modules are stubbed first and then the real
  ``graphiti_core.driver.falkordb_driver`` module is imported: the real base-class
  ``search_ops`` property and ``GraphDriver.clone`` are exercised.  If that import ever
  fails, a faithful stub module with the same base surface is installed instead.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import sys
import types
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from graphiti_core.driver.driver import GraphDriver, GraphProvider
from graphiti_core.driver.neo4j_driver import Neo4jDriver
from graphiti_core.driver.operations.search_ops import SearchOperations
from graphiti_core.search import search_utils
from graphiti_core.search.search_filters import SearchFilters

from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graphiti_vector_search import MenhirSearchOperations
from menhir.infrastructure.neo4j_backend import Neo4jBackend
from menhir.infrastructure.search_step_records import (
    SearchStepRecord,
    ranked_text_sha256,
    set_search_step_sink,
)
from menhir.infrastructure.vector_indexes import (
    ENTITY_NAME_EMBEDDING,
    RELATES_TO_FACT_EMBEDDING,
    SHOW_VECTOR_INDEXES,
    VectorIndexSpec,
)

_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
_VEC = [0.1, 0.2, 0.3]

#: Statements Graphiti's stock fulltext operations send; Menhir's keyword lanes never send them.
_STOCK_FULLTEXT_MARKERS = (
    "db.index.fulltext",
    "db.idx.fulltext",
    "YIELD node",
    "YIELD relationship",
)


class _Rec(dict):
    def data(self) -> dict[str, Any]:
        return dict(self)


def _entity_row(uuid: str, *, name: str = "a", summary: str = "") -> dict[str, Any]:
    return {
        "uuid": uuid,
        "name": name,
        "group_id": "g",
        "created_at": _NOW,
        "summary": summary,
        "labels": ["Entity"],
        "attributes": {"uuid": uuid, "name": name, "extra": 1},
    }


def _fact_row(uuid: str) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "source_node_uuid": "s",
        "target_node_uuid": "t",
        "group_id": "g",
        "created_at": _NOW,
        "name": "a",
        "fact": "a",
        "episodes": ["ep"],
        "expired_at": None,
        "valid_at": None,
        "invalid_at": None,
        "reference_time": None,
        "attributes": {"uuid": uuid},
    }


def _episode_row(uuid: str) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "name": "episode",
        "group_id": "g",
        "created_at": _NOW,
        "source": "text",
        "source_description": "doc",
        "content": "a",
        "valid_at": _NOW,
        "entity_edges": [],
    }


def _community_row(uuid: str) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "name": "a",
        "group_id": "g",
        "created_at": _NOW,
        "name_embedding": None,
        "summary": "",
    }


def _show_row(
    spec: VectorIndexSpec, *, name: str | None = None, state: str = "ONLINE", dims: int = 3
) -> dict[str, Any]:
    """One ``SHOW VECTOR INDEXES`` row, shaped as Neo4j returns it."""
    return {
        "name": name or spec.name,
        "state": state,
        "entityType": spec.entity_type,
        "labelsOrTypes": [spec.label],
        "properties": [spec.prop],
        "options": {
            "indexConfig": {
                "vector.similarity_function": "cosine",
                "vector.dimensions": dims,
            }
        },
    }


# ---------------------------------------------------------------------------
# 1. Fixtures: the real drivers, built without a running loop and offline
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _sink_off() -> Iterator[None]:
    """Every test starts and ends with search step recording off."""
    set_search_step_sink(None)
    yield
    set_search_step_sink(None)


@pytest.fixture
def records() -> Iterator[list[SearchStepRecord]]:
    captured: list[SearchStepRecord] = []
    set_search_step_sink(captured.append)
    yield captured
    set_search_step_sink(None)


def _count_menhir_ops(monkeypatch: pytest.MonkeyPatch) -> list[MenhirSearchOperations]:
    """Record every MenhirSearchOperations created while the patch is installed."""
    created: list[MenhirSearchOperations] = []
    original_init = MenhirSearchOperations.__init__

    def _init(self: MenhirSearchOperations) -> None:
        original_init(self)
        created.append(self)

    monkeypatch.setattr(MenhirSearchOperations, "__init__", _init)
    return created


def _off_loop(build: Callable[[], Any]) -> Any:
    """Build a driver on a thread with no running event loop, as the sync path does.

    ``Neo4jDriver`` and ``FalkorDriver`` only schedule their index build when a loop is
    running; building without one keeps the offline construction off the database.
    """
    def _run() -> Any:
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        return build()

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_run).result()


class _Neo4jStore:
    """The plain store object ``Neo4jBackend`` reads its connection settings from."""

    uri = "neo4j://localhost:7687"
    user = "neo4j"
    password = "not-a-real-password"
    database = "menhir_test"


class _NoConnectionClient:
    """A Neo4j client stub that fails on any use: building a driver must not touch it."""

    def __init__(self) -> None:
        self.touched: list[str] = []
        # The version guard wraps the pool opener while building; that opens no connection.
        self._pool = SimpleNamespace(opener=None)

    def __getattr__(self, name: str) -> Any:
        self.touched.append(name)
        raise AssertionError(f"the driver used its client while being built: {name}")

    def __repr__(self) -> str:
        return "<no-connection neo4j client>"


def _install_neo4j_client_stub(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, Any, _NoConnectionClient]]:
    """Replace only ``neo4j.AsyncGraphDatabase.driver``; return the constructor calls."""
    seen: list[tuple[str, Any, _NoConnectionClient]] = []

    def _factory(uri: str, *, auth: Any = None, **_config: Any) -> _NoConnectionClient:
        client = _NoConnectionClient()
        seen.append((uri, auth, client))
        return client

    import neo4j

    monkeypatch.setattr(neo4j.AsyncGraphDatabase, "driver", _factory)
    return seen


def _build_neo4j_driver() -> Any:
    return Neo4jBackend(_Neo4jStore()).build_graphiti_driver()


@pytest.fixture
def neo4j_driver(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    _install_neo4j_client_stub(monkeypatch)
    yield _off_loop(_build_neo4j_driver)


def _module(name: str, **attributes: Any) -> types.ModuleType:
    module = types.ModuleType(name)
    for attribute, value in attributes.items():
        setattr(module, attribute, value)
    return module


def _package(name: str) -> types.ModuleType:
    """An empty package module, so its submodules can be faked too."""
    module = types.ModuleType(name)
    setattr(module, "__path__", [])
    return module


def _fallback_falkor_driver_module() -> types.ModuleType:
    """A faithful stand-in for ``graphiti_core.driver.falkordb_driver`` if it cannot import."""
    from graphiti_core.driver.falkordb.fulltext import build_falkor_fulltext_query

    class FalkorDriverSession:
        def __init__(self, graph: Any) -> None:
            self.graph = graph

    class FalkorDriver(GraphDriver):
        provider = GraphProvider.FALKORDB
        default_group_id = "_"

        def __init__(
            self,
            host: str = "localhost",
            port: int = 6379,
            username: str | None = None,
            password: str | None = None,
            falkor_db: Any = None,
            database: str = "default_db",
        ) -> None:
            super().__init__()
            self._database = database
            self.client = falkor_db
            self._search_ops = SearchOperations()
            self._init_task: asyncio.Task[Any] | None = None

        @property
        def search_ops(self) -> SearchOperations:
            return self._search_ops

        def build_fulltext_query(
            self, query: str, group_ids: list[str] | None = None, max_query_length: int = 128
        ) -> str:
            return build_falkor_fulltext_query(query, group_ids, max_query_length)

        def clone(self, database: str) -> Any:
            return self

        def session(self, database: str | None = None) -> Any:
            return FalkorDriverSession(self.client)

    return _module(
        "graphiti_core.driver.falkordb_driver",
        FalkorDriver=FalkorDriver,
        FalkorDriverSession=FalkorDriverSession,
    )


def _install_falkor_client_stubs(
    monkeypatch: pytest.MonkeyPatch, seen: dict[str, Any]
) -> Any:
    """Stub only the embedded server, redis and the falkordb client modules.

    Returns the ``FalkorDriver`` base class to exercise: the real graphiti_core class (the
    falkordb package is not installed here, so only its client modules are faked for the
    import), or a faithful stub module if even that import fails.
    """
    seen["falkordb_installed"] = importlib.util.find_spec("falkordb") is not None

    class _Client:
        socket_file = "falkor.sock"

        def set_retry(self, retry: Any) -> None:
            seen["retry"] = retry

        def execute_command(self, *args: Any) -> None:
            return None

        def save(self) -> bool:
            return True

        def exists(self, *_names: str) -> int:
            return 0

        def client_kill_filter(self, **_kwargs: Any) -> None:
            return None

    class _Database:
        def __init__(self, path: str, **_kwargs: Any) -> None:
            seen["path"] = path
            self.client = _Client()

        def close(self) -> None:
            seen["closed"] = True

    class _AsyncClient:
        def __init__(self, unix_socket_path: str) -> None:
            seen["socket"] = unix_socket_path
            self.connection = SimpleNamespace(set_retry=lambda _retry: None)

    class _Retry:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    class _Backoff:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    falkordb_module = _package("falkordb")
    setattr(falkordb_module, "Graph", type("Graph", (), {}))
    modules = {
        "redis": _package("redis"),
        "redis.asyncio": _package("redis.asyncio"),
        "redis.backoff": _module("redis.backoff", ConstantBackoff=_Backoff, NoBackoff=_Backoff),
        "redis.retry": _module("redis.retry", Retry=_Retry),
        "redis.asyncio.retry": _module("redis.asyncio.retry", Retry=_Retry),
        "redislite": _package("redislite"),
        "redislite.falkordb_client": _module("redislite.falkordb_client", FalkorDB=_Database),
        "falkordb": falkordb_module,
        "falkordb.asyncio": _module("falkordb.asyncio", FalkorDB=_AsyncClient),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    try:
        module = importlib.import_module("graphiti_core.driver.falkordb_driver")
    except Exception:
        module = _fallback_falkor_driver_module()
        monkeypatch.setitem(sys.modules, "graphiti_core.driver.falkordb_driver", module)
        seen["falkor_driver_source"] = "faithful stub module"
    else:
        seen["falkor_driver_source"] = "real graphiti_core FalkorDriver"
    return module.FalkorDriver


def _build_falkor_store(path: Path) -> FalkorLiteRepository:
    return FalkorLiteRepository(path, database="menhir_test", write_log=False)


@dataclass
class _BuiltFalkor:
    store: FalkorLiteRepository
    driver: Any
    base_cls: Any
    seen: dict[str, Any] = field(default_factory=dict)


@pytest.fixture
def falkor_driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_BuiltFalkor]:
    seen: dict[str, Any] = {}
    base_cls = _install_falkor_client_stubs(monkeypatch, seen)
    store = _build_falkor_store(tmp_path / "graph.rdb")
    driver = _off_loop(store.graphiti_driver)
    try:
        yield _BuiltFalkor(store=store, driver=driver, base_cls=base_cls, seen=seen)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Part (a): one MenhirSearchOperations per driver, shared by clone
# ---------------------------------------------------------------------------


def test_neo4j_build_needs_no_running_loop_and_opens_no_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _install_neo4j_client_stub(monkeypatch)
    with pytest.raises(RuntimeError, match="no running event loop"):
        asyncio.get_running_loop()

    driver = _build_neo4j_driver()

    assert isinstance(driver, Neo4jDriver)
    assert type(driver) is not Neo4jDriver  # the local Menhir subclass
    assert driver.provider == GraphProvider.NEO4J
    assert len(seen) == 1
    uri, auth, client = seen[0]
    assert uri == _Neo4jStore.uri
    assert auth == (_Neo4jStore.user, _Neo4jStore.password)
    assert client.touched == []  # no session, no query, no connection


async def test_neo4j_driver_installs_one_lazy_menhir_search_ops_for_its_life(
    neo4j_driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = neo4j_driver
    created = _count_menhir_ops(monkeypatch)
    assert created == []  # lazy: building the driver created none

    ops = driver.search_ops
    assert isinstance(ops, MenhirSearchOperations)
    assert created == [ops]
    assert driver.search_ops is ops
    assert created == [ops]  # every access returns the same instance

    other = _off_loop(_build_neo4j_driver)
    assert other.search_ops is not ops  # one instance per driver

    # The base-class property still holds the stock operations; Menhir's overrides it.
    base_ops = Neo4jDriver.search_ops.fget(driver)
    assert isinstance(base_ops, SearchOperations)
    assert not isinstance(base_ops, MenhirSearchOperations)

    # GraphDriver.clone returns self in this graphiti-core, so a clone searches the same way.
    assert type(driver).clone is GraphDriver.clone
    assert driver.clone("other") is driver
    assert driver.clone("other").search_ops is ops


def test_falkor_driver_installs_one_lazy_menhir_search_ops_for_its_life(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(RuntimeError, match="no running event loop"):
        asyncio.get_running_loop()
    seen: dict[str, Any] = {}
    base_cls = _install_falkor_client_stubs(monkeypatch, seen)
    created = _count_menhir_ops(monkeypatch)
    store = _build_falkor_store(tmp_path / "graph.rdb")
    try:
        driver = store.graphiti_driver()
        assert created == []  # lazy: building the driver created none
        ops = driver.search_ops
        assert isinstance(ops, MenhirSearchOperations)
        assert created == [ops]
        assert driver.search_ops is ops
        assert created == [ops]
        assert store.graphiti_driver() is driver
        assert driver.provider == GraphProvider.FALKORDB
        assert isinstance(driver, base_cls)

        # The base-class property still holds the stock operations; Menhir's overrides it.
        base_ops = base_cls.search_ops.fget(driver)
        assert isinstance(base_ops, SearchOperations)
        assert not isinstance(base_ops, MenhirSearchOperations)

        # SharedGraphDriver.clone returns self, so a clone searches the same way.
        assert driver.clone("other") is driver
        assert driver.clone("other").search_ops is ops
        assert seen["path"].endswith("graph.rdb") and seen["socket"] == "falkor.sock"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. A driver whose installed search_ops override is removed (the stock class)
class _Scripted:
    """An instance-level ``execute_query`` stub for one real driver, dispatching on text."""

    def __init__(
        self,
        *,
        total: int = 3,
        candidates: list[dict[str, Any]] | None = None,
        rows: list[dict[str, Any]] | None = None,
        show: list[dict[str, Any]] | None = None,
        stats: tuple[int, float | None] = (1, 0.9),
        entity_rows: list[dict[str, Any]] | None = None,
        fact_rows: list[dict[str, Any]] | None = None,
    ) -> None:
        self.total = total
        self.candidates = candidates or []
        self.rows = rows or []
        self.show = show or []
        self.stats = stats
        self.entity_rows = entity_rows or []
        self.fact_rows = fact_rows or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, cypher: str, **kwargs: Any) -> tuple[list[Any], None, None]:
        """Answer one statement; ``cypher`` keeps ``query=`` free for a bound parameter."""
        self.calls.append((cypher, kwargs))
        if cypher == SHOW_VECTOR_INDEXES:
            return [_Rec(row) for row in self.show], None, None
        if "AS total" in cypher:
            return [_Rec({"total": self.total})], None, None
        if "$after" in cypher:  # a whole-database statistics page: one short page ends it
            return [_Rec(row) for row in self.candidates], None, None
        if "$needles" in cypher:
            return [_Rec(row) for row in self.candidates], None, None
        if "$ranked_uuids" in cypher:
            return [_Rec(row) for row in self.rows], None, None
        if "count(hit)" in cypher:
            raw, lowest = self.stats
            return [_Rec({"raw": raw, "lowest": lowest})], None, None
        if "db.index.vector.queryNodes" in cypher:
            return [_Rec(row) for row in self.entity_rows], None, None
        if "db.index.vector.queryRelationships" in cypher:
            return [_Rec(row) for row in self.fact_rows], None, None
        if "$search_vector" in cypher and "name_embedding" in cypher:
            return [_Rec(row) for row in self.entity_rows], None, None
        if "$search_vector" in cypher and "fact_embedding" in cypher:
            return [_Rec(row) for row in self.fact_rows], None, None
        raise AssertionError(f"unexpected statement: {cypher}")

    def queries(self) -> list[str]:
        return [query for query, _ in self.calls]

    def params(self) -> list[dict[str, Any]]:
        return [kwargs for _, kwargs in self.calls]


class _BaseOpsTwin:
    """The same real driver with Graphiti's stock ``SearchOperations`` and a recording stub.

    It stands for a driver whose ``search_ops`` override was removed: every attribute but
    ``search_ops`` and ``execute_query`` is the real driver's.
    """

    def __init__(self, driver: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        self._driver = driver
        self.calls = calls
        self.search_ops = SearchOperations()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._driver, name)

    async def execute_query(self, cypher: str, **kwargs: Any) -> tuple[list[Any], None, None]:
        self.calls.append((cypher, kwargs))
        return [], None, None


_KEYWORD_ROWS: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "node": ({"uuid": "u1", "f1": "alpha beta", "f2": "text"}, _entity_row("u1")),
    "edge": ({"uuid": "e1", "f1": "alpha beta", "f2": "text"}, _fact_row("e1")),
    "episode": ({"uuid": "p1", "f1": "alpha beta", "f2": "text"}, _episode_row("p1")),
    "community": ({"uuid": "c1", "f1": "alpha beta"}, _community_row("c1")),
}

_KEYWORD_LANES: dict[str, tuple[str, tuple[str, ...]]] = {
    "node": ("MATCH (n:Entity) WHERE", ("n.name", "n.summary")),
    "edge": ("MATCH ()-[e:RELATES_TO]->() WHERE", ("e.name", "e.fact")),
    "episode": ("MATCH (e:Episodic) WHERE", ("e.source_description", "e.content")),
    "community": ("MATCH (c:Community) WHERE", ("c.name",)),
}



async def _keyword_call(lane: str, driver: Any) -> list[Any]:
    """Call ``graphiti_core.search.search_utils`` publicly, with positional arguments."""
    if lane == "node":
        return await search_utils.node_fulltext_search(
            driver, "alpha beta", SearchFilters(), ["g"], 5
        )
    if lane == "edge":
        return await search_utils.edge_fulltext_search(
            driver, "alpha beta", SearchFilters(), ["g"], 5
        )
    if lane == "episode":
        return await search_utils.episode_fulltext_search(driver, "alpha beta", ["g"], 5)
    return await search_utils.community_fulltext_search(driver, "alpha beta", ["g"], 5)


def _is_statistics_statement(query: str, params: dict[str, Any]) -> bool:
    """The whole-database count or a statistics page: both read without a tenant scope."""
    return "$after" in query or ("AS total" in query and "tenant_namespaces" not in params)


def _search_statements(calls: list[tuple[str, dict[str, Any]]]) -> list[tuple[str, dict[str, Any]]]:
    """The search's own statements: the statistics reads taken out."""
    return [call for call in calls if not _is_statistics_statement(*call)]


def _menhir_keyword_evidence(calls: list[tuple[str, dict[str, Any]]]) -> bool:
    """Menhir's two scoped keyword steps (the count runs only with a step sink), and none of
    Graphiti's fulltext index statements."""
    own = _search_statements(calls)
    if len(own) != 2:
        return False
    candidates, rows = (query for query, _ in own)
    return (
        "$needles" in candidates
        and "$ranked_uuids" in rows
        and all(marker not in query for query in (candidates, rows)
                for marker in _STOCK_FULLTEXT_MARKERS)
    )


async def _assert_keyword_lane(driver: Any, lane: str) -> None:
    candidate, row = _KEYWORD_ROWS[lane]
    scripted = _Scripted(candidates=[candidate], rows=[row])
    driver.execute_query = scripted

    found = await _keyword_call(lane, driver)

    assert [item.uuid for item in found] == [candidate["uuid"]]
    prefix, markers = _KEYWORD_LANES[lane]
    own = _search_statements(scripted.calls)
    statistics = [call for call in scripted.calls if call not in own]
    candidates_query, rows_query = (query for query, _ in own)
    assert candidates_query.startswith(prefix)
    assert "$needles" in candidates_query and "$ranked_uuids" in rows_query
    for marker in markers:
        assert marker in candidates_query
    for query in scripted.queries():
        for stock_marker in _STOCK_FULLTEXT_MARKERS:
            assert stock_marker not in query
    assert all(params["tenant_namespaces"] == ["g"] for _, params in own)
    # Every lane reads its whole-database statistics first (the count, then pages), unscoped.
    assert scripted.calls[: len(statistics)] == statistics
    assert statistics[0][0].startswith(prefix.removesuffix(" WHERE"))
    assert "AS total" in statistics[0][0]
    assert all("tenant_namespaces" not in params for _, params in statistics)
    assert _menhir_keyword_evidence(scripted.calls)

    # With the search_ops override removed, Graphiti's stock operations send one fulltext
    # query and none of the Menhir evidence: the assertions above would fail.
    twin_calls: list[tuple[str, dict[str, Any]]] = []
    await _keyword_call(lane, _BaseOpsTwin(driver, twin_calls))
    assert len(twin_calls) == 1
    assert "AS total" not in twin_calls[0][0]
    assert not _menhir_keyword_evidence(twin_calls)
    assert any(stock_marker in twin_calls[0][0] for stock_marker in _STOCK_FULLTEXT_MARKERS)


@pytest.mark.parametrize("lane", sorted(_KEYWORD_LANES))
async def test_neo4j_keyword_lane_runs_menhir_ops(lane: str, neo4j_driver: Any) -> None:
    await _assert_keyword_lane(neo4j_driver, lane)


@pytest.mark.parametrize("lane", sorted(_KEYWORD_LANES))
async def test_falkor_keyword_lane_runs_menhir_ops(lane: str, falkor_driver: _BuiltFalkor) -> None:
    await _assert_keyword_lane(falkor_driver.driver, lane)


_VECTOR_SPECS: dict[str, VectorIndexSpec] = {
    "node": ENTITY_NAME_EMBEDDING,
    "edge": RELATES_TO_FACT_EMBEDDING,
}
_VECTOR_LANES: dict[str, str] = {"node": "vector_entity", "edge": "vector_fact"}
_VECTOR_QUERY_MARKERS: dict[str, str] = {
    "node": "db.index.vector.queryNodes",
    "edge": "db.index.vector.queryRelationships",
}


async def _similarity_call(
    lane: str, driver: Any, vector: list[float] = _VEC, limit: int = 5, min_score: float = 0.5
) -> list[Any]:
    """Call ``graphiti_core.search.search_utils`` publicly, with positional arguments."""
    if lane == "node":
        return await search_utils.node_similarity_search(
            driver, vector, SearchFilters(), ["g"], limit, min_score
        )
    return await search_utils.edge_similarity_search(
        driver, vector, SearchFilters(), ["g"], limit, min_score
    )


def _vector_result_row(lane: str) -> dict[str, Any]:
    if lane == "node":
        return {**_entity_row("n1", name="Alice"), "score": 0.9}
    return {**_fact_row("e1"), "score": 0.9}


def _ranked_vector_field(lane: str) -> str:
    return "Alice" if lane == "node" else "a"


@pytest.mark.parametrize("lane", sorted(_VECTOR_SPECS))
async def test_neo4j_similarity_lane_consults_the_catalog_and_emits_a_record(
    lane: str, neo4j_driver: Any, records: list[SearchStepRecord]
) -> None:
    driver = neo4j_driver
    spec = _VECTOR_SPECS[lane]
    custom_name = f"menhir_custom_{lane}_index"
    result_row = _vector_result_row(lane)
    scripted = _Scripted(
        show=[_show_row(spec, name=custom_name)],
        stats=(1, 0.9),
        entity_rows=[result_row] if lane == "node" else [],
        fact_rows=[] if lane == "node" else [result_row],
    )
    driver.execute_query = scripted

    found = await _similarity_call(lane, driver)

    assert [item.uuid for item in found] == [result_row["uuid"]]
    assert [record.lane for record in records] == [_VECTOR_LANES[lane]]
    assert records[0].results[0][0] == result_row["uuid"]
    assert records[0].results[0][1] == ranked_text_sha256(_ranked_vector_field(lane))

    # _usable consulted the Neo4j catalog: one SHOW, then the index name it reported.
    assert scripted.queries()[0] == SHOW_VECTOR_INDEXES
    assert scripted.queries().count(SHOW_VECTOR_INDEXES) == 1
    index_calls = [
        (query, params)
        for query, params in scripted.calls
        if _VECTOR_QUERY_MARKERS[lane] in query and "count(hit)" not in query
    ]
    assert len(index_calls) == 1
    assert index_calls[0][1]["index_name"] == custom_name
    assert index_calls[0][1]["search_vector"] == _VEC
    assert index_calls[0][1]["min_score"] == 0.5 and index_calls[0][1]["limit"] == 5
    assert index_calls[0][1]["group_ids"] == ["g"]

    # With the search_ops override removed there is no SHOW and no step record.
    before = len(records)
    twin_calls: list[tuple[str, dict[str, Any]]] = []
    await _similarity_call(lane, _BaseOpsTwin(driver, twin_calls))
    assert len(records) == before
    assert len(twin_calls) == 1
    assert twin_calls[0][0] != SHOW_VECTOR_INDEXES
    assert "db.index.vector" not in twin_calls[0][0]


async def test_neo4j_similarity_scans_when_the_catalog_says_the_index_is_offline(
    neo4j_driver: Any, records: list[SearchStepRecord]
) -> None:
    driver = neo4j_driver
    result_row = _vector_result_row("node")
    scripted = _Scripted(
        show=[_show_row(ENTITY_NAME_EMBEDDING, state="OFFLINE")],
        entity_rows=[result_row],
    )
    driver.execute_query = scripted

    found = await _similarity_call("node", driver)

    assert [item.uuid for item in found] == ["n1"]
    assert [record.lane for record in records] == ["vector_entity"]
    # _usable was consulted and its answer (offline) forced the stock scan inside Menhir's
    # method: the step record still proves Menhir ran.
    assert scripted.queries().count(SHOW_VECTOR_INDEXES) == 1
    scan_query = scripted.queries()[1]
    assert "vector.similarity.cosine" in scan_query
    assert "db.index.vector" not in scan_query


@pytest.mark.parametrize("lane", sorted(_VECTOR_SPECS))
async def test_falkor_similarity_lane_runs_menhir_and_records_the_scan(
    lane: str, falkor_driver: _BuiltFalkor, records: list[SearchStepRecord]
) -> None:
    driver = falkor_driver.driver
    result_row = _vector_result_row(lane)
    scripted = _Scripted(
        entity_rows=[result_row] if lane == "node" else [],
        fact_rows=[] if lane == "node" else [result_row],
    )
    driver.execute_query = scripted

    found = await _similarity_call(lane, driver)

    assert [item.uuid for item in found] == [result_row["uuid"]]
    assert [record.lane for record in records] == [_VECTOR_LANES[lane]]
    assert records[0].results[0][0] == result_row["uuid"]
    assert records[0].results[0][1] == ranked_text_sha256(_ranked_vector_field(lane))

    # FalkorDB has no Neo4j vector-index catalog: no SHOW, and the stock cosine scan runs
    # inside Menhir's method, which records the step.
    assert all(query != SHOW_VECTOR_INDEXES for query in scripted.queries())
    assert len(scripted.calls) == 1
    scan_query = scripted.queries()[0]
    assert "vec.cosineDistance" in scan_query
    assert "db.index.vector" not in scan_query
    field = "name_embedding" if lane == "node" else "fact_embedding"
    assert field in scan_query

    # With the search_ops override removed, the stock class emits no record: the record
    # assertion above would fail.
    before = len(records)
    twin_calls: list[tuple[str, dict[str, Any]]] = []
    await _similarity_call(lane, _BaseOpsTwin(driver, twin_calls))
    assert len(records) == before
    assert len(twin_calls) == 1


# ---------------------------------------------------------------------------
# 5. Part (c): one SHOW VECTOR INDEXES fills the driver's shared catalog
# ---------------------------------------------------------------------------


async def test_neo4j_show_vector_indexes_runs_once_for_the_driver(
    neo4j_driver: Any, records: list[SearchStepRecord]
) -> None:
    driver = neo4j_driver
    scripted = _Scripted(
        show=[
            _show_row(ENTITY_NAME_EMBEDDING, name="shared_entity_index"),
            _show_row(RELATES_TO_FACT_EMBEDDING, name="shared_fact_index"),
        ],
        stats=(1, 0.9),
        entity_rows=[_vector_result_row("node")],
        fact_rows=[_vector_result_row("edge")],
    )
    driver.execute_query = scripted

    nodes_found = await _similarity_call("node", driver)
    edges_found = await _similarity_call("edge", driver)

    assert [node.uuid for node in nodes_found] == ["n1"]
    assert [edge.uuid for edge in edges_found] == ["e1"]
    assert [record.lane for record in records] == ["vector_entity", "vector_fact"]

    # The second search read the catalog the first one loaded: one SHOW for both.
    assert scripted.queries()[0] == SHOW_VECTOR_INDEXES
    assert scripted.queries().count(SHOW_VECTOR_INDEXES) == 1
    node_index_calls = [
        params
        for query, params in scripted.calls
        if "db.index.vector.queryNodes" in query and "count(hit)" not in query
    ]
    edge_index_calls = [
        params
        for query, params in scripted.calls
        if "db.index.vector.queryRelationships" in query and "count(hit)" not in query
    ]
    assert [params["index_name"] for params in node_index_calls] == ["shared_entity_index"]
    assert [params["index_name"] for params in edge_index_calls] == ["shared_fact_index"]
