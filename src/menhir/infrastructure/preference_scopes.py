"""Resolve project names and read the surviving evidence for recalled preferences."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from typing import Any, Protocol

from menhir.domain.namespace import (
    memory_scope_projection_cypher,
    projected_memory_scope,
    same_memory_scope_cypher,
    same_memory_scope_params,
    tenant_scope_params,
    verified_memory_scope_cypher,
)
from menhir.domain.preference import Preference, effective_scope, preference_key
from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.repository_identity import remote_key
from menhir.domain.retention import RETENTION_SOURCE_RELATIONSHIP, same_tenant_cypher
from menhir.domain.retirement_marker import stored_memory_retired_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
from menhir.infrastructure.erasure_fence_attempts import FenceExecutor
from menhir.infrastructure.erasure_fence_cypher import (
    episode_erasure_filter_cypher,
    row_erasure_gate_cypher,
)

_MAX_EVIDENCE = 4096
_Group = tuple[str, str, str | None]


class _PreferenceGraph(Protocol):
    @property
    def neo4j(self) -> FenceExecutor: ...


def _identities(graph: _PreferenceGraph, names: set[str]) -> dict[str, str]:
    if not names:
        return {}
    rows = graph.neo4j.execute(
        """
        MATCH (p:Entity {structure_role: 'project'})
        WHERE p.structure_project IN $names AND p.structure_project_id IS NOT NULL
        OPTIONAL MATCH (i:ProjectIdentity) WHERE i.project_id = p.structure_project_id
        RETURN p.structure_project AS project, p.structure_project_id AS project_id,
               i.bound_repository AS repository, i.state AS state
        """,
        {"names": sorted(names)},
    )
    matches: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        if row["project"] not in names or not row["project_id"]:
            continue
        try:
            key = remote_key(row.get("repository") or "")
        except ValueError:
            continue
        if row.get("state") not in ("bound", None):
            continue
        # Never copy an origin URL to memory. Clones and worktrees have separate project IDs.
        identity = "repo:" + preference_key(key) if key else "project:" + row["project_id"]
        matches[row["project"]].add(identity)
    return {name: next(iter(ids)) for name, ids in matches.items() if len(ids) == 1}


def resolve_preference(graph_adapter: _PreferenceGraph, preference: Preference) -> Preference:
    """Resolve once, at admission. A future checkout cannot claim an unmatched observation."""
    sources = preference.source_projects or []
    names = {row["project"] for row in sources if row["project"]}
    if preference.project:
        names.add(preference.project)
    ids = _identities(graph_adapter, names)
    project = preference.project if preference.project in ids else None
    scope = preference.applies_to
    if preference.explicit:
        if scope == "project" and not project:
            scope = "unknown"
    elif scope != "situation":
        scope = "general" if len(set(ids.values())) > 1 else "project" if ids else "unknown"
    return replace(
        preference, project=project, applies_to=scope, project_ids=ids,
        unmatched=bool(names - ids.keys()),
        source_projects=[
            {**row, "project": row["project"] if row["project"] in ids else None}
            for row in sources
        ] or None,
    )


def _observations(graph: _PreferenceGraph, namespace: str | None, uuids: list[str]) -> list[dict[str, Any]]:
    """Find the exact keys of hits, including enriched entities, before fetching live siblings."""
    dialect = dialect_for(graph.neo4j)
    params = {
        **tenant_scope_params(namespace), **same_memory_scope_params(),
        "ids": uuids, "limit": _MAX_EVIDENCE + 1,
    }
    # An entity can be mentioned by multiple unrelated preferences. Keep the specific links
    # here and abstain from assigning the entity a single rule in that case.
    links = graph.neo4j.execute(
        f"""
        MATCH (e:Entity)<-[:MENTIONS]-(t:Episodic)
        WHERE e.uuid IN $ids AND e.type = 'PREFERENCE' AND {verified_memory_scope_cypher("e")}
              AND {same_memory_scope_cypher("e", "t", dialect=dialect)}
        {row_erasure_gate_cypher("t", "e, t")}
        RETURN DISTINCT t.uuid AS twin, e.uuid AS entity, {memory_scope_projection_cypher("t")}
        LIMIT $limit
        """,
        params,
    )
    if len(links) > _MAX_EVIDENCE:
        raise RuntimeError("Preference source lookup exceeded its bound")
    aliases: dict[tuple[str, str], set[str]] = defaultdict(set)
    for link in links:
        owner = projected_memory_scope(link)
        if owner and link.get("twin"):
            aliases[owner, link["twin"]].add(link["entity"])
    params["ids"] = list(dict.fromkeys([*uuids, *(key[1] for key in aliases)]))
    keys = graph.neo4j.execute(
        f"""
        MATCH (n:Episodic)
        WHERE (n.uuid IN $ids OR n.resolved_episode_uuid IN $ids)
              AND {verified_memory_scope_cypher()} AND n.preference_key IS NOT NULL
        RETURN DISTINCT n.preference_key AS pref
        UNION ALL
        MATCH (n:Entity)
        WHERE n.uuid IN $ids AND {verified_memory_scope_cypher()} AND n.preference_key IS NOT NULL
        RETURN DISTINCT n.preference_key AS pref
        """,
        params,
    )
    if not keys:
        return []
    params["keys"] = list({row["pref"] for row in keys})
    rows = []
    for label in ("Episodic", "Entity"):
        guard = _live_source_clause(label, dialect)
        records = graph.neo4j.execute(
            f"""
            MATCH (n:{label})
            WHERE n.preference_key IN $keys AND n.preference_json IS NOT NULL
              AND n.type = 'PREFERENCE' AND {verified_memory_scope_cypher()}
              AND n.erased_at IS NULL AND coalesce(n.freshness, 'ACTIVE') <> 'GONE'
            {guard}
            {episode_erasure_filter_cypher("n")}
            RETURN n.uuid AS uuid, n.preference_key AS pref, n.preference_json AS metadata,
                   n.resolved_episode_uuid AS twin, toString(n.created_at) AS created,
                   {memory_scope_projection_cypher("n")}
            LIMIT $limit
            """,
            params,
        )
        if len(records) > _MAX_EVIDENCE:
            # An omitted correction could make a partial history wrongly general.
            raise RuntimeError("Preference evidence lookup exceeded its bound")
        for row in records:
            owner = projected_memory_scope(row)
            if owner:
                rows.append({**row, "owner": owner, "aliases": aliases.get((owner, row["twin"]), set())})
    return rows


def preference_scopes(
    graph: _PreferenceGraph, episode_uuids: list[str], *, namespace: str | None, project: str | None,
) -> dict[str, dict[str, Any]]:
    """Batch scope lookup for queue episodes, twins, enriched entities and approved candidates."""
    if not episode_uuids:
        return {}
    rows = _observations(graph, namespace, episode_uuids)
    if not rows:
        return {}
    current = _identities(graph, {project}).get(project) if project else None
    wanted = set(episode_uuids)
    groups: dict[_Group, list[tuple[str, Preference]]] = defaultdict(list)
    refs: dict[str, set[_Group]] = defaultdict(set)
    mentions: dict[str, set[_Group]] = defaultdict(set)
    ordered = [(row, _decode(row["metadata"])) for row in sorted(
        rows, key=lambda r: (r["created"] or "", r["uuid"]),
    )]
    # Explicit corrections supersede all earlier interpretations of this exact
    # instruction, even if they introduce or remove a condition. Inferred
    # conditions alone must never contribute to unconditional widening.
    corrected = {(row["owner"], row["pref"]) for row, pref in ordered if pref.explicit}
    for row, preference in ordered:
        identity = row["owner"], row["pref"]
        key = (*identity, None if identity in corrected else preference.situation)
        groups[key].append((row["uuid"], preference))
        for uuid in wanted.intersection({row["uuid"], row["twin"]}):
            refs[uuid].add(key)
        for uuid in wanted.intersection(row["aliases"]):
            mentions[uuid].add(key)
    return {
        uuid: effective_scope(groups[next(iter(keys))], current)
        if len(keys) == 1 else {"applies_to": "unknown", "applies_here": False,
                                "warning": "Multiple instructions mention this entity."}
        for uuid, keys in (mentions | refs).items()
    }


def _decode(metadata: str) -> Preference:
    try:
        preference = Preference.from_json(metadata)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid stored preference metadata") from exc
    if (
        preference.applies_to not in ("general", "project", "situation", "unknown")
        or type(preference.explicit) is not bool
        or (preference.project is not None and not isinstance(preference.project, str))
        or (preference.situation is not None and not isinstance(preference.situation, str))
        or (preference.applies_to == "situation") != bool(preference.situation)
        or not isinstance(preference.project_ids, dict)
        or not all(isinstance(v, str) and v for v in preference.project_ids.values())
    ):
        raise ValueError("Invalid stored preference scope")
    return preference

def _live_source_clause(label: str, dialect: CypherDialect) -> str:
    if label == "Episodic":
        return (
            "AND coalesce(n.processing_substage, '') <> 'deleted_by_user' "
            f"AND NOT {stored_memory_retired_cypher('n')}"
        )
    if not dialect.native:
        return f"AND n.scope = 'PERSISTENT' AND NOT ({memory_retired_cypher(native=False)})"
    # Falkor cannot filter on an unbound pattern comprehension. Bind the
    # mentioning episodes and the same-tenant retention count before filtering.
    retired = memory_retired_cypher(
        native=True, mentioning_episodes="mentions", source_retention_protected="retained > 0",
    )
    return f"""
        AND n.scope = 'PERSISTENT'
        OPTIONAL MATCH (src:Episodic)-[:{RETENTION_SOURCE_RELATIONSHIP}]->(n)
        WHERE coalesce(src.user_flagged, false) AND {same_tenant_cypher("src", "n")}
        WITH n, count(src) AS retained
        OPTIONAL MATCH (ep:Episodic)-[:MENTIONS]->(n)
        WITH n, retained, collect(ep) AS mentions
        WHERE NOT ({retired})
        WITH n
    """
