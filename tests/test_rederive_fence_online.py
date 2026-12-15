"""The erasure fence on the derived re-derive job (online, both engines).

While an erase holds or has sealed a namespace, a flagged fact's re-derive must neither leak the
sealed text to the LLM nor write a rewrite/deletion on top of the erase: ``load_derived_rederive_item``
returns ``fence_key``/``epoch``/``fenced`` with empty ``sources`` when fenced, ``apply_derived_rederive``
runs under G-copy (``execute_copy_fenced``), and ``run_derived_rederive`` counts ``'fenced'``, defers
and leaves the repair pending with no attempt spent.

Seeds the flagged fact and its repair node directly (Graphiti shape, no LLM -- as
tests/test_erasure_rederive_online.py and tests/test_derived_rederive_1005_live.py do) and seals
through the real erase-side primitives (``seal_memory`` / ``seal_namespace``, as
tests/test_erasure_copy_fence_online.py does). Parametrized over Neo4j and FalkorDBLite like
tests/infrastructure/test_graph_erasure_parity.py.
"""

from __future__ import annotations

import asyncio
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.erasure_fence import release_memory, seal_memory, seal_namespace
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.services.derived_rederive import run_derived_rederive

SECRET = "The fenced rederive probe's favourite colour is teal-7331"
LIVE_TEXT = "A surviving memory says the probe likes green-1147"
FOREIGN_TEXT = "A foreign-silo memory says the probe likes amber-8803"
FACT_TEXT = "fact text that must not move while the fence holds"
# An ISO string, not datetime(): one seed must run on both engines (Falkor has no datetime()),
# and the load/apply CAS compare toString(rederive_flagged_at), which is spelling-stable.
FLAGGED_AT = "2026-01-01T00:00:00Z"

_VERDICTS = {"fact": ("supported", "rewritten fact")}


@pytest.fixture(params=["neo4j", "falkor"])
def erasure_repo(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[Neo4jRepository | FalkorLiteRepository]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        repo = FalkorLiteRepository(tmp_path / "rederive-fence.rdb")
        try:
            yield repo
        finally:
            repo.close()


# ------------------------------------------------------------------ helpers
def _ids(tag: str) -> dict[str, str]:
    return {
        "tag": tag,
        "ns": f"{tag}-ns",
        "e1": f"{tag}-e1",
        "e2": f"{tag}-e2",
        "entity": f"{tag}-entity",
        "entity2": f"{tag}-entity2",
        "edge": f"{tag}-edge",
    }


def _episode(repo: Any, tag: str, episode_uuid: str, namespace: str, content: str) -> None:
    repo.execute(
        "CREATE (:Episodic {uuid:$u, group_id:$ns, content:$c, test_tag:$tag})",
        {"u": episode_uuid, "ns": namespace, "c": content, "tag": tag},
    )


def _flagged_fact(
    repo: Any,
    tag: str,
    ids: dict[str, str],
    *,
    episodes: list[str],
    repair_namespace: str | None = None,
    fact: str = FACT_TEXT,
) -> dict[str, str]:
    """A flagged fact edge over `episodes` plus its pending DerivedRederiveRepair node.

    The edge and the repair carry the item's namespace (``ids['ns']``); ``repair_namespace``
    overrides only the repair's claim, for the obsolete test.
    """
    repair_ns = repair_namespace or ids["ns"]
    key = f"{tag}\x1f{ids['edge']}"
    repo.execute(
        """
        CREATE (a:Entity {uuid:$entity, name:'fenced rederive probe', group_id:$ns,
                          test_tag:$tag})
        CREATE (b:Entity {uuid:$entity2, name:'teal-7331', group_id:$ns, test_tag:$tag})
        CREATE (a)-[:RELATES_TO {uuid:$edge, name:'HAS_FAVOURITE_COLOUR', fact:$fact,
                                 episodes:$episodes, group_id:$ns, rederive_pending:true,
                                 rederive_reason:'source_erased', rederive_flagged_at:$at,
                                 test_tag:$tag}]->(b)
        CREATE (:DerivedRederiveRepair {repair_key:$key, item_uuid:$edge, item_kind:'fact',
                                        namespace:$repair_ns, status:'pending', created_at:$at,
                                        test_tag:$tag})
        """,
        {
            "tag": tag, "ns": ids["ns"], "repair_ns": repair_ns, "entity": ids["entity"],
            "entity2": ids["entity2"], "edge": ids["edge"], "fact": fact, "episodes": episodes,
            "at": FLAGGED_AT, "key": key,
        },
    )
    ids["repair_key"] = key
    return ids


def _edge(repo: Any, edge_uuid: str) -> dict[str, Any] | None:
    rows = repo.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r.fact AS fact, "
        "r.episodes AS episodes, r.rederive_pending AS pending",
        {"u": edge_uuid},
    )
    return dict(rows[0]) if rows else None


def _repairs(repo: Any, tag: str) -> dict[str, dict[str, Any]]:
    rows = repo.execute(
        "MATCH (r:DerivedRederiveRepair) WHERE r.repair_key CONTAINS $t "
        "RETURN r.item_kind AS kind, r.status AS status, coalesce(r.attempts, 0) AS attempts, "
        "r.deferred_at AS deferred_at",
        {"t": tag},
    )
    return {str(r["kind"]): dict(r) for r in rows}


def _cleanup(repo: Any, tag: str, ops: list[str]) -> None:
    for op in ops:
        release_memory(repo, op)
    repo.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", {"t": tag})
    repo.execute(
        "MATCH (r:DerivedRederiveRepair) WHERE r.repair_key CONTAINS $t DETACH DELETE r",
        {"t": tag},
    )
    repo.execute(
        "MATCH (m:ErasureMarker) WHERE m.namespace_key STARTS WITH $t DETACH DELETE m", {"t": tag}
    )
    repo.execute(
        "MATCH (f:EvidenceNamespaceFence) WHERE f.namespace_key STARTS WITH $t DETACH DELETE f",
        {"t": tag},
    )


class _SpyLLM:
    """Records every rederive call; optionally awaits a side effect first (the injected seal)."""

    def __init__(self, verdicts: dict[str, Any] | None = None, side_effect: Any = None):
        self.verdicts = verdicts or {}
        self.side_effect = side_effect
        self.calls: list[dict[str, Any]] = []

    async def rederive_from_sources(self, *, kind, name, current_text, sources, source_times=None):
        self.calls.append(
            {"kind": kind, "name": name, "current_text": current_text, "sources": list(sources)}
        )
        if self.side_effect is not None:
            await self.side_effect()
        return self.verdicts[kind]


class _ScopedAdapter:
    """Delegating adapter that only lists this test's repairs, so a shared database's other
    pending repairs are never touched."""

    def __init__(self, inner: Any, tag: str):
        self._inner = inner
        self._tag = tag

    def list_pending_derived_rederive(self, limit: int):
        rows = self._inner.list_pending_derived_rederive(1000)
        return [r for r in rows if self._tag in str(r.get("repair_key"))][:limit]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _run(adapter: Any, llm: Any) -> dict:
    return asyncio.run(run_derived_rederive(adapter, llm))


def _seed_pair(repo: Any, tag: str, ids: dict[str, str], *, episodes: list[str], **kw: Any):
    _episode(repo, tag, ids["e1"], ids["ns"], LIVE_TEXT)
    _episode(repo, tag, ids["e2"], ids["ns"], SECRET)
    return _flagged_fact(repo, tag, ids, episodes=episodes, **kw)


# ------------------------------------------------------------------ fenced at load
@pytest.mark.online
def test_sealed_cited_source_fences_the_job_and_sends_nothing_to_the_llm(erasure_repo) -> None:
    """The fact cites a live episode and a sealed one (real seal path: an ErasureMarker on the
    sealed episode, released so only the marker remains -- the erase's cascade has not run yet).
    Breaks if load_derived_rederive_item stops treating a marked cited episode as fenced (the LLM
    would receive the sealed episode's text), or if the fenced branch rewrote, deleted or spent an
    attempt instead of deferring a still-pending repair."""
    repo = erasure_repo
    tag = f"test-rf-sealed-{uuidlib.uuid4()}"
    ops: list[str] = []
    try:
        ids = _seed_pair(repo, tag, _ids(tag), episodes=[_ids(tag)["e2"], _ids(tag)["e1"]])
        op = uuidlib.uuid4().hex
        ops.append(op)
        seal_memory(repo, op, [ids["e2"]])
        release_memory(repo, op)
        fence = repo.execute(
            "MATCH (f:EvidenceNamespaceFence {namespace_key:$k}) "
            "RETURN coalesce(f.erasing_ops, []) AS ops",
            {"k": ids["ns"]},
        )
        assert list(fence[0]["ops"]) == []  # in-flight check is test 2's; here only the marker
        marks = repo.execute(
            "MATCH (m:ErasureMarker {subject_uuid:$u}) RETURN count(m) AS c", {"u": ids["e2"]}
        )
        assert int(marks[0]["c"]) == 1

        adapter = MemoryGraphAdapter(neo4j=repo)
        item = adapter.load_derived_rederive_item("fact", ids["edge"], namespace=ids["ns"])
        assert item is not None
        assert item["pending"] is True
        assert item["fenced"] is True
        assert item["sources"] == []
        assert item["fence_key"] == ids["ns"]
        assert isinstance(item["epoch"], int)
        llm = _SpyLLM(_VERDICTS)

        counts = _run(_ScopedAdapter(adapter, tag), llm)

        assert counts["processed"] == 1
        assert counts["fenced"] == 1
        assert counts["rewritten"] == 0 and counts["deleted"] == 0
        assert llm.calls == []  # neither the sealed nor the live episode's text was sent
        edge = _edge(repo, ids["edge"])
        assert edge is not None  # not deleted
        assert edge["fact"] == FACT_TEXT  # unchanged
        assert edge["pending"] is True
        repair = _repairs(repo, tag)["fact"]
        assert repair["status"] == "pending"
        assert repair["attempts"] == 0
        assert repair["deferred_at"] is not None  # moved behind the queue, not dropped
    finally:
        _cleanup(repo, tag, ops)


@pytest.mark.online
def test_namespace_erase_in_flight_fences_the_job_and_sends_nothing_to_the_llm(erasure_repo) -> None:
    """A namespace erase is in flight: the fence holds ``erasing_ops`` and NO ErasureMarker exists
    anywhere. Breaks if load_derived_rederive_item stops reading the fence's ``erasing_ops``: the
    load would hand the still-cited episodes' text to the LLM mid-erase, or the job would rewrite
    or delete on top of the running erase."""
    repo = erasure_repo
    tag = f"test-rf-nsops-{uuidlib.uuid4()}"
    ops: list[str] = []
    try:
        ids = _seed_pair(repo, tag, _ids(tag), episodes=[_ids(tag)["e1"], _ids(tag)["e2"]])
        op = uuidlib.uuid4().hex
        ops.append(op)
        seal_namespace(repo, op, ids["ns"])  # held for the whole test: the erase is in flight
        fence = repo.execute(
            "MATCH (f:EvidenceNamespaceFence {namespace_key:$k}) "
            "RETURN coalesce(f.erasing_ops, []) AS ops",
            {"k": ids["ns"]},
        )
        assert list(fence[0]["ops"]) == [op]
        marks = repo.execute(
            "MATCH (m:ErasureMarker {subject_uuid:$u}) RETURN count(m) AS c", {"u": ids["e2"]}
        )
        assert int(marks[0]["c"]) == 0  # a namespace seal marks nothing

        adapter = MemoryGraphAdapter(neo4j=repo)
        item = adapter.load_derived_rederive_item("fact", ids["edge"], namespace=ids["ns"])
        assert item is not None
        assert item["fenced"] is True
        assert item["sources"] == []
        llm = _SpyLLM(_VERDICTS)

        counts = _run(_ScopedAdapter(adapter, tag), llm)

        assert counts["fenced"] == 1
        assert counts["rewritten"] == 0 and counts["deleted"] == 0
        assert llm.calls == []
        edge = _edge(repo, ids["edge"])
        assert edge is not None
        assert edge["fact"] == FACT_TEXT
        assert edge["pending"] is True
        repair = _repairs(repo, tag)["fact"]
        assert repair["status"] == "pending"
        assert repair["attempts"] == 0
    finally:
        _cleanup(repo, tag, ops)


# ------------------------------------------------------------------ fenced at apply
@pytest.mark.online
def test_seal_between_load_and_apply_refuses_the_apply_without_spending_an_attempt(
    erasure_repo,
) -> None:
    """Stale-state counterexample: a cited episode is sealed AFTER the job loaded the item -- the
    spy LLM's side effect performs the real seal. Breaks if apply_derived_rederive stops running
    under execute_copy_fenced (``fence_key``/``read_epoch`` dropped): the rewrite computed before
    the seal would land on top of an erase instead of being refused as CopyFenced."""
    repo = erasure_repo
    tag = f"test-rf-race-{uuidlib.uuid4()}"
    ops: list[str] = []
    try:
        ids = _seed_pair(repo, tag, _ids(tag), episodes=[_ids(tag)["e1"], _ids(tag)["e2"]])
        adapter = MemoryGraphAdapter(neo4j=repo)
        op = uuidlib.uuid4().hex
        ops.append(op)

        async def seal_cited() -> None:
            # Off the event loop, like every production seal caller (asyncio.to_thread).
            await asyncio.to_thread(seal_memory, repo, op, [ids["e2"]])

        llm = _SpyLLM(_VERDICTS, side_effect=seal_cited)

        counts = _run(_ScopedAdapter(adapter, tag), llm)

        assert len(llm.calls) == 1  # the load was clean, so the LLM was asked: the race window
        assert counts["fenced"] == 1
        assert counts["rewritten"] == 0 and counts["cas_failed"] == 0
        edge = _edge(repo, ids["edge"])
        assert edge is not None
        assert edge["fact"] == FACT_TEXT  # the refused rewrite never landed
        assert edge["pending"] is True
        repair = _repairs(repo, tag)["fact"]
        assert repair["status"] == "pending"
        assert repair["attempts"] == 0  # no attempt spent on a fenced apply
        assert repair["deferred_at"] is not None
    finally:
        _cleanup(repo, tag, ops)


# ------------------------------------------------------------------ silo confinement
@pytest.mark.online
def test_fact_citing_a_foreign_silo_episode_never_sends_its_text_to_the_llm(erasure_repo) -> None:
    """The repair and its fact edge carry namespace A, but the cited episode lives in namespace B.
    Cited episodes are confined to the item's own silo, so B's text is never a source and must
    never reach the LLM; with nothing left to support the fact, it is deleted, not rewritten."""
    repo = erasure_repo
    tag = f"test-rf-xns-{uuidlib.uuid4()}"
    try:
        ids = _ids(tag)
        foreign_ns = f"{tag}-ns-b"
        _episode(repo, tag, ids["e1"], foreign_ns, FOREIGN_TEXT)
        ids = _flagged_fact(repo, tag, ids, episodes=[ids["e1"]])
        adapter = MemoryGraphAdapter(neo4j=repo)
        item = adapter.load_derived_rederive_item("fact", ids["edge"], namespace=ids["ns"])
        assert item is not None
        assert item["sources"] == []  # the foreign-silo episode is not a source
        llm = _SpyLLM(_VERDICTS)

        counts = _run(_ScopedAdapter(adapter, tag), llm)

        assert counts["processed"] == 1
        assert llm.calls == []  # namespace B's episode text never reached the LLM
        assert counts["rewritten"] == 0 and counts["deleted"] == 0
        # Cited but unloadable (foreign silo) is "sources_unavailable", not "unsupported": kept
        # hidden and pending, an attempt spent, never deleted on partial evidence.
        assert counts["partial"] == 1
        assert _edge(repo, ids["edge"]) is not None
        assert _repairs(repo, tag)["fact"]["status"] == "pending"
        assert repo.execute(
            "MATCH (n:Episodic {uuid:$u}) RETURN n.content AS content", {"u": ids["e1"]}
        ) == [{"content": FOREIGN_TEXT}]  # the foreign episode itself is untouched
    finally:
        _cleanup(repo, tag, [])


@pytest.mark.online
def test_fact_with_only_sealed_sources_is_not_deleted(erasure_repo) -> None:
    """Regression: with every cited episode sealed, the load's ``sources`` come back empty -- which
    means 'being erased', not 'unsupported'. Breaks if the empty-sources branch deletes the edge
    (the pre-fence behaviour), or if the load stops flagging a fully-sealed source set as fenced."""
    repo = erasure_repo
    tag = f"test-rf-allsrc-{uuidlib.uuid4()}"
    ops: list[str] = []
    try:
        ids = _ids(tag)
        _episode(repo, tag, ids["e2"], ids["ns"], SECRET)
        ids = _flagged_fact(repo, tag, ids, episodes=[ids["e2"]])
        op = uuidlib.uuid4().hex
        ops.append(op)
        seal_memory(repo, op, [ids["e2"]])
        release_memory(repo, op)
        adapter = MemoryGraphAdapter(neo4j=repo)
        item = adapter.load_derived_rederive_item("fact", ids["edge"], namespace=ids["ns"])
        assert item is not None
        assert item["fenced"] is True
        assert item["sources"] == []
        llm = _SpyLLM({"fact": ("unsupported", None)})

        counts = _run(_ScopedAdapter(adapter, tag), llm)

        assert counts["fenced"] == 1
        assert counts["deleted"] == 0
        assert llm.calls == []
        edge = _edge(repo, ids["edge"])
        assert edge is not None  # the regression: empty sources must not delete the edge
        assert edge["fact"] == FACT_TEXT
        assert edge["pending"] is True
        assert _repairs(repo, tag)["fact"]["status"] == "pending"
    finally:
        _cleanup(repo, tag, ops)


# ------------------------------------------------------------------ namespace scoping
@pytest.mark.online
def test_item_outside_the_repair_namespace_is_marked_obsolete(erasure_repo) -> None:
    """A repair claiming a namespace the item does not live in loads None: the job marks the repair
    obsolete instead of repairing (or leaking) an item it cannot see. Breaks if the load stops
    scoping the item match by the repair's namespace (it would repair across silos)."""
    repo = erasure_repo
    tag = f"test-rf-obs-{uuidlib.uuid4()}"
    try:
        ids = _ids(tag)
        _episode(repo, tag, ids["e1"], ids["ns"], LIVE_TEXT)
        other_ns = f"{tag}-ns-other"
        ids = _flagged_fact(repo, tag, ids, episodes=[ids["e1"]], repair_namespace=other_ns)
        adapter = MemoryGraphAdapter(neo4j=repo)
        assert adapter.load_derived_rederive_item("fact", ids["edge"], namespace=other_ns) is None
        llm = _SpyLLM(_VERDICTS)

        counts = _run(_ScopedAdapter(adapter, tag), llm)

        assert counts["processed"] == 1
        assert counts["obsolete"] == 1
        assert counts["rewritten"] == 0 and counts["fenced"] == 0
        assert llm.calls == []
        edge = _edge(repo, ids["edge"])
        assert edge is not None  # untouched: still flagged, text unchanged
        assert edge["fact"] == FACT_TEXT
        assert edge["pending"] is True
        assert _repairs(repo, tag)["fact"]["status"] == "obsolete"
    finally:
        _cleanup(repo, tag, [])
