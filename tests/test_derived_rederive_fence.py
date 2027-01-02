"""Offline tests for the erasure fence on the derived re-derive job.

The online twin is ``tests/test_rederive_fence_online.py`` (real Neo4j and FalkorDBLite). These
pin the same contract offline, against a fake adapter (job behaviour) and a scripted fake store
(Cypher text and dialect):

* a fenced item reaches neither the LLM nor the embedder, is never rewritten, deleted or blanked,
  and its repair is deferred, left pending and counted as ``'fenced'`` with no attempt spent and
  no failure recorded;
* a ``CopyFenced`` apply is deferred, not failed;
* the repair's ``namespace`` reaches the load as a keyword and the loaded ``fence_key``/``epoch``
  reach the apply as ``fence_key``/``read_epoch``;
* the load keeps the ErasureMarker / fence predicates on both engines, and every apply branch runs
  under G-copy (``execute_copy_fenced``).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.publish_fence import COPY_RECHECK_CYPHER, CopyFenced
from menhir.services.derived_rederive import run_derived_rederive
from menhir.services.scheduler_protocols import JOB_FAILED_KEY
from tests.test_derived_rederive_unit import FakeAdapter

NAMESPACE = "ns-a"
FENCE_KEY = "ns-a"
EPOCH = 4


# --------------------------------------------------------------------------- fake graph
class Adapter(FakeAdapter):
    """FakeAdapter plus the fence-era queries: deferral, the embed-pending lister, and a record of
    every load call. ``namespace`` is keyword-only, so a caller that passes it positionally fails
    here instead of silently loading an unscoped item."""

    def __init__(self, items, repairs, **kw):
        super().__init__(items, repairs, **kw)
        self.loaded: list[tuple[str, str, str | None]] = []
        self.deferred: list[str] = []
        self.failures: list[str] = []
        self.embed_failures: list[str] = []

    def load_derived_rederive_item(self, kind, uuid, *, namespace=None):
        self.loaded.append((kind, uuid, namespace))
        return self.items.get((kind, uuid))

    def defer_derived_rederive(self, repair_key):
        self.deferred.append(repair_key)
        return True

    def list_embed_pending_derived_rederive(self, limit):
        return [r for r in self.repairs.values() if r["status"] == "embed_pending"][:limit]

    def record_derived_rederive_failure(self, repair_key, error_class, max_attempts):
        self.failures.append(repair_key)
        return super().record_derived_rederive_failure(repair_key, error_class, max_attempts)

    def record_derived_rederive_embed_failure(self, repair_key, error_class, max_attempts):
        self.embed_failures.append(repair_key)
        r = self.repairs[repair_key]
        r["embed_attempts"] = r.get("embed_attempts", 0) + 1
        if r["embed_attempts"] >= max_attempts:
            r["status"] = "embed_failed"
        return r["status"]


class FencedApplyAdapter(Adapter):
    """The apply always refuses: an erase touched the namespace between load and apply."""

    def apply_derived_rederive(self, **kw):
        self.applied.append(kw)
        raise CopyFenced("epoch_moved")


class SpyLLM:
    """Records every rederive call; a fenced item must produce none."""

    def __init__(self, verdict=("supported", "rewritten fact")):
        self.verdict = verdict
        self.calls: list[dict[str, Any]] = []

    async def rederive_from_sources(self, **kw):
        self.calls.append(kw)
        return self.verdict


class SpyEmbedder:
    """Records every embed call; a fenced item must produce none."""

    def __init__(self, vector=(0.5, 0.25)):
        self.vector = list(vector)
        self.calls: list[str] = []

    async def embed_query(self, text):
        self.calls.append(text)
        return self.vector


def _item(
    sources=("surviving source",),
    *,
    fenced=False,
    pending=True,
    fence_key=FENCE_KEY,
    epoch=EPOCH,
):
    """A loaded item. ``fenced`` is what the real load reports while an erase seals the item's
    namespace or one of its cited episodes: ``sources`` is then empty by construction."""
    return {
        "pending": pending, "flagged_at": "2026-11-09T00:00:00Z", "episodes": ["e1"],
        "text": "old fact", "name": "Thing", "sources": list(sources),
        "fence_key": fence_key, "epoch": epoch, "fenced": fenced,
    }


def _repair(kind="fact"):
    return {"repair_key": "k1", "item_kind": kind, "item_uuid": "u1", "namespace": NAMESPACE}


def _run(adapter, llm, **kw):
    return asyncio.run(run_derived_rederive(adapter, llm, **kw))


# --------------------------------------------------------------------------- fenced at load
def test_fenced_item_reaches_no_llm_and_no_apply():
    """A sealed source set (``fenced`` with empty ``sources``) means 'being erased', not
    'unsupported': the job defers the still-pending repair without spending an attempt."""
    adapter = Adapter({("fact", "u1"): _item(fenced=True, sources=())}, [_repair()])
    llm = SpyLLM()

    result = _run(adapter, llm)

    assert result["processed"] == 1
    assert result["fenced"] == 1
    assert result["rewritten"] == 0 and result["deleted"] == 0 and result["errors"] == 0
    assert llm.calls == []  # no source text -- and no sealed text -- reached the LLM
    assert adapter.applied == []  # nothing was rewritten and nothing was deleted
    assert adapter.deferred == ["k1"]  # moved behind the queue, not dropped
    assert adapter.repairs["k1"]["status"] == "pending"  # left pending, no attempt spent
    assert adapter.repairs["k1"]["attempts"] == 0
    assert adapter.failures == []


def test_fully_fenced_fact_is_not_deleted():
    """Every cited episode sealed: empty sources must not delete the edge (the pre-fence
    behaviour), even though a clean load would have returned 'unsupported'."""
    adapter = Adapter({("fact", "u1"): _item(fenced=True, sources=())}, [_repair()])
    llm = SpyLLM(verdict=("unsupported", None))

    result = _run(adapter, llm)

    assert result["fenced"] == 1 and result["deleted"] == 0
    assert llm.calls == []
    assert not any(kw.get("delete") for kw in adapter.applied)
    assert adapter.applied == []
    assert adapter.repairs["k1"]["status"] == "pending"


def test_fully_fenced_entity_summary_is_not_blanked():
    """Same rule for an entity: an erase in flight must not blank its summary."""
    adapter = Adapter({("entity", "u1"): _item(fenced=True, sources=())}, [_repair("entity")])
    llm = SpyLLM(verdict=("supported", ""))

    result = _run(adapter, llm)

    assert result["fenced"] == 1 and result["rewritten"] == 0
    assert llm.calls == []
    assert adapter.applied == []  # no new_text='' blanking write ever ran
    assert adapter.repairs["k1"]["status"] == "pending"


# --------------------------------------------------------------------------- fenced at apply
def test_copy_fenced_apply_is_deferred_and_not_failed():
    """An erase touched the namespace between load and apply: nothing was written, the repair stays
    pending with no attempt spent, and no failure is recorded (a fence is not an error)."""
    adapter = FencedApplyAdapter({("fact", "u1"): _item()}, [_repair()])
    llm = SpyLLM()

    result = _run(adapter, llm)

    assert len(llm.calls) == 1  # the load was clean, so the LLM was asked: the race window
    assert result["fenced"] == 1
    assert result["errors"] == 0 and result["failed"] == 0
    assert JOB_FAILED_KEY not in result
    assert adapter.failures == []  # record_derived_rederive_failure never ran
    assert adapter.deferred == ["k1"]
    assert adapter.repairs["k1"]["status"] == "pending"
    assert adapter.repairs["k1"]["attempts"] == 0


# --------------------------------------------------------------------------- fence plumbing
def test_repair_namespace_reaches_load_and_fence_reaches_apply():
    """The repair's namespace is passed to the load as a keyword (the Adapter's parameter is
    keyword-only), and the loaded fence key and epoch are handed back to the apply."""
    adapter = Adapter({("fact", "u1"): _item(fence_key=FENCE_KEY, epoch=EPOCH)}, [_repair()])
    llm = SpyLLM()

    result = _run(adapter, llm)

    assert result["rewritten"] == 1
    assert adapter.loaded == [("fact", "u1", NAMESPACE)]
    call = adapter.applied[0]
    assert call["namespace"] == NAMESPACE
    assert call["fence_key"] == FENCE_KEY
    assert call["read_epoch"] == EPOCH


# --------------------------------------------------------------------------- embed-pending path
def test_embed_pending_fenced_item_is_deferred_without_embedding():
    """A rewritten fact waiting for its vector, fenced again by a newer erase: the embedder is
    never called, the repair stays 'embed_pending' and is deferred, counted as fenced."""
    adapter = Adapter({("fact", "u1"): _item(fenced=True, sources=(), pending=False)}, [_repair()])
    adapter.repairs["k1"]["status"] = "embed_pending"
    embedder = SpyEmbedder()

    result = _run(adapter, SpyLLM(), embedder=embedder)

    assert result["fenced"] == 1
    assert result["reembedded"] == 0 and result["obsolete"] == 0
    assert embedder.calls == []
    assert adapter.applied == []
    assert adapter.deferred == ["k1"]
    assert adapter.repairs["k1"]["status"] == "embed_pending"
    assert adapter.embed_failures == []


def test_embed_pending_path_passes_the_lister_row_namespace_to_load():
    """The re-embed stays inside the repair's namespace: the lister row's namespace is what the
    load is called with, and the apply re-embeds under the same fence."""
    adapter = Adapter({("fact", "u1"): _item(pending=False)}, [_repair()])
    adapter.repairs["k1"]["status"] = "embed_pending"
    embedder = SpyEmbedder()

    result = _run(adapter, SpyLLM(), embedder=embedder)

    assert result["reembedded"] == 1
    assert adapter.loaded == [("fact", "u1", NAMESPACE)]
    call = adapter.applied[0]
    assert call["reembed"] is True
    assert call["namespace"] == NAMESPACE
    assert call["fence_key"] == FENCE_KEY and call["read_epoch"] == EPOCH


# --------------------------------------------------------------------------- load Cypher
class _ScriptedNeo4j:
    """Records every statement and replays one scripted row list per ``execute`` call."""

    cypher_engine = "neo4j"

    def __init__(self, script: list[list[dict[str, Any]]]) -> None:
        self._script = list(script)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any):
        self.calls.append((query, dict(params or {})))
        return self._script.pop(0) if self._script else []


class _ScriptedFalkor(_ScriptedNeo4j):
    """The same store under the FalkorDB dialect (the ``native=True`` statements)."""

    cypher_engine = "falkor"


def _item_row(**kw: Any) -> dict[str, Any]:
    """The item statement's row: a flagged fact edge citing one episode, in ``ns-a``."""
    return {
        "pending": True, "flagged_at": "2026-01-01T00:00:00Z", "episodes": ["ep-1"],
        "text": "old fact", "name": "A RELATES_TO B", "fence_key": FENCE_KEY, **kw,
    }


def _load(store: Any, namespace: str | None = NAMESPACE, native: bool = False) -> Any:
    return MemoryQueryRepository(store)._load_derived_rederive_item_impl(
        "fact", "e1", namespace, native=native
    )


def test_load_content_query_keeps_the_marker_predicate_on_neo4j():
    """Neo4j dialect: the item match is namespace-scoped and the content statement still refuses a
    marked (or erased, or in-flight-sealed) cited episode instead of returning its text."""
    store = _ScriptedNeo4j([
        [_item_row()],
        [{"epoch": EPOCH, "erasing_ops": 0}],
        [{"uuid": "ep-1", "blocked": False, "content": "surviving source"}],
        [],  # no blocked source
        [_item_row()],  # the item itself is unchanged
    ])

    item = _load(store)

    assert item is not None
    assert item["fenced"] is False and item["sources"] == ["surviving source"]
    assert item["fence_key"] == FENCE_KEY and item["epoch"] == EPOCH
    item_query, item_params = store.calls[0]
    content_query, content_params = store.calls[2]
    assert "tenant_namespaces" in item_query
    assert item_params["tenant_namespaces"] == [NAMESPACE]
    assert "ErasureMarker" in content_query
    assert "NOT EXISTS" in content_query  # the Neo4j marker predicate
    assert "erasing_ops" in content_query  # an erase in flight on the fence
    assert "erased_at" in content_query and "deleted_by_user" in content_query
    assert "tenant_namespaces" in content_query  # cited episodes stay in the item's silo
    assert content_params["tenant_namespaces"] == [NAMESPACE]


def test_load_content_query_keeps_the_marker_predicate_on_falkor():
    """FalkorDB dialect (``native=True``): the marker lookup is an OPTIONAL MATCH projection (no
    ``EXISTS {}``), and the erased/tombstone predicates and the namespace scope are all still
    there."""
    store = _ScriptedFalkor([
        [_item_row()],
        [{"epoch": EPOCH, "erasing_ops": 0}],
        [{"uuid": "ep-1", "blocked": False, "content": "surviving source"}],
        [],  # no blocked source
        [_item_row()],  # the item itself is unchanged
    ])

    item = _load(store, native=True)

    assert item is not None and item["fenced"] is False
    content_query, content_params = store.calls[2]
    assert "OPTIONAL MATCH (_em:ErasureMarker" in content_query
    assert "erasing_ops" in content_query
    assert "erased_at" in content_query and "deleted_by_user" in content_query
    assert "tenant_namespaces" in content_query
    assert content_params["tenant_namespaces"] == [NAMESPACE]
    assert store.calls[0][1]["tenant_namespaces"] == [NAMESPACE]


def test_a_blocked_source_row_fences_the_item_with_no_sources():
    """A cited episode that the content statement reports as blocked fences the whole item: no
    source text is returned, so the job cannot rewrite or delete on top of the erase."""
    store = _ScriptedNeo4j([
        [_item_row()],
        [{"epoch": EPOCH, "erasing_ops": 0}],
        [{"uuid": "ep-1", "blocked": True, "content": None}],
    ])

    item = _load(store)

    assert item is not None
    assert item["fenced"] is True
    assert item["sources"] == []


def test_an_erase_in_flight_on_the_fence_skips_the_content_query():
    """``erasing_ops`` > 0: the item is fenced before any content statement runs, so no cited
    episode's text is even read while the erase holds the namespace."""
    store = _ScriptedNeo4j([
        [_item_row()],
        [{"epoch": EPOCH, "erasing_ops": 1}],
    ])

    item = _load(store)

    assert item is not None
    assert item["fenced"] is True and item["sources"] == []
    assert len(store.calls) == 2  # item + fence only: the content statement never ran


@pytest.mark.parametrize("second_read", [[], [_item_row(text="redacted")]], ids=["gone", "changed"])
@pytest.mark.parametrize("store_type", [_ScriptedNeo4j, _ScriptedFalkor])
def test_an_item_changed_since_the_epoch_read_is_fenced(store_type, second_read):
    """An erase that ran between the item read and the epoch read left older text in the first row."""
    store = store_type([
        [_item_row()],
        [{"epoch": EPOCH, "erasing_ops": 0}],
        [{"uuid": "ep-1", "blocked": False, "content": "surviving source"}],
        [],
        second_read,
    ])

    item = _load(store, native=store_type is _ScriptedFalkor)

    assert item is not None
    assert item["fenced"] is True
    assert item["sources"] == [] and item["source_times"] == []


def test_an_unscoped_load_passes_tenant_namespaces_none():
    """Without a namespace the item match stays unscoped: the parameter is None, not a list."""
    store = _ScriptedNeo4j([
        [_item_row()],
        [{"epoch": EPOCH, "erasing_ops": 0}],
        [{"uuid": "ep-1", "blocked": False, "content": "surviving source"}],
        [],  # no blocked source
        [_item_row()],  # the item itself is unchanged
    ])

    item = _load(store, namespace=None)

    assert item is not None
    assert store.calls[0][1]["tenant_namespaces"] is None


# --------------------------------------------------------------------------- apply under G-copy
class _FencedNeo4j(_ScriptedNeo4j):
    """A store whose ``execute_write`` runs ``work`` against itself as the transaction, so the
    fence's lock and recheck statements and the writer's own statement are all recorded in order."""

    def execute_write(self, work: Any) -> Any:
        return work(self)


_BASE_APPLY: dict[str, Any] = {
    "repair_key": "k1", "item_uuid": "e1", "flagged_at": "2026-01-01T00:00:00Z",
    "episodes": ["ep-1"], "namespace": NAMESPACE, "fence_key": FENCE_KEY, "read_epoch": EPOCH,
}

#: (name, extra apply kwargs, a fragment only that branch's write statement contains)
_BRANCHES = [
    ("fact rewrite", {"item_kind": "fact", "new_text": "new fact", "embedding": [0.1, 0.2]},
     "SET r.fact = $new_text"),
    ("fact delete", {"item_kind": "fact", "new_text": None, "delete": True}, "DELETE r"),
    ("entity summary", {"item_kind": "entity", "new_text": "new summary"},
     "SET e.summary = $new_text"),
    ("reembed", {"item_kind": "fact", "new_text": "new fact", "embedding": [0.1, 0.2],
                 "reembed": True}, "SET r.fact_embedding = $embedding"),
]


@pytest.mark.parametrize("name,extra,fragment", _BRANCHES, ids=[b[0] for b in _BRANCHES])
def test_every_apply_branch_runs_under_the_copy_fence(name: str, extra: dict, fragment: str):
    """The recheck statement runs inside the apply's transaction, before the branch's write, with
    the loaded fence key and the source uuids the caller read."""
    # S1 W4: an entity apply first reads the Entity's own fence key (key_from_uuid) and verifies it
    # against the loaded key; that lookup is not part of the fence sequence asserted below.
    lead = [[{"fence_key": FENCE_KEY}]] if extra["item_kind"] == "entity" else []
    store = _FencedNeo4j(lead + [
        [],  # the fence lock
        [{"epoch": EPOCH, "erasing_ops": 0, "marked": []}],  # COPY_RECHECK_CYPHER
        [{"c": 1}],  # the branch's write
    ])
    repo = MemoryQueryRepository(store)

    applied = repo.apply_derived_rederive(**_BASE_APPLY, **extra)

    assert applied is True
    store.calls = store.calls[len(lead):]
    queries = [query for query, _ in store.calls]
    assert len(queries) == 3
    assert "EvidenceNamespaceFence" in queries[0]  # the fence lock precedes the recheck
    assert queries[1] == COPY_RECHECK_CYPHER
    assert store.calls[1][1] == {"namespace_key": FENCE_KEY, "sources": ["ep-1"]}
    assert fragment in queries[2]
    assert store.calls[2][1]["tenant_namespaces"] == [NAMESPACE]


@pytest.mark.parametrize(
    "embedding,reembed,rhs",
    [
        ([1.0, 0.0], False, "vecf32($embedding)"),
        ([1.0, 0.0], True, "vecf32($embedding)"),
        (None, False, "$embedding"),
    ],
    ids=["rewrite", "embed-retry", "missing-embedding"],
)
def test_falkor_fact_apply_writes_native_vector(
    tmp_path, monkeypatch, embedding: list[float] | None, reembed: bool, rhs: str
) -> None:
    from menhir.infrastructure.falkor import FalkorLiteRepository

    store = FalkorLiteRepository(tmp_path / "unused.rdb")
    script = _ScriptedFalkor([[{"epoch": EPOCH, "erasing_ops": 0, "marked": []}], [{"c": 1}]])
    monkeypatch.setattr(store, "execute", script.execute)

    assert MemoryQueryRepository(store).apply_derived_rederive(
        **_BASE_APPLY, item_kind="fact", new_text="rewritten fact", embedding=embedding,
        embedding_missing=embedding is None, reembed=reembed,
    )
    recheck, write = script.calls
    assert recheck[1] == {"namespace_key": FENCE_KEY, "sources": ["ep-1"]}
    assert f"r.fact_embedding = {rhs}," in write[0]
    assert write[1]["embedding"] == embedding


def test_fact_apply_without_a_fence_key_fences_its_own_namespace_not_default():
    """A caller that passes no ``fence_key`` gets the edge's own key resolved (namespace-scoped
    match) before the copy fence, so the recheck runs on that namespace and never on 'default'."""
    store = _FencedNeo4j([
        [{"fence_key": "ns-other"}],  # the edge's fence key
        [],  # the fence lock
        [{"epoch": 0, "erasing_ops": 0, "marked": []}],  # COPY_RECHECK_CYPHER
        [{"c": 1}],  # the write
    ])
    base = {**{k: v for k, v in _BASE_APPLY.items() if k != "fence_key"}, "read_epoch": 0}

    applied = MemoryQueryRepository(store).apply_derived_rederive(
        **base, item_kind="fact", new_text="new fact", embedding=[0.1]
    )

    assert applied is True
    assert "fence_key" in store.calls[0][0] and "tenant_namespaces" in store.calls[0][0]
    assert store.calls[0][1]["tenant_namespaces"] == [NAMESPACE]
    assert store.calls[2][0] == COPY_RECHECK_CYPHER
    assert store.calls[2][1]["namespace_key"] == "ns-other"


def test_fact_apply_without_a_fence_key_and_no_edge_writes_nothing():
    store = _FencedNeo4j([[]])
    base = {**{k: v for k, v in _BASE_APPLY.items() if k != "fence_key"}, "read_epoch": 0}

    applied = MemoryQueryRepository(store).apply_derived_rederive(
        **base, item_kind="fact", new_text="new fact", embedding=[0.1]
    )

    assert applied is False
    assert len(store.calls) == 1  # only the key lookup


@pytest.mark.parametrize("row,reason", [
    ({"epoch": EPOCH + 1, "erasing_ops": 0, "marked": []}, "epoch_moved"),
    ({"epoch": EPOCH, "erasing_ops": 2, "marked": []}, "erasing_ops"),
    ({"epoch": EPOCH, "erasing_ops": 0, "marked": ["ep-1"]}, "source_marked"),
], ids=["epoch_moved", "erasing_ops", "source_marked"])
@pytest.mark.parametrize("name,extra,fragment", _BRANCHES)
def test_a_fenced_recheck_refuses_every_branch_before_any_write(
    name: str, extra: dict, fragment: str, row: dict, reason: str
):
    """An erase that moved the epoch, is in flight, or marked a cited source refuses the copy:
    ``CopyFenced`` is raised and no write statement is executed."""
    lead = [[{"fence_key": FENCE_KEY}]] if extra["item_kind"] == "entity" else []
    store = _FencedNeo4j(lead + [[], [row]])
    repo = MemoryQueryRepository(store)

    with pytest.raises(CopyFenced) as excinfo:
        repo.apply_derived_rederive(**_BASE_APPLY, **extra)

    store.calls = store.calls[len(lead):]
    assert excinfo.value.reason == reason
    assert len(store.calls) == 2  # lock + recheck only
    assert not any(fragment in query for query, _ in store.calls)
