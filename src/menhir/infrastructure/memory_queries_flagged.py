"""Part of MemoryQueryRepository: Flagged bootstrap reads and memory lookup by uuid, scope, and type.

Composed by menhir.infrastructure.memory_queries.
"""

from __future__ import annotations

import hashlib
from typing import Any

from menhir.domain.bootstrap_scope import bootstrap_selection
from menhir.domain.namespace import (
    DEFAULT_NAMESPACE,
    normalize_namespace,
    silo_key_cypher,
    tenant_scope_cypher,
    tenant_scope_params,
    verified_memory_scope_cypher,
)
from menhir.domain.recall_visibility import default_recall_visibility_cypher
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.base.graph_reads import entity_read_fence_cypher
from menhir.infrastructure.cypher import (
    Cypher,
    EPISODE_NOT_ERASED,
    MEMORY_RETURN_FIELDS,
    memory_recency_cypher,
)
from menhir.infrastructure.cypher_dialect import CypherDialect, NEO4J
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.memory_queries_core import MemoryQueryBase
from menhir.infrastructure.startup_memory_reads import (
    STARTUP_READ_CLOCK,
    startup_memory_effective_cypher,
    startup_queue_twin_drop_cypher,
    startup_queue_twin_erasure_cypher,
)


# A node's silo key over `n`: the rule erase_target_namespace_keys applies to an erase target.
_SILO_KEY_CYPHER = silo_key_cypher("n")

# list_namespace_records: per kind, the label, the id an erase accepts (erase_target_namespace_keys),
# its time, a preview, and the filters that keep non-user rows out.
_LISTABLE_KINDS: dict[str, dict[str, Any]] = {
    "memory": {
        "label": "Episodic",
        "id": "n.uuid",
        "time": "n.created_at",
        "preview": "n.content",
        "source": "n.source",
        "state": "n.processing_state",
        "where": (
            non_structural_memory_cypher("n"),
            EPISODE_NOT_ERASED,
            # A Graphiti twin is erased with its queue node; listing it would erase twice.
            "NOT EXISTS { MATCH (q:Episodic) WHERE q.resolved_episode_uuid = n.uuid }",
        ),
    },
    "turn_evidence": {
        "label": "TurnEvidence",
        "id": "n.turn_id",
        "time": "n.recorded_at",
        "preview": "n.text",
        "source": "n.role",
        "state": "null",
        "where": (),
    },
    "typed_assertion": {
        "label": "TypedAssertion",
        "id": "n.assertion_id",
        "time": "n.recorded_at",
        "preview": "coalesce(n.subject_display, '') + ' ' + coalesce(n.attribute, '') + ' = '"
                   " + coalesce(toString(n.value), '')",
        "source": "n.episode_uuid",
        "state": "null",
        "where": (),
    },
}

def _flagged_pin_filter(
    workspace: str | None, namespace: str | None, *, include_visibility: bool = True,
    dialect: CypherDialect = NEO4J,
) -> tuple[list[str], dict[str, Any]]:
    """WHERE clauses and params selecting a bootstrap read's startup pins.

    Shared by the pin list, the receipt version and the per-scope counts so the
    reported totals always describe the same set as the returned pins.

    Tenant scope goes through :func:`verified_memory_scope_cypher` /
    :func:`tenant_scope_params` (``coalesce(n.namespace, n.group_id, '')``) rather
    than ``n.group_id IN $group_ids`` so both twins match: the queue twin carries
    only ``namespace`` and the Graphiti twin carries ``group_id``. The fragment is
    a no-op when *namespace* is ``None`` (``$tenant_namespaces IS NULL``), so an
    unscoped read is unchanged. The twin exclusion itself is not a WHERE clause --
    see :func:`_flagged_twin_exclusion_cypher`, which every user inserts after
    its WHERE/visibility handling so list, counts and version stay consistent.
    """

    _selection_key, allowed_scopes = bootstrap_selection(workspace)
    where = ["(n:Entity OR n:Episodic)",
             "coalesce(n.user_flagged, false) = true",
             "n.bootstrap_scope IN $allowed_scopes",
             non_structural_memory_cypher("n"),
             EPISODE_NOT_ERASED,
             startup_memory_effective_cypher("n", dialect=dialect)]
    if include_visibility:
        where.append(default_recall_visibility_cypher("n", native=False))
    params: dict[str, Any] = {"allowed_scopes": allowed_scopes}
    where.append(verified_memory_scope_cypher("n"))
    params.update(tenant_scope_params(namespace))
    params.update(dialect.now_params(STARTUP_READ_CLOCK))
    return where, params


def _flagged_twin_exclusion_cypher(dialect: CypherDialect = NEO4J) -> str:
    """Suppress a Graphiti twin only when its queue twin would itself be returned.

    Both twins may be flagged, so without this the same memory is listed twice;
    the queue twin is kept. A twin ``n`` is suppressed only when a same-tenant
    queue twin ``_q`` (``_q.resolved_episode_uuid = n.uuid``) is itself in the
    pin set: flagged, scope in ``$allowed_scopes``, non-structural, same tenant
    and visible. A pin held only by ``n`` (or whose queue twin is out of scope)
    therefore stays listed. The exception is an erased ``_q``: it is not listed itself, but it still
    suppresses ``n`` even when ``_q`` lacks a flag or selected workspace.

    The visibility predicate is projected per node (``_qv``) rather than put in
    the OPTIONAL MATCH WHERE: FalkorDB does not evaluate its pattern
    comprehensions there, and an existence subquery comparing against another
    node is rejected. ``collect`` skips nulls, so ``size(_qs) = 0`` means
    "no qualifying queue twin".
    """
    q_visibility = default_recall_visibility_cypher("_q", native=dialect.native)
    q_effective = startup_memory_effective_cypher("_q", dialect=dialect)
    return (
        startup_queue_twin_erasure_cypher()
        + " WITH n, _q, _qerased, "
        "(CASE WHEN _qid IS NULL THEN false ELSE ("
        "coalesce(_q.user_flagged, false) = true "
        "AND _q.bootstrap_scope IN $allowed_scopes "
        f"AND {non_structural_memory_cypher('_q')} "
        f"AND {q_effective} AND {q_visibility}) END) AS _qv "
        "WITH n, max(CASE WHEN _qerased THEN 1 ELSE 0 END) AS _erased_twins, "
        "collect(CASE WHEN _qv THEN _q.uuid END) AS _qs "
        "WHERE size(_qs) = 0 AND _erased_twins = 0"
    )

flagged_pin_filter = _flagged_pin_filter

class FlaggedLookupMixin(MemoryQueryBase):
    """Flagged bootstrap reads and memory lookup by uuid, scope, and type."""

    def fetch_flagged_memories(
        self,
        limit: int = 10,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return explicitly flagged memory nodes for bootstrap context reads."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_flagged_memories(
            limit=limit, workspace=workspace, namespace=namespace
        )

    def _fetch_flagged_memories_impl(
        self,
        limit: int = 10,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
        native: bool = False,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 50))
        where, params = _flagged_pin_filter(
            workspace, namespace, include_visibility=not native, dialect=self._dialect
        )
        params["limit"] = safe_limit
        builder = Cypher().match("(n)").where(*where)
        if native:
            builder.with_clause(
                f"n, ({default_recall_visibility_cypher('n', native=True)}) AS _vis"
            ).where("_vis")
        builder.raw(entity_read_fence_cypher("n"))
        builder.raw(_flagged_twin_exclusion_cypher(self._dialect))
        query = (builder
            .with_clause(f"n, {memory_recency_cypher(native=native)} AS recency")
            .return_fields(MEMORY_RETURN_FIELDS, "n.pin_priority AS pin_priority")
            # #674: explicit priority first, then the workspace's own pins ahead of
            # general ones, then recency, so a limit drops the least important pins.
            .order_by(
                "coalesce(n.pin_priority, 0) DESC, "
                "CASE WHEN n.bootstrap_scope STARTS WITH 'workspace:' THEN 0 ELSE 1 END, "
                "recency IS NOT NULL DESC, recency DESC, n.uuid"
            )
            .limit()
            .build())
        return self.neo4j.execute(query, params=params)

    def fetch_flagged_pin_counts(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> dict[str, int]:
        """Count the startup pins a bootstrap read selects, keyed by bootstrap scope."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_flagged_pin_counts(
            workspace=workspace, namespace=namespace
        )

    def _fetch_flagged_pin_counts_impl(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
        native: bool = False,
    ) -> dict[str, int]:
        where, params = _flagged_pin_filter(
            workspace, namespace, include_visibility=not native, dialect=self._dialect
        )
        vis_clause = (
            f"WITH n, ({default_recall_visibility_cypher('n', native=True)}) AS _vis WHERE _vis"
            if native else ""
        )
        rows = self.neo4j.execute(
            f"""
            MATCH (n)
            WHERE {" AND ".join(where)}
            {vis_clause}
            {entity_read_fence_cypher('n')}
            {_flagged_twin_exclusion_cypher(self._dialect)}
            RETURN n.bootstrap_scope AS bootstrap_scope, count(n) AS pins
            """,
            params=params,
        )
        return {
            str(row["bootstrap_scope"]): int(row.get("pins") or 0)
            for row in rows
            if row.get("bootstrap_scope")
        }

    def fetch_flagged_memory_bootstrap_version(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> str:
        """Return a deterministic version fingerprint for the flagged-memory set."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_flagged_memory_bootstrap_version(
            workspace=workspace, namespace=namespace
        )

    def _fetch_flagged_memory_bootstrap_version_impl(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
        native: bool = False,
    ) -> str:
        selection_key, _allowed_scopes = bootstrap_selection(workspace)
        where, params = _flagged_pin_filter(
            workspace, namespace, include_visibility=not native, dialect=self._dialect
        )
        vis_clause = (
            f"WITH n, ({default_recall_visibility_cypher('n', native=True)}) AS _vis WHERE _vis"
            if native else ""
        )
        rows = self.neo4j.execute(
            f"""
            MATCH (n)
            WHERE {" AND ".join(where)}
            {vis_clause}
            {entity_read_fence_cypher('n')}
            {_flagged_twin_exclusion_cypher(self._dialect)}
            WITH n ORDER BY n.uuid
            RETURN collect(n.uuid) AS uuids
            """,
            params=params,
        )
        uuids = [str(uuid) for uuid in (rows[0].get("uuids", []) if rows else []) if uuid]
        digest = hashlib.sha256("|".join(uuids).encode("utf-8")).hexdigest()[:16]
        return f"{selection_key}:{len(uuids)}:{digest}"

    def fetch_memory_by_uuid(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Return a single memory node by UUID, optionally restricted to one namespace."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_memory_by_uuid(node_uuid, namespace=namespace)

    def list_namespace_records(
        self,
        namespace: str,
        *,
        kind: str = "memory",
        limit: int = 50,
        after_id: str | None = None,
        source: str | None = None,
    ) -> list[dict[str, Any]]:
        """One page of a silo's erasable records of one kind, ordered by the id the erase takes.

        Silo membership uses the same key as ``erase_target_namespace_keys`` (namespace, else
        group_id, blank -> 'default'), so what is listed is what the erase's scope check accepts.
        Never matches by group_id alone and never lists :Entity, structure rows, evidence
        projections or Graphiti twins (each twin is erased with its queue node).
        """
        spec = _LISTABLE_KINDS.get(kind)
        if spec is None:
            raise ValueError(f"unknown kind {kind!r}; expected one of {sorted(_LISTABLE_KINDS)}")
        native = self._dialect.native
        spec_where = list(spec["where"])
        twin_clause = ""
        if native and kind == "memory":
            spec_where = [w for w in spec_where if "NOT EXISTS" not in w]
            twin_clause = (
                " OPTIONAL MATCH (_q:Episodic) WHERE _q.resolved_episode_uuid = n.uuid"
                " WITH n, _q WHERE _q IS NULL"
            )
        where = [
            f"{_SILO_KEY_CYPHER} = $ns_key",
            f"{spec['id']} IS NOT NULL",
            f"($after_id = '' OR toString({spec['id']}) > $after_id)",
            *spec_where,
        ]
        params: dict[str, Any] = {
            "ns_key": normalize_namespace(namespace),
            "after_id": (after_id or "").strip(),
            "limit": max(1, min(int(limit), 100)),
        }
        if source and kind == "memory":
            where.append("n.source = $source")
            params["source"] = source
        preview = spec["preview"]
        if kind == "typed_assertion":
            preview = "(" + " + ".join([
                "coalesce(n.subject_display, '')", "' '",
                "coalesce(n.attribute, '')", "' = '",
                "coalesce(toString(n.value), '')",
            ]) + ")"
        query = (
            f"MATCH (n:{spec['label']}) WHERE " + " AND ".join(where)
            + twin_clause
            + f" RETURN {spec['id']} AS id, toString({spec['time']}) AS recorded_at,"
            f" left(toString(coalesce({preview}, '')), 200) AS preview,"
            f" {spec['source']} AS source, {spec['state']} AS processing_state"
            " ORDER BY id LIMIT $limit"
        )
        return [
            {**row, "kind": kind} for row in self.neo4j.execute(query, params=params)
        ]

    #: Labels that hold a namespace's data, each with an index on `namespace` (schema.py).
    _NAMESPACE_LABELS = ("Episodic", "Entity", "Todo", "WorkArtifact", "TurnEvidence")

    def namespace_status(self, namespace: str, *, include_similar: bool) -> dict[str, Any]:
        """Whether any record carries exactly *namespace*, and stored spellings it may mean (#671).

        Exact match on purpose: reads match the namespace verbatim, so `PFCC` or `pfcc ` finds
        nothing when the data is under `pfcc`. ``similar`` lists the stored namespaces equal to it
        after stripping and case-folding; it is for unpinned callers only.
        """
        if namespace in ("", DEFAULT_NAMESPACE):
            return {"namespace": namespace, "known": True, "similar": []}
        # The same silo predicate reads use (CF-127), so "known" means "a read would find it".
        scope = tenant_scope_cypher("n")
        known = any(
            self.neo4j.execute(
                f"MATCH (n:{label}) WHERE {scope} RETURN 1 AS hit LIMIT 1",
                params=tenant_scope_params(namespace),
            )
            for label in self._NAMESPACE_LABELS
        )
        similar: list[str] = []
        if not known and include_similar:
            key = namespace.strip().casefold()
            values: set[str] = {DEFAULT_NAMESPACE}
            for label in self._NAMESPACE_LABELS:
                rows = self.neo4j.execute(
                    f"MATCH (n:{label}) WITH coalesce(n.namespace, n.group_id) AS v "
                    "WHERE v IS NOT NULL RETURN DISTINCT v LIMIT 1000",
                    params={},
                )
                values.update(str(r["v"]) for r in rows if r.get("v") is not None)
            similar = sorted(v for v in values if v != namespace and v.strip().casefold() == key)
        return {"namespace": namespace, "known": known, "similar": similar}

    def fetch_memories_by_scope(
        self, scope: str, limit: int = 10, *, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Return memory nodes filtered by scope; a blank or omitted namespace reads every one."""

        safe_limit = max(1, min(limit, 50))
        native = self._dialect.native
        where = [
            "(n:Entity OR n:Episodic)",
            "n.scope = $scope",
            # Captured chat messages, project-scan structure rows and legacy raw-capture copies
            # are not memories (#898); their Graphiti copies are dropped below.
            non_structural_memory_cypher("n"),
            # Blank rows kept by erases from before erase markers existed have no marker to check.
            EPISODE_NOT_ERASED,
            "NOT coalesce(n['raw_capture'], false)",
            *([] if native else [default_recall_visibility_cypher("n", native=False)]),
        ]
        params: dict[str, Any] = {"scope": scope, "limit": safe_limit}
        clean_namespace = str(namespace).strip() if namespace is not None else ""
        if clean_namespace:
            where.append(tenant_scope_cypher("n"))
        # The queue-twin fragment reads the tenant params even when no namespace is given.
        params.update(tenant_scope_params(clean_namespace or None))
        builder = Cypher().match("(n)").where(*where)
        if native:
            builder.with_clause(
                f"n, ({default_recall_visibility_cypher('n', native=True)}) AS _vis"
            ).where("_vis")
        # Erased rows (marker or active namespace fence) must not consume a page slot.
        builder.raw(row_erasure_gate_cypher("n", "n"))
        builder.raw(startup_queue_twin_erasure_cypher())
        builder.raw(startup_queue_twin_drop_cypher())
        query = (builder
            .with_clause(f"n, {memory_recency_cypher(native=native)} AS recency")
            .return_fields(MEMORY_RETURN_FIELDS)
            .order_by("recency IS NOT NULL DESC, recency DESC, n.uuid")
            .limit()
            .build())
        return self.neo4j.execute(query, params=params)

    def fetch_memories_by_type(
        self, memory_type: str, limit: int = 10, *, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Return entity memories filtered by type; a blank or omitted namespace reads every one."""

        safe_limit = max(1, min(limit, 50))
        native = self._dialect.native
        where = [
            "n.type = $memory_type",
            # Structure rows and raw-capture copies are not memories (#898).
            non_structural_memory_cypher("n"),
            "NOT coalesce(n['raw_capture'], false)",
            *([] if native else [default_recall_visibility_cypher("n", native=False)]),
        ]
        params: dict[str, Any] = {"memory_type": memory_type, "limit": safe_limit}
        if namespace is not None and str(namespace).strip():
            where.append(tenant_scope_cypher("n"))
            params.update(tenant_scope_params(str(namespace).strip()))
        builder = Cypher().match("(n:Entity)").where(*where)
        if native:
            builder.with_clause(
                f"n, ({default_recall_visibility_cypher('n', native=True)}) AS _vis"
            ).where("_vis")
        # Erased rows (marker or active namespace fence) must not consume a page slot.
        builder.raw(row_erasure_gate_cypher("n", "n"))
        query = (builder
            .with_clause(f"n, {memory_recency_cypher(native=native)} AS recency")
            .return_fields(MEMORY_RETURN_FIELDS)
            .order_by("recency IS NOT NULL DESC, recency DESC, n.uuid")
            .limit()
            .build())
        return self.neo4j.execute(query, params=params)
