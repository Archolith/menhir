"""Decay-delete gate, bridge neighbours, and bridge-and-delete.

Part of menhir.infrastructure.falkor_backend._consolidation_cypher; re-exported by that facade.
"""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any, Protocol
from uuid import uuid4
from menhir.domain.namespace import (
    edge_create_namespace_cypher,
    edge_create_scope_params,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.recall import adjacency_edge_pattern
from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.retention import RETENTION_SOURCE_RELATIONSHIP, same_tenant_cypher
from menhir.infrastructure.cypher import memory_recency_cypher, non_derived_view_cypher
from menhir.infrastructure.cypher_dialect import FALKOR
from menhir.infrastructure.falkor_atomic import FalkorCommandPlan
from menhir.infrastructure.falkor_backend.clock import falkor_cutoff, falkor_now
from menhir.infrastructure.publish_fence import COPY_NODE_KEY_CYPHER
from menhir.infrastructure.saga_timeout import SAGA_MUTATION_TIMEOUT_S
from menhir.infrastructure.falkor_backend._consolidation_cypher_helpers import (
    _reTAINING_view_optional, _harmful_allowed_scalar, _today_iso, _normalize_dt,
    _lifecycle_mutation_protection_scalar,
)

logger = logging.getLogger(__name__)


class _GraphExecutor(Protocol):
    """The read surface a bridge pre-read needs from a repository."""

    def execute(
        self, query: str, params: dict[str, object] | None = None
    ) -> list[dict[str, object]]: ...


def _decay_delete_gate_match() -> str:
    recency = memory_recency_cypher("n", native=True)
    return f"""
        MATCH (n:Entity {{uuid: $node_uuid}})
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt, ({_harmful_allowed_scalar("n")}) AS _harmful_ok
        WHERE _rv_cnt = 0 AND _harmful_ok
          AND n.scope = 'PERSISTENT'
          AND n.freshness = 'COMPRESSED'
          AND NOT coalesce(n.rederive_pending, false)
          AND NOT coalesce(n.decay_exempt, false)
          AND coalesce(n.type, 'SEMANTIC') = $read_type
          AND ($requires_target_date = false
               OR (n.target_date IS NOT NULL AND toString(n.target_date) < $today))
          AND {recency} IS NOT NULL AND {recency} < $cutoff
          AND {recency} <= $read_recency
          AND coalesce(toInteger(n.edge_count), 0) < $max_edge_count
          AND coalesce(toInteger(n.edge_count), 0) <= $read_edge_count
          AND n.sharpness IS NOT NULL AND toFloat(n.sharpness) < $max_sharpness
          AND toFloat(n.sharpness) <= $read_sharpness
        """


def _decay_gate_signature() -> str:
    return (
        "CASE WHEN inc IS NULL THEN null ELSE "
        + FALKOR.join_text([
            "type(inc)",
            "'|'",
            "CASE WHEN startNode(inc) = n THEN 'out' ELSE 'in' END",
            "'|'",
            "coalesce(peer.uuid, peer.name, toString(id(peer)))",
        ])
        + " END"
    )


def _decay_delete_gate_params(
    node_uuid: str,
    *,
    min_days: float,
    max_edge_count: int,
    max_sharpness: float,
    read_type: str,
    read_edge_count: int,
    read_sharpness: float,
    read_recency: str,
    requires_target_date: bool,
    read_rel_count: int,
    read_rel_signatures: list[str],
) -> dict[str, object]:
    return {
        "node_uuid": node_uuid,
        "read_type": read_type,
        "requires_target_date": requires_target_date,
        "today": _today_iso(),
        "cutoff": falkor_cutoff(days=min_days),
        "read_recency": _normalize_dt(read_recency) or read_recency,
        "max_edge_count": max_edge_count,
        "read_edge_count": read_edge_count,
        "max_sharpness": max_sharpness,
        "read_sharpness": read_sharpness,
        "read_rel_count": read_rel_count,
        "read_rel_signatures": list(read_rel_signatures),
    }


def _decay_delete_gate_rows(
    repo: _GraphExecutor, params: dict[str, object]
) -> list[dict[str, object]]:
    query = f"""
        {_decay_delete_gate_match()}
        OPTIONAL MATCH (n)-[inc]-(peer)
        RETURN n.uuid AS uuid,
               collect({_decay_gate_signature()}) AS raw_sigs
        """
    return repo.execute(query, params=params)


def _decay_delete_gate_passes(
    rows: list[dict[str, object]], *, read_rel_count: int, read_rel_signatures: list[str]
) -> bool:
    if not rows:
        return False
    sigs = [s for s in (rows[0].get("raw_sigs") or []) if s is not None]
    if len(sigs) != int(read_rel_count):
        return False
    # Multiset equality: a parallel edge swapped for one to a new peer keeps the count and the
    # set of signatures a deduplicated comparison sees.
    return Counter(sigs) == Counter(read_rel_signatures)


def _check_decay_delete_gate_falkor(
    repo: Any,
    node_uuid: str,
    *,
    min_days: float,
    max_edge_count: int,
    max_sharpness: float,
    read_type: str,
    read_edge_count: int,
    read_sharpness: float,
    read_recency: str,
    requires_target_date: bool,
    read_rel_count: int,
    read_rel_signatures: list[str],
) -> bool:
    params = _decay_delete_gate_params(
        node_uuid,
        min_days=min_days,
        max_edge_count=max_edge_count,
        max_sharpness=max_sharpness,
        read_type=read_type,
        read_edge_count=read_edge_count,
        read_sharpness=read_sharpness,
        read_recency=read_recency,
        requires_target_date=requires_target_date,
        read_rel_count=read_rel_count,
        read_rel_signatures=read_rel_signatures,
    )
    rows = _decay_delete_gate_rows(repo, params)
    return _decay_delete_gate_passes(
        rows, read_rel_count=read_rel_count, read_rel_signatures=read_rel_signatures
    )


def _bridge_neighbor_read(*, scoped: bool, carry: str = "") -> str:
    namespace_clause = f"AND {tenant_scope_cypher('neighbor')}" if scoped else ""
    retired = memory_retired_cypher(
        "neighbor",
        native=True,
        mentioning_episodes="_bridge_episodes",
        source_retention_protected="_bridge_retained > 0",
    )
    return f"""
        OPTIONAL MATCH (n)-[:{adjacency_edge_pattern()}]-(neighbor:Entity)
        WHERE neighbor.structure_role IS NULL
          AND {non_derived_view_cypher("neighbor")}
          AND coalesce(neighbor.freshness, '') <> 'GONE'
          AND NOT coalesce(neighbor.rederive_pending, false)
          AND NOT (neighbor.uuid IN $excluded)
          AND {same_tenant_cypher("n", "neighbor")}
          {namespace_clause}
        OPTIONAL MATCH (_source:Episodic)-[:{RETENTION_SOURCE_RELATIONSHIP}]->(neighbor)
        WHERE coalesce(_source.user_flagged, false) AND {same_tenant_cypher("_source", "neighbor")}
        WITH {carry}n, neighbor, count(_source) AS _bridge_retained
        OPTIONAL MATCH (_episode:Episodic)-[:MENTIONS]->(neighbor)
        WITH {carry}n, neighbor, _bridge_retained, collect(_episode) AS _bridge_episodes
        WITH {carry}n, CASE WHEN neighbor IS NOT NULL AND NOT {retired} THEN neighbor.uuid END AS uuid
        ORDER BY uuid
    """


def _eligible_bridge_neighbors_falkor(
    repo: Any,
    removed_uuid: str,
    excluded_uuids: list[str],
    *,
    max_bridge_neighbours: int,
    namespace: str | None = None,
) -> list[str]:
    rows = repo.execute(
        f"""
        MATCH (n:Entity {{uuid: $removed_uuid}})
        {_bridge_neighbor_read(scoped=namespace is not None)}
        WITH uuid WHERE uuid IS NOT NULL
        RETURN DISTINCT uuid
        ORDER BY uuid
        LIMIT $cap_plus_one
        """,
        params={
            "removed_uuid": removed_uuid,
            "excluded": excluded_uuids,
            "cap_plus_one": max_bridge_neighbours + 1,
            **(tenant_scope_params(namespace) if namespace is not None else {}),
        },
    )
    return [str(r["uuid"]) for r in rows if r.get("uuid")]


def _bridge_pair_linked(repo: _GraphExecutor, a_uuid: str, b_uuid: str) -> bool:
    rows = repo.execute(
        f"""
        MATCH (a:Entity {{uuid: $a}})-[r:{adjacency_edge_pattern()}]-(b:Entity {{uuid: $b}})
        RETURN count(r) AS c
        """,
        params={"a": a_uuid, "b": b_uuid},
    )
    return bool(rows and int(rows[0].get("c") or 0) > 0)


def _collect_bridge_pairs(
    repo: _GraphExecutor, neighbors: list[str]
) -> list[dict[str, object]]:
    pairs: list[dict[str, object]] = []
    for i in range(len(neighbors)):
        for j in range(i + 1, len(neighbors)):
            a_uuid, b_uuid = neighbors[i], neighbors[j]
            pairs.append({
                "a": a_uuid,
                "b": b_uuid,
                "linked": _bridge_pair_linked(repo, a_uuid, b_uuid),
            })
    return pairs


def _create_bridges_for_removed_falkor(
    repo: Any,
    removed_uuid: str,
    neighbors: list[str],
    *,
    max_bridge_neighbours: int,
    write_namespace: str | None = None,
) -> tuple[int, list[str], bool]:
    if len(neighbors) > max_bridge_neighbours:
        return 0, [], True
    now = falkor_now()
    scope_params = edge_create_scope_params(write_namespace)
    has_write_scope = bool(scope_params["edge_write_namespaces"])
    scope_match = (
        "OPTIONAL MATCH (removed:Entity {uuid: $removed_uuid}) "
        "WITH a, b, collect(removed) AS removed_matches "
        "WITH a, b, CASE WHEN size(removed_matches) = 1 THEN head(removed_matches) END AS removed"
        if has_write_scope else ""
    )
    owner_stamp = (
        f"SET r.namespace = {edge_create_namespace_cypher('removed', 'a', 'b')}"
        if has_write_scope else ""
    )
    created_uuids: list[str] = []
    for i in range(len(neighbors)):
        for j in range(i + 1, len(neighbors)):
            a_uuid, b_uuid = neighbors[i], neighbors[j]
            if _bridge_pair_linked(repo, a_uuid, b_uuid):
                continue
            edge_uuid = uuid4().hex
            repo.execute(
                """
                MATCH (a:Entity {uuid: $a}), (b:Entity {uuid: $b})
                __SCOPE_MATCH__
                CREATE (a)-[r:RELATES_TO {
                    uuid: $edge_uuid,
                    type: 'bridged',
                    bridged_from: $removed_uuid,
                    weight: 1.0,
                    source: 'system-derived',
                    scope: 'PERSISTENT',
                    created_at: $now,
                    last_traversed: $now
                }]->(b)
                __OWNER_STAMP__
                RETURN r.uuid AS uuid
                """.replace("__SCOPE_MATCH__", scope_match).replace("__OWNER_STAMP__", owner_stamp),
                params={
                    "a": a_uuid,
                    "b": b_uuid,
                    "edge_uuid": edge_uuid,
                    **scope_params,
                    "removed_uuid": removed_uuid,
                    "now": now,
                },
            )
            created_uuids.append(edge_uuid)
    return len(created_uuids), created_uuids, False


def _add_decay_gate_guard(plan: FalkorCommandPlan, params: dict[str, object]) -> None:
    plan.guard(
        f"""
        {_decay_delete_gate_match()}
        OPTIONAL MATCH (n)-[inc]-(peer)
        WITH count(DISTINCT n) AS found, collect({_decay_gate_signature()}) AS live
        RETURN CASE
            WHEN found = 1
             AND size(live) = $read_rel_count
             AND size($read_rel_signatures) = size(live)
             AND all(sig IN $read_rel_signatures WHERE
                 size([x IN live WHERE x = sig]) = size([y IN $read_rel_signatures WHERE y = sig]))
            THEN null ELSE 'gate_changed' END AS veto
        """,
        params,
    )


def _add_neighbors_guard(
    plan: FalkorCommandPlan,
    *,
    removed_uuid: str,
    excluded: list[str],
    expected: list[str],
) -> None:
    plan.guard(
        f"""
        MATCH (n:Entity {{uuid: $removed_uuid}})
        {_bridge_neighbor_read(scoped=False)}
        WITH collect(DISTINCT uuid) AS live
        RETURN CASE
            WHEN size(live) = size($expected)
             AND all(u IN live WHERE u IN $expected)
            THEN null ELSE 'neighbors_changed' END AS veto
        """,
        params={"removed_uuid": removed_uuid, "excluded": excluded, "expected": expected},
    )


def _add_links_guard(plan: FalkorCommandPlan, pairs: list[dict[str, object]]) -> None:
    plan.guard(
        f"""
        UNWIND $pairs AS p
        OPTIONAL MATCH (a:Entity {{uuid: p.a}})-[r:{adjacency_edge_pattern()}]-(b:Entity {{uuid: p.b}})
        WITH p, count(r) AS c
        WITH collect(CASE WHEN (c > 0) <> p.linked THEN 1 END) AS changed
        RETURN CASE WHEN size(changed) = 0 THEN null ELSE 'links_changed' END AS veto
        """,
        params={"pairs": pairs},
    )


def _add_decay_guards(
    plan: FalkorCommandPlan,
    gate_params: dict[str, object],
    *,
    node_uuid: str,
    neighbors: list[str],
    pairs: list[dict[str, object]],
) -> None:
    _add_decay_gate_guard(plan, gate_params)
    _add_neighbors_guard(
        plan, removed_uuid=node_uuid, excluded=[node_uuid], expected=neighbors
    )
    if pairs:
        _add_links_guard(plan, pairs)


def _unlinked_bridge_pairs(
    pairs: list[dict[str, object]]
) -> list[dict[str, object]]:
    return [
        {"a": pair["a"], "b": pair["b"], "edge_uuid": uuid4().hex}
        for pair in pairs
        if not pair["linked"]
    ]


def _add_bridge_write(
    plan: FalkorCommandPlan,
    *,
    unlinked: list[dict[str, object]],
    removed_uuid: str,
    now: str,
) -> None:
    plan.write(
        """
        UNWIND $pairs AS pair
        MATCH (a:Entity {uuid: pair.a}), (b:Entity {uuid: pair.b})
        CREATE (a)-[r:RELATES_TO {
            uuid: pair.edge_uuid,
            type: 'bridged',
            bridged_from: $removed_uuid,
            weight: 1.0,
            source: 'system-derived',
            scope: 'PERSISTENT',
            created_at: $now,
            last_traversed: $now
        }]->(b)
        """,
        params={"pairs": unlinked, "removed_uuid": removed_uuid, "now": now},
        label="bridges",
        exactly=len(unlinked),
        failure="bridge_create_failed",
    )


def bridge_and_delete_falkor(
    repo: Any,
    node_uuid: str,
    *,
    max_bridge_neighbours: int,
    min_days: float,
    max_edge_count: int,
    max_sharpness: float,
    read_type: str,
    read_edge_count: int,
    read_sharpness: float,
    read_recency: str,
    requires_target_date: bool,
    read_rel_count: int,
    read_rel_signatures: list[str],
) -> dict[str, Any]:
    # The node's namespace fence lock: the same one erasure seals and copy-fenced writes take, so
    # no erase or copy interleaves with the reads this command is shaped on or its dispatch. The
    # guards, bridge writes and delete are ONE composed command, so no bridge edge commits unless
    # the delete commits with it, and the guards re-check the reads inside that command.
    found = repo.execute(COPY_NODE_KEY_CYPHER, {"uuid": node_uuid})
    fence_key = str((dict(found[0]).get("fence_key") if found else "") or "") or "default"
    with repo.fence_locks.hold([fence_key]):
        gate_params = _decay_delete_gate_params(
            node_uuid,
            min_days=min_days,
            max_edge_count=max_edge_count,
            max_sharpness=max_sharpness,
            read_type=read_type,
            read_edge_count=read_edge_count,
            read_sharpness=read_sharpness,
            read_recency=read_recency,
            requires_target_date=requires_target_date,
            read_rel_count=read_rel_count,
            read_rel_signatures=read_rel_signatures,
        )
        gate_rows = _decay_delete_gate_rows(repo, gate_params)
        if not _decay_delete_gate_passes(
            gate_rows,
            read_rel_count=read_rel_count,
            read_rel_signatures=read_rel_signatures,
        ):
            return {"edges_bridged": 0, "deleted": 0}
        neighbors = _eligible_bridge_neighbors_falkor(
            repo, node_uuid, [node_uuid], max_bridge_neighbours=max_bridge_neighbours
        )
        if len(neighbors) > max_bridge_neighbours:
            return {
                "edges_bridged": 0,
                "deleted": 0,
                "bridge_uuids": [],
                "bridge_skipped_hubs": [node_uuid],
                "reason": "bridge_cap_exceeded",
            }
        pairs = _collect_bridge_pairs(repo, neighbors)
        plan = FalkorCommandPlan()
        _add_decay_guards(
            plan, gate_params, node_uuid=node_uuid, neighbors=neighbors, pairs=pairs
        )
        unlinked = _unlinked_bridge_pairs(pairs)
        bridge_uuids = [str(pair["edge_uuid"]) for pair in unlinked]
        if unlinked:
            _add_bridge_write(
                plan, unlinked=unlinked, removed_uuid=node_uuid, now=falkor_now()
            )
        plan.write(
            "MATCH (n:Entity {uuid: $u}) DETACH DELETE n",
            params={"u": node_uuid},
            label="node",
            exactly=1,
            failure="node_delete_failed",
        )
        query, params = plan.compose()
        outcome = plan.interpret(
            repo.execute(query, params, timeout_s=SAGA_MUTATION_TIMEOUT_S)
        )
        if outcome.veto is not None:
            if outcome.veto == "guard_cardinality":
                logger.warning("decay delete of %s vetoed: guard_cardinality", node_uuid)
            return {"edges_bridged": 0, "deleted": 0}
        return {
            "edges_bridged": len(bridge_uuids),
            "deleted": 1,
            "bridge_uuids": bridge_uuids,
        }


def decay_delete_gate_passes_falkor(
    repo: Any,
    node_uuid: str,
    *,
    max_bridge_neighbours: int,
    min_days: float,
    max_edge_count: int,
    max_sharpness: float,
    read_type: str,
    read_edge_count: int,
    read_sharpness: float,
    read_recency: str,
    requires_target_date: bool,
    read_rel_count: int,
    read_rel_signatures: list[str],
) -> bool:
    if not _check_decay_delete_gate_falkor(
        repo,
        node_uuid,
        min_days=min_days,
        max_edge_count=max_edge_count,
        max_sharpness=max_sharpness,
        read_type=read_type,
        read_edge_count=read_edge_count,
        read_sharpness=read_sharpness,
        read_recency=read_recency,
        requires_target_date=requires_target_date,
        read_rel_count=read_rel_count,
        read_rel_signatures=read_rel_signatures,
    ):
        return False
    neighbors = _eligible_bridge_neighbors_falkor(
        repo, node_uuid, [node_uuid], max_bridge_neighbours=max_bridge_neighbours
    )
    return len(neighbors) <= max_bridge_neighbours


def update_sharpness_falkor(repo: Any, node_uuid: str, sharpness: float) -> bool:
    rows = repo.execute(
        f"""
        MATCH (n:Entity {{uuid: $node_uuid}})
        WHERE {non_derived_view_cypher("n")}
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt, ({_lifecycle_mutation_protection_scalar("n")}) AS _lifecycle_ok
        WHERE _rv_cnt = 0 AND _lifecycle_ok
        SET n.sharpness = $sharpness
        RETURN count(n) AS updated
        """,
        params={"node_uuid": node_uuid, "sharpness": sharpness},
    )
    return bool(rows and int(rows[0].get("updated", 0)) > 0)
