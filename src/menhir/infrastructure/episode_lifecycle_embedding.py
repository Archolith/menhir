"""Erasure derived preview and episode embedding backfill listings.

Part of EpisodeLifecycleRepository; composed by menhir.infrastructure.episode_lifecycle.
"""

from __future__ import annotations

from typing import Any

from menhir.domain.namespace import (
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.domain.secret_scrub import SOURCE_EMBEDDING_INPUT_VERSION
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.episode_lifecycle_core import (
    SOURCE_EMBEDDING_FAILURE_COOLDOWN,
    VECTOR_RECEIPT_CURRENT_CYPHER,
    source_embedding_population_cypher,
)


class EpisodeEmbeddingMixin:
    """Erasure derived preview and episode embedding backfill listings."""

    def erasure_derived_preview(
        self, erased_uuids: list[str], *, twin_found: bool | None = None
    ) -> dict[str, Any]:
        """Classify the derived facts/entities an erasure of ``erased_uuids`` would touch (read-only).

        Mirrors the cascade's derived cleanup. ``erased_uuids[0]`` is the queue node.
        ``twin_found`` says whether a Graphiti twin was resolved; when None it is inferred as
        ``len(erased_uuids) > 1``. ``twin_missing`` is a READY queue node with no resolved episode
        and no twin: its derived content cannot be traced.
        """
        erased = [str(u) for u in erased_uuids if u]
        out: dict[str, Any] = {
            "entities_delete": [],
            "entities_flag": [],
            "edges_delete": [],
            "edges_flag": [],
            "unknown_provenance": 0,
            "twin_missing": False,
        }
        if not erased:
            return out
        edge_rows = self.neo4j.execute(
            """
            MATCH (:Entity)-[fe:RELATES_TO]->(:Entity)
            WHERE fe.fact IS NOT NULL
              AND any(u IN coalesce(fe.episodes, []) WHERE u IN $erased_uuids)
            RETURN coalesce(fe.uuid, elementId(fe)) AS uuid,
                   size([u IN coalesce(fe.episodes, []) WHERE NOT u IN $erased_uuids]) AS remaining
            """,
            params={"erased_uuids": erased},
        )
        for row in edge_rows or []:
            key = "edges_flag" if int(row.get("remaining") or 0) > 0 else "edges_delete"
            out[key].append(str(row["uuid"]))
        entity_rows = self.neo4j.execute(
            """
            MATCH (t:Episodic)-[:MENTIONS|RETENTION_SOURCE]->(e:Entity)
            WHERE t.uuid IN $erased_uuids
              AND NOT (coalesce(e.is_view, false)
                       OR coalesce(e.is_quantstate, false)
                       OR e.view_kind IS NOT NULL)
              AND NOT coalesce(e.is_artifact, false)
              AND coalesce(e.type, '') <> 'TEMPORAL'
              AND ("""
            + non_structural_memory_cypher("e")
            + """)
              AND NOT e.uuid IN $erased_uuids
            WITH DISTINCT e
            RETURN e.uuid AS uuid,
                   EXISTS {
                       MATCH (e)-[r:RELATES_TO]-(:Entity)
                       WHERE r.fact IS NOT NULL AND size(coalesce(r.episodes, [])) = 0
                   } AS unknown,
                   (EXISTS {
                       MATCH (o:Episodic)-[:MENTIONS|RETENTION_SOURCE]->(e)
                       WHERE NOT o.uuid IN $erased_uuids
                   } OR EXISTS {
                       MATCH (e)-[r2:RELATES_TO]-(:Entity)
                       WHERE r2.fact IS NOT NULL
                         AND any(u IN coalesce(r2.episodes, []) WHERE NOT u IN $erased_uuids)
                   }) AS shared
            """,
            params={"erased_uuids": erased},
        )
        for row in entity_rows or []:
            if row.get("unknown"):
                out["unknown_provenance"] += 1
            elif row.get("shared"):
                out["entities_flag"].append(str(row["uuid"]))
            else:
                out["entities_delete"].append(str(row["uuid"]))
        if twin_found is None:
            twin_found = len(erased) > 1
        if not twin_found:
            head = self.neo4j.execute(
                """
                MATCH (n:Episodic {uuid: $uuid})
                WHERE n.processing_state = 'READY' AND n.resolved_episode_uuid IS NULL
                  // verbatim_skipped/store_only rows are READY with no twin by design; only a
                  // row that recorded extracted data but lost its link is untraceable.
                  AND (coalesce(toInteger(n.enriched_nodes_touched), 0) > 0
                       OR coalesce(toInteger(n.enriched_edges_touched), 0) > 0)
                RETURN count(n) AS n
                """,
                params={"uuid": erased[0]},
            )
            out["twin_missing"] = bool(head and int(head[0].get("n") or 0) > 0)
        return out

    def list_episodes_missing_content_embedding(
        self,
        namespace: str | None = None,
        limit: int = 100,
        *,
        after_uuid: str | None = None,
        model: str | None = None,
        ready_only: bool = False,
        settled_only: bool = False,
        max_failures: int | None = None,
    ) -> list[dict[str, object]]:
        """Page through Menhir `:Episodic` nodes that need a content embedding.

        ``max_failures`` (opt-in, #921) skips episodes whose ``source_embedding_failures`` count has
        reached it, so a repair job's repeatedly failing rows stop heading every run's listing. An
        excluded episode is listed again once its last failure is older than
        ``SOURCE_EMBEDDING_FAILURE_COOLDOWN``, so a transient fault never excludes it for good.

        Needs one = no embedding yet, or (with ``model``) an embedding stamped by a different
        model. ``ready_only`` keeps only finished (READY) episodes: the ingest step is still ahead
        of PENDING/ENRICHING ones. ``settled_only`` keeps READY and FAILED ones: a FAILED episode
        is recallable through the source-memory lane too (#662), and terminal failures are never
        re-run by the retry job. Blank content is excluded IN the query and paging is by an exclusive ``after_uuid``
        cursor (``ORDER BY n.uuid``), so a page is short only at the true end and rows a caller
        skips are never re-listed ahead of the rest (audit F1).

        Same predicates as the source-memory read query: the shared structural and
        visibility predicates, the shared `tenant_scope_cypher` tenancy predicate ('' and
        'default' are the same silo; None is unscoped), `menhir_queue_episode_cypher` (only
        Menhir's own queue nodes -- never Graphiti's episodes, which the schema migration also
        stamps with `processing_state`, #215), and the guard that excludes erase tombstones -- so
        the backfill writes embeddings only for episodes the recall lane would ever
        surface. Idempotent by construction: a node gains `content_embedding` and
        drops out of this listing.
        """
        safe_limit = max(1, min(limit, 500))
        if isinstance(self.neo4j, FalkorLiteRepository):
            from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
                list_episodes_missing_content_embedding_falkor,
            )

            return list_episodes_missing_content_embedding_falkor(
                self.neo4j,
                population_clauses=source_embedding_population_cypher(),
                namespace=namespace,
                model=model,
                after_uuid=after_uuid,
                ready_only=ready_only,
                settled_only=settled_only,
                max_failures=max_failures,
                failure_cooldown_s=3600.0,
                limit=safe_limit,
            )
        where = [
            *source_embedding_population_cypher(),
            "(n.content_embedding IS NULL OR ($model IS NOT NULL"
            " AND coalesce(n.content_embedding_model, '') <> $model))",
            "($after_uuid IS NULL OR n.uuid > $after_uuid)",
            "($ready_only = false OR n.processing_state = 'READY')",
            "($settled_only = false OR n.processing_state IN ['READY', 'FAILED'])",
            "($max_failures IS NULL OR coalesce(n.source_embedding_failures, 0) < $max_failures"
            " OR n.source_embedding_last_failed_at < datetime() - duration($failure_cooldown))",
        ]
        params: dict[str, Any] = {
            "limit": safe_limit,
            "after_uuid": after_uuid,
            "model": model,
            "ready_only": bool(ready_only),
            "settled_only": bool(settled_only),
            "max_failures": max_failures,
            "failure_cooldown": SOURCE_EMBEDDING_FAILURE_COOLDOWN,
            **tenant_scope_params(namespace),
        }
        where.append(tenant_scope_cypher("n"))
        rows = self._execute(
            f"""
            MATCH (n)
            WHERE {" AND ".join(where)}
            RETURN n.uuid AS uuid, n.content AS content
            ORDER BY n.uuid
            LIMIT $limit
            """,
            params=params,
        )
        return list(rows)

    def list_episodes_needing_reembed(
        self,
        namespaces: list[str],
        *,
        model: str,
        uuids: list[str] | None = None,
        after_uuid: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, object]]:
        """Settled episodes in scope whose vector is not current for ``model`` (ADR 0011 repair).

        Current means a vector from ``model`` with a current receipt, the same test snapshot
        coverage counts as complete. Scope is keyed like the erasure fence. ``uuids`` restricts
        the listing to an approved target set. Each row carries ``content_embedding_at`` so the
        write can be conditioned on the vector that was listed.
        """
        if not model:
            raise ValueError("a re-embed listing needs a resolved embedder model")
        if isinstance(self.neo4j, FalkorLiteRepository):
            from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
                list_episodes_needing_reembed_falkor,
            )

            return list_episodes_needing_reembed_falkor(
                self.neo4j,
                population_clauses=source_embedding_population_cypher(),
                namespaces=list(namespaces),
                model=model,
                uuids=list(uuids) if uuids is not None else None,
                after_uuid=after_uuid,
                limit=max(1, min(int(limit), 1000)),
            )
        rows = self.neo4j.execute(
            f"""
            MATCH (n)
            WHERE {" AND ".join(source_embedding_population_cypher())}
              AND {fence_key_cypher("n")} IN $namespaces
              AND n.processing_state IN ['READY', 'FAILED']
              AND ($uuids IS NULL OR n.uuid IN $uuids)
              AND ($after_uuid IS NULL OR n.uuid > $after_uuid)
              AND NOT (coalesce(size(n.content_embedding), 0) > 0
                       AND coalesce(n.content_embedding_model, '') = $model
                       AND {VECTOR_RECEIPT_CURRENT_CYPHER})
            RETURN n.uuid AS uuid, n.content AS content, {fence_key_cypher("n")} AS namespace,
                   toString(n.content_embedding_at) AS content_embedding_at
            ORDER BY n.uuid
            LIMIT $limit
            """,
            params={
                "namespaces": list(namespaces),
                "model": model,
                "uuids": list(uuids) if uuids is not None else None,
                "after_uuid": after_uuid,
                "limit": max(1, min(int(limit), 1000)),
                "embedding_version": SOURCE_EMBEDDING_INPUT_VERSION,
            },
            timeout_s=60.0,
        )
        return list(rows)

    def reembed_scope_state(self, namespaces: list[str]) -> dict[str, dict[str, int]]:
        """Per namespace: active erasure ops and queue episodes a worker may still embed."""
        if isinstance(self.neo4j, FalkorLiteRepository):
            from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
                reembed_scope_state_falkor,
            )

            return reembed_scope_state_falkor(self.neo4j, namespaces)
        rows = self.neo4j.execute(
            f"""
            UNWIND $namespaces AS namespace
            OPTIONAL MATCH (f:EvidenceNamespaceFence {{namespace_key: namespace}})
            WITH namespace, coalesce(size(f.erasing_ops), 0) AS erasing
            CALL (namespace) {{
                MATCH (n:Episodic)
                WHERE {menhir_queue_episode_cypher()}
                  AND n.processing_state IN ['PENDING', 'ENRICHING']
                  AND {fence_key_cypher("n")} = namespace
                RETURN count(n) AS in_flight
            }}
            RETURN namespace, erasing, in_flight
            """,
            params={"namespaces": list(namespaces)},
            timeout_s=60.0,
        )
        return {
            str(row["namespace"]): {
                "erasing": int(row["erasing"]),
                "in_flight": int(row["in_flight"]),
            }
            for row in rows
        }
