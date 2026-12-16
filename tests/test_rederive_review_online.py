"""Online review tests for derived-rederive fencing and stale-worker CAS.

Test 1: an erasure epoch bump between load and apply refuses both a rewrite and a
delete with ``CopyFenced('epoch_moved')`` and leaves the flagged edge/repair pending.

Test 2: a stale worker holding snapshot A (taken after the first flag) cannot apply
after a second flag stripped another source episode; the CAS returns False, the
repair stays pending, and a fresh snapshot applies cleanly. The same-tick variant
restores ``rederive_flagged_at`` to snapshot A's value so only the episodes list
differs, isolating the ``coalesce(r.episodes, []) = $episodes`` guard.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.publish_fence import CopyFenced


@pytest.fixture(params=["neo4j", "falkor"])
def matrix_store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    try:
        import redislite.falkordb_client  # noqa: F401
    except ImportError as exc:
        pytest.skip(f"falkordblite not installed on this host: {exc}")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "rederive-review.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _seed_fact(store, ns, episode_uuids, edge, e1, e2):
    """Episodic nodes for each episode plus A -[:RELATES_TO]-> B carrying all of them."""
    for index, ep in enumerate(episode_uuids):
        store.execute(
            "CREATE (:Episodic {uuid: $ep, namespace: $ns, group_id: $ns, content: $content})",
            {"ep": ep, "ns": ns, "content": f"source {index + 1}"},
        )
    ep_params = {f"ep{index}": ep for index, ep in enumerate(episode_uuids)}
    ep_list = "[" + ", ".join(f"$ep{index}" for index in range(len(episode_uuids))) + "]"
    store.execute(
        f"""
        CREATE (a:Entity {{uuid: $e1, name: 'A', namespace: $ns, group_id: $ns}})
        CREATE (b:Entity {{uuid: $e2, name: 'B', namespace: $ns, group_id: $ns}})
        CREATE (a)-[:RELATES_TO {{uuid: $edge, name: 'REL', fact: 'secret fact',
                                  episodes: {ep_list}, namespace: $ns, group_id: $ns}}]->(b)
        """,
        {"e1": e1, "e2": e2, "edge": edge, "ns": ns, **ep_params},
    )


def _repair_row(store, edge):
    rows = store.execute(
        "MATCH (rr:DerivedRederiveRepair {item_uuid: $k}) "
        "RETURN rr.repair_key AS repair_key, rr.status AS status, "
        "rr.namespace AS namespace",
        {"k": edge},
    )
    return dict(rows[0]) if rows else None


def _edge_row(store, edge):
    rows = store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $edge}]->() "
        "RETURN r.fact AS fact, coalesce(r.rederive_pending, false) AS pending, "
        "coalesce(r.episodes, []) AS episodes",
        {"edge": edge},
    )
    return dict(rows[0]) if rows else None


def _flag_episode(queries, ep):
    return queries.delete_memory_with_scalar_cascade(
        ep, operation_id=f"op-{uuid4().hex}", erased_uuids=[ep]
    )


def _load_item(queries, edge, ns):
    item = queries.load_derived_rederive_item("fact", edge, namespace=ns)
    assert item is not None
    return item


def _cas(item, repair_key, ns, edge):
    """The keyword set built as ``cas`` in services/derived_rederive.py."""
    return {
        "repair_key": repair_key,
        "item_kind": "fact",
        "item_uuid": edge,
        "namespace": ns,
        "fence_key": item.get("fence_key"),
        "read_epoch": item.get("epoch"),
        "flagged_at": item.get("flagged_at"),
        # CAS compares the RAW stored list (facts); `episodes` is de-duplicated for sources.
        "episodes": list(
            item["episodes_raw"]
            if item.get("episodes_raw") is not None
            else (item.get("episodes") or [])
        ),
    }


def _restored_flagged_at(store, edge):
    rows = store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $edge}]->() "
        "RETURN toString(r.rederive_flagged_at) AS s",
        {"edge": edge},
    )
    return dict(rows[0]).get("s") if rows else None


def _restore_flagged_at_via_case(store, edge, expected_flagged_at):
    store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $edge}]->() "
        "SET r.rederive_flagged_at = CASE WHEN $t_str IS NULL THEN null "
        "ELSE datetime($t_str) END",
        {"edge": edge, "t_str": expected_flagged_at},
    )


def _restore_flagged_at(store, edge, saved_t, expected_flagged_at):
    """SET rederive_flagged_at back from the $t parameter read before the second flag.

    If param typing on this engine does not round-trip (verified via toString),
    fall back to a CASE that parses the loader's string form; if neither sticks,
    skip only this engine/parametrization with a clear reason.
    """
    try:
        store.execute(
            "MATCH ()-[r:RELATES_TO {uuid: $edge}]->() SET r.rederive_flagged_at = $t",
            {"edge": edge, "t": saved_t},
        )
    except Exception:
        try:
            _restore_flagged_at_via_case(store, edge, expected_flagged_at)
        except Exception as exc:
            pytest.skip(
                f"same-tick flagged_at restore unsupported on {type(store).__name__}: {exc}"
            )
    if _restored_flagged_at(store, edge) != expected_flagged_at:
        try:
            _restore_flagged_at_via_case(store, edge, expected_flagged_at)
        except Exception:
            pass
    if _restored_flagged_at(store, edge) != expected_flagged_at:
        pytest.skip(
            f"same-tick flagged_at param restore did not round-trip "
            f"on {type(store).__name__}"
        )


@pytest.mark.online
def test_epoch_moved_between_load_and_apply_refuses_apply(matrix_store):
    store = matrix_store
    ns = f"ns-epoch-{uuid4().hex[:8]}"
    ep1, ep2 = f"ep1-{uuid4().hex}", f"ep2-{uuid4().hex}"
    e1, e2, edge = f"e1-{uuid4().hex}", f"e2-{uuid4().hex}", f"edge-{uuid4().hex}"
    _seed_fact(store, ns, [ep1, ep2], edge, e1, e2)
    queries = MemoryQueryRepository(store)

    _flag_episode(queries, ep1)
    row = _edge_row(store, edge)
    assert row is not None and row["fact"] == "" and row["pending"]
    assert list(row["episodes"]) == [ep2]
    repair = _repair_row(store, edge)
    assert repair is not None and repair["status"] == "pending"
    repair_key = repair["repair_key"]
    assert repair_key

    item = _load_item(queries, edge, ns)
    assert item["pending"]
    assert list(item["episodes"]) == [ep2]
    epoch = item["epoch"]
    fence_key = item["fence_key"]
    assert fence_key

    # Bump the namespace fence epoch the way an erase does, after the load.
    store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $fence_key}) "
        "SET f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1",
        {"fence_key": fence_key},
    )

    with pytest.raises(CopyFenced) as excinfo:
        queries.apply_derived_rederive(
            new_text="rewritten fact", **_cas(item, repair_key, ns, edge)
        )
    assert excinfo.value.reason == "epoch_moved"
    assert _cas(item, repair_key, ns, edge)["read_epoch"] == epoch

    with pytest.raises(CopyFenced) as excinfo:
        queries.apply_derived_rederive(
            new_text=None, delete=True, **_cas(item, repair_key, ns, edge)
        )
    assert excinfo.value.reason == "epoch_moved"

    row = _edge_row(store, edge)
    assert row is not None and row["fact"] == "" and row["pending"]
    assert list(row["episodes"]) == [ep2]
    assert _repair_row(store, edge)["status"] == "pending"


@pytest.mark.online
@pytest.mark.parametrize(
    "same_tick", [False, True], ids=["reflagged", "same_tick"]
)
def test_stale_worker_cas_fails_and_repair_stays_pending(matrix_store, same_tick):
    store = matrix_store
    ns = f"ns-stale-{uuid4().hex[:8]}"
    ep1 = f"ep1-{uuid4().hex}"
    ep2 = f"ep2-{uuid4().hex}"
    ep3 = f"ep3-{uuid4().hex}"
    e1, e2, edge = f"e1-{uuid4().hex}", f"e2-{uuid4().hex}", f"edge-{uuid4().hex}"
    _seed_fact(store, ns, [ep1, ep2, ep3], edge, e1, e2)
    queries = MemoryQueryRepository(store)

    # First flag erases ep1; snapshot A is the stale worker's read.
    _flag_episode(queries, ep1)
    row = _edge_row(store, edge)
    assert row is not None and row["fact"] == "" and row["pending"]
    assert list(row["episodes"]) == [ep2, ep3]
    repair = _repair_row(store, edge)
    assert repair is not None and repair["status"] == "pending"
    repair_key = repair["repair_key"]
    assert repair_key

    snapshot_a = _load_item(queries, edge, ns)
    assert list(snapshot_a["episodes"]) == [ep2, ep3]
    assert snapshot_a["flagged_at"] is not None

    saved_flagged_at = None
    if same_tick:
        rows = store.execute(
            "MATCH ()-[r:RELATES_TO {uuid: $edge}]->() "
            "RETURN r.rederive_flagged_at AS t",
            {"edge": edge},
        )
        assert rows
        saved_flagged_at = dict(rows[0]).get("t")
        assert saved_flagged_at is not None

    # Second flag erases ep2: episodes [ep3], re-flagged, flagged_at refreshed.
    _flag_episode(queries, ep2)
    row = _edge_row(store, edge)
    assert row is not None and row["fact"] == "" and row["pending"]
    assert list(row["episodes"]) == [ep3]

    if same_tick:
        # Restore snapshot A's flagged_at so ONLY the episodes list differs.
        _restore_flagged_at(store, edge, saved_flagged_at, snapshot_a["flagged_at"])
        current = _load_item(queries, edge, ns)
        assert current["flagged_at"] == snapshot_a["flagged_at"]
        assert list(current["episodes"]) == [ep3]

    # Stale apply with snapshot A: CAS fails, no exception, nothing changes.
    applied = queries.apply_derived_rederive(
        new_text="stale rewrite", **_cas(snapshot_a, repair_key, ns, edge)
    )
    assert applied is False
    row = _edge_row(store, edge)
    assert row is not None and row["fact"] == "" and row["pending"]
    assert list(row["episodes"]) == [ep3]
    assert _repair_row(store, edge)["status"] == "pending"

    # A fresh snapshot applies cleanly and finishes the repair.
    snapshot_b = _load_item(queries, edge, ns)
    assert list(snapshot_b["episodes"]) == [ep3]
    repair_key_b = _repair_row(store, edge)["repair_key"]
    applied = queries.apply_derived_rederive(
        new_text="rewritten fact", **_cas(snapshot_b, repair_key_b, ns, edge)
    )
    assert applied is True
    row = _edge_row(store, edge)
    assert row is not None and row["fact"] == "rewritten fact" and not row["pending"]
    assert _repair_row(store, edge)["status"] == "done"
