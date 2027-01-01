"""Erasure derived preview and episode embedding backfill listings.

Part of EpisodeLifecycleRepository; composed by menhir.infrastructure.episode_lifecycle.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from menhir.domain.structural_memory import non_structural_memory_cypher

if TYPE_CHECKING:
    from collections.abc import Mapping

    from menhir.infrastructure.graph_backend import GraphBackend


class EpisodeEmbeddingMixin:
    """Erasure derived preview and episode embedding backfill listings."""

    def _graph_backend(self) -> GraphBackend:
        from menhir.infrastructure.graph_backend import build_graph_backend

        return getattr(self, "_backend", None) or build_graph_backend(self.neo4j)

    def namespace_erasure_epochs(self) -> list[tuple[str, int]]:
        """See ``MemoryGraphAdapter.namespace_erasure_epochs``."""
        return self._graph_backend().namespace_erasure_epochs()

    def readable_ids(self, ids: list[str], *, since: Mapping[str, int] | None) -> set[str]:
        """See ``MemoryGraphAdapter.readable_ids``."""
        return self._graph_backend().readable_ids(ids, since=since)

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
                   (coalesce(e.is_self, false)
                    OR EXISTS {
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
        return self._graph_backend().list_episodes_missing_content_embedding(
            namespace=namespace,
            model=model,
            after_uuid=after_uuid,
            ready_only=ready_only,
            settled_only=settled_only,
            max_failures=max_failures,
            limit=max(1, min(limit, 500)),
        )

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
        return self._graph_backend().list_episodes_needing_reembed(
            list(namespaces),
            model=model,
            uuids=list(uuids) if uuids is not None else None,
            after_uuid=after_uuid,
            limit=max(1, min(int(limit), 1000)),
        )

    def reembed_scope_state(self, namespaces: list[str]) -> dict[str, dict[str, int]]:
        """Per namespace: active erasure ops and queue episodes a worker may still embed."""
        return self._graph_backend().reembed_scope_state(list(namespaces))
