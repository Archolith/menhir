"""Part of MemoryQueryRepository: Derived-rederive repair queue reads and writes.

Composed by menhir.infrastructure.memory_queries.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from typing import Any

from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
from menhir.infrastructure.cypher import EPISODE_NOT_ERASED, EPISODE_NOT_MARKED
from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J, CypherDialect
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.erasure_receipts import Store
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.memory_queries_core import MemoryQueryBase
from menhir.infrastructure.publish_fence import execute_copy_fenced

#: Maximum valid source episodes returned for one re-derive item (#201). Blocked and
#: empty/NULL-content episodes are filtered out in Cypher before this bound, so they
#: cannot shadow valid ones; when more valid sources exist than the bound, the load
#: reports ``sources_truncated`` instead of silently dropping the excess.
MAX_REDERIVE_SOURCES = 200


def _source_time(row: dict[str, Any]) -> str | None:
    """Stored ``valid_at``/``created_at`` string for a source row, or None."""
    value = row.get("source_time")
    if value is None:
        value = row.get("valid_at") or row.get("created_at")
    return str(value) if value else None


def _row_blocked(row: dict[str, Any]) -> bool:
    """True when a source row reports a blocked (fenced/erased/marker) episode."""
    if bool(row.get("blocked")) or bool(row.get("any_blocked")):
        return True
    count = row.get("blocked_count")
    return count is not None and int(count or 0) > 0


class DerivedRederiveMixin(MemoryQueryBase):
    """Derived-rederive repair queue reads and writes."""

    def list_pending_derived_rederive(self, limit: int) -> list[dict[str, Any]]:
        """Pending DerivedRederiveRepair nodes, oldest first; a deferred one goes behind the rest.

        ``deferred_at`` is set when a provider fault stopped the batch on that repair (#874), so
        one item whose call always times out cannot stop every run at the head of the queue.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).list_pending_derived_rederive(limit)

    def load_derived_rederive_item(
        self, item_kind: str, item_uuid: str, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Snapshot a flagged item plus its remaining source episode contents.

        Returns None when the item no longer exists (or lies outside ``namespace``, when given).
        ``episodes`` is the CAS token (with ``flagged_at``); ``sources`` is the content of the
        remaining source episodes, with ``source_times`` aligned to it (each source episode's
        stored ``valid_at`` or ``created_at`` string, or None). Blocked and empty/NULL-content
        episodes are filtered out in Cypher before the ``MAX_REDERIVE_SOURCES`` bound; when more
        valid sources exist than the bound, ``sources_truncated`` is True. ``fence_key``/``epoch``
        are the item's namespace fence and its erasure epoch read before the content (pass both to
        ``apply_derived_rederive``); ``fenced`` is true when an erase is in flight or has sealed a
        cited episode, in which case ``sources`` is empty and nothing may be rewritten or deleted.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).load_derived_rederive_item(
            item_kind, item_uuid, namespace
        )

    def _rederive_item_row(
        self, item_kind: str, item_uuid: str, namespace: str | None, dialect: CypherDialect
    ) -> dict[str, Any] | None:
        """The flagged item's own row (its text, its sources, its fence key), or None."""
        edge_match = self._rederive_edge_match(dialect)
        name_expr = "(" + " + ".join([
            "coalesce(startNode(r).name, '?')", "' '",
            "coalesce(r.name, 'RELATES_TO')", "' '",
            "coalesce(endNode(r).name, '?')",
        ]) + ")"
        item_params: dict[str, Any] = {"item_uuid": item_uuid, **tenant_scope_params(namespace)}
        if item_kind == "fact":
            rows = self.neo4j.execute(
                edge_match
                + f" AND {tenant_scope_cypher('r')} "
                + f"""
                RETURN coalesce(r['rederive_pending'], false) AS pending,
                       toString(r['rederive_flagged_at']) AS flagged_at,
                       coalesce(r.episodes, []) AS episodes, r.fact AS text,
                       {name_expr} AS name,
                       {fence_key_cypher('r')} AS fence_key
                LIMIT 1
                """,
                params=item_params,
            )
        else:
            rows = self.neo4j.execute(
                f"""
                MATCH (e:Entity {{uuid: $item_uuid}})
                WHERE {tenant_scope_cypher('e')}
                RETURN coalesce(e['rederive_pending'], false) AS pending,
                       toString(e['rederive_flagged_at']) AS flagged_at,
                       [(ep:Episodic)-[:MENTIONS|RETENTION_SOURCE]->(e) | ep.uuid] AS episodes,
                       e.summary AS text, e.name AS name,
                       {fence_key_cypher('e')} AS fence_key
                LIMIT 1
                """,
                params=item_params,
            )
        return dict(rows[0]) if rows else None

    def _load_derived_rederive_item_impl(
        self, item_kind: str, item_uuid: str, namespace: str | None = None, *, native: bool = False
    ) -> dict[str, Any] | None:
        dialect = FALKOR if native else NEO4J
        row = self._rederive_item_row(item_kind, item_uuid, namespace, dialect)
        if row is None:
            return None
        fence_key = str(row.get("fence_key") or "default")
        # Epoch first, content after: an erase that seals later either moves the epoch (the apply
        # refuses) or shows up in the content statement's own predicates below.
        fence_rows = self.neo4j.execute(
            """
            OPTIONAL MATCH (f:EvidenceNamespaceFence {namespace_key: $fence_key})
            RETURN coalesce(f.erasure_epoch, 0) AS epoch,
                   size(coalesce(f.erasing_ops, [])) AS erasing_ops
            """,
            params={"fence_key": fence_key},
        )
        fence_row = dict(fence_rows[0]) if fence_rows else {}
        epoch = int(fence_row.get("epoch") or 0)
        fenced = int(fence_row.get("erasing_ops") or 0) > 0
        episodes_raw = [str(u) for u in (row.get("episodes") or [])]
        episodes = list(dict.fromkeys(str(u) for u in (row.get("episodes") or []) if u))
        sources: list[str] = []
        source_times: list[str | None] = []
        sources_truncated = False
        if episodes and not fenced:
            # Cited episodes are confined to the item's own silo. Blocked (sealed, erased or
            # tombstoned, or an erase in flight on the fence) and empty/NULL-content episodes are
            # filtered out in Cypher BEFORE the bound, so they cannot shadow valid sources (#201).
            # A separate blocked probe over every cited episode preserves the fence contract: any
            # blocked source fences the whole item (``fenced`` with no sources), so the job defers
            # instead of rewriting, deleting or blanking on top of an erase.
            if native:
                marker_lookup = (
                    "OPTIONAL MATCH (_em:ErasureMarker {subject_uuid: n.uuid}) "
                    "WITH n, f, count(_em) AS _marks "
                )
                marked_expr = "_marks > 0"
            else:
                marker_lookup = ""
                marked_expr = f"NOT ({EPISODE_NOT_MARKED})"
            blocked_expr = (
                f"(coalesce(size(f.erasing_ops), 0) > 0 OR NOT ({EPISODE_NOT_ERASED}) "
                f"OR {marked_expr})"
            )
            source_params: dict[str, Any] = {
                "episodes": episodes,
                "fence_key": fence_key,
                "source_limit": MAX_REDERIVE_SOURCES + 1,
                **tenant_scope_params(fence_key),
            }
            source_rows = self.neo4j.execute(
                f"""
                MATCH (n:Episodic)
                WHERE n.uuid IN $episodes AND {tenant_scope_cypher('n')}
                OPTIONAL MATCH (f:EvidenceNamespaceFence {{namespace_key: $fence_key}})
                {marker_lookup}
                WITH n, {blocked_expr} AS blocked
                WHERE NOT blocked AND n.content IS NOT NULL AND n.content <> ''
                RETURN n.uuid AS uuid, blocked AS blocked, n.content AS content,
                       toString(coalesce(n.valid_at, n.created_at)) AS source_time
                ORDER BY n.uuid
                LIMIT $source_limit
                """,
                params=source_params,
            )
            blocked_rows = self.neo4j.execute(
                f"""
                MATCH (n:Episodic)
                WHERE n.uuid IN $episodes AND {tenant_scope_cypher('n')}
                OPTIONAL MATCH (f:EvidenceNamespaceFence {{namespace_key: $fence_key}})
                {marker_lookup}
                WITH n, {blocked_expr} AS blocked
                RETURN blocked AS blocked
                ORDER BY blocked DESC
                LIMIT 1
                """,
                params={
                    "episodes": episodes,
                    "fence_key": fence_key,
                    **tenant_scope_params(fence_key),
                },
            )
            if any(_row_blocked(s) for s in source_rows) or any(
                _row_blocked(s) for s in blocked_rows
            ):
                fenced = True
            else:
                pairs = [
                    (str(s.get("content")), _source_time(s))
                    for s in source_rows
                    if s.get("content")
                ]
                if len(pairs) > MAX_REDERIVE_SOURCES:
                    sources_truncated = True
                    pairs = pairs[:MAX_REDERIVE_SOURCES]
                sources = [content for content, _time in pairs]
                source_times = [time for _content, time in pairs]
        # The item's own text was read before the epoch. An erase that ran in between changed it, so
        # a changed or missing row defers the item instead of pairing old text with the new epoch.
        if not fenced and row != self._rederive_item_row(
            item_kind, item_uuid, namespace, dialect
        ):
            fenced, sources, source_times = True, [], []
        result: dict[str, Any] = {
            "pending": bool(row.get("pending")),
            "flagged_at": row.get("flagged_at"),
            "episodes": episodes,
            "episodes_raw": episodes_raw if item_kind == "fact" else episodes,
            "text": row.get("text"),
            "name": row.get("name"),
            "sources": sources,
            "source_times": source_times,
            "fence_key": fence_key,
            "epoch": epoch,
            "fenced": fenced,
        }
        if sources_truncated:
            result["sources_truncated"] = True
        return result

    def apply_derived_rederive(
        self,
        *,
        repair_key: str,
        item_kind: str,
        item_uuid: str,
        flagged_at: str | None,
        episodes: Sequence[str],
        new_text: str | None,
        delete: bool = False,
        embedding: Sequence[float] | None = None,
        embedding_missing: bool = False,
        reembed: bool = False,
        namespace: str | None = None,
        fence_key: str | None = None,
        read_epoch: int,
    ) -> bool:
        """CAS write of a re-derive result; True only when it applied.

        Applies only if the item still has ``rederive_pending`` with the same
        ``rederive_flagged_at`` and the same source-episode set the caller read. The
        ``rederive_flagged_at`` compare is NULL-safe (#204): a NULL stored value matches a
        ``None``/``''`` ``flagged_at`` param. The repair node is finished in the same statement
        ('done', or 'deleted' for a deleted fact edge).

        Runs under G-copy (``execute_copy_fenced``): ``fence_key``/``read_epoch`` are the loaded
        item's, and the write is refused (``CopyFenced`` raised, nothing written) when an erase
        touched the namespace since, an erase is in flight, or a cited episode is sealed.
        ``namespace`` scopes the item match as the load did.

        ``embedding_missing`` (fact rewrite whose embedder failed, #1005): the rewrite applies but
        the repair becomes 'embed_pending' instead of 'done'. ``reembed`` writes only the
        embedding of an 'embed_pending' repair's fact, and only while the edge is unflagged and its
        fact still equals ``new_text``; the repair then becomes 'done'.
        """
        dialect = self._dialect
        clock = dialect.now("now")
        edge_match = self._rederive_edge_match(dialect) + f" AND {tenant_scope_cypher('r')}"
        params: dict[str, Any] = {
            "repair_key": repair_key,
            "item_uuid": item_uuid,
            "flagged_at": flagged_at,
            "episodes": list(episodes),
            "new_text": new_text,
            "embedding": list(embedding) if embedding is not None else None,
            "embedding_missing": bool(embedding_missing),
            **tenant_scope_params(namespace),
        }
        params.update(dialect.now_params("now"))
        edge_guard = (
            "coalesce(r['rederive_pending'], false) "
            "AND coalesce(toString(r['rederive_flagged_at']), '') = coalesce($flagged_at, '') "
            "AND coalesce(r.episodes, []) = $episodes"
        )
        # Falkor's cosine search needs a native Vectorf32 property, not a list (#1466).
        # Keep a missing embedding as null, so a failed rewrite clears the previous vector.
        fact_embedding = dialect.vector("$embedding") if embedding is not None else "$embedding"
        if item_kind == "fact" and reembed:
            if embedding is None:
                return False
            query = (
                "MATCH (rr:DerivedRederiveRepair {repair_key: $repair_key}) "
                "WHERE rr.status = 'embed_pending' "
                + edge_match
                + " AND NOT coalesce(r['rederive_pending'], false) AND r.fact = $new_text "
                f"SET r.fact_embedding = {fact_embedding}, rr.status = 'done', rr.finished_at = {clock} "
                "RETURN count(r) AS c"
            )
        elif item_kind == "fact" and delete:
            query = (
                "MATCH (rr:DerivedRederiveRepair {repair_key: $repair_key}) "
                + edge_match
                + f" AND {edge_guard} "
                f"SET rr.status = 'deleted', rr.finished_at = {clock} "
                "WITH r, rr DELETE r RETURN count(rr) AS c"
            )
        elif item_kind == "fact":
            query = (
                "MATCH (rr:DerivedRederiveRepair {repair_key: $repair_key}) "
                + edge_match
                + f" AND {edge_guard} "
                f"SET r.fact = $new_text, r.fact_embedding = {fact_embedding}, "
                + self._REDERIVE_CLEAR.format(v="r")
                + ", rr.status = CASE WHEN $embedding_missing THEN 'embed_pending' ELSE 'done' END, "
                f"rr.finished_at = CASE WHEN $embedding_missing THEN null ELSE {clock} END "
                "RETURN count(r) AS c"
            )
        else:
            query = (
                "MATCH (rr:DerivedRederiveRepair {repair_key: $repair_key}) "
                "MATCH (e:Entity {uuid: $item_uuid}) "
                f"WHERE {tenant_scope_cypher('e')} "
                "AND coalesce(e['rederive_pending'], false) "
                "AND coalesce(toString(e['rederive_flagged_at']), '') = coalesce($flagged_at, '') "
                "WITH rr, e, [(ep:Episodic)-[:MENTIONS|RETENTION_SOURCE]->(e) | ep.uuid] AS cur "
                "WHERE all(x IN cur WHERE x IN $episodes) AND all(x IN $episodes WHERE x IN cur) "
                "SET e.summary = $new_text, "
                + self._REDERIVE_CLEAR.format(v="e")
                + f", rr.status = 'done', rr.finished_at = {clock} "
                "RETURN count(e) AS c"
            )

        def work(tx: Store) -> bool:
            rows = tx.execute(query, params)
            return bool(rows) and int(rows[0].get("c") or 0) > 0

        if fence_key is None and item_kind == "fact":
            # No loaded key: fencing 'default' would check the wrong namespace. Read the edge's own
            # key with the same (namespace-scoped) match the write uses.
            found = self.neo4j.execute(
                edge_match + f" RETURN {fence_key_cypher('r')} AS fence_key LIMIT 1",
                params={"item_uuid": item_uuid, **tenant_scope_params(namespace)},
            )
            if not found:
                return False
            fence_key = str(dict(found[0]).get("fence_key") or "default")

        return bool(
            execute_copy_fenced(
                self.neo4j,
                fence_key,
                read_epoch,
                list(episodes),
                work,
                key_from_uuid=item_uuid if item_kind != "fact" else None,
                repairs_flagged=True,
            )
        )

    def mark_derived_rederive_status(self, repair_key: str, status: str) -> bool:
        """Set a pending (or embed_pending) repair's terminal status (e.g. 'obsolete' when the
        item is gone)."""
        dialect = self._dialect
        clock = dialect.now("now")
        params: dict[str, Any] = {"repair_key": repair_key, "status": status}
        params.update(dialect.now_params("now"))
        rows = self.neo4j.execute(
            f"""
            MATCH (rr:DerivedRederiveRepair {{repair_key: $repair_key}})
            WHERE rr.status IN ['pending', 'embed_pending']
            SET rr.status = $status, rr.finished_at = {clock}
            RETURN count(rr) AS c
            """,
            params=params,
        )
        return bool(rows) and int(rows[0].get("c") or 0) > 0

    def defer_derived_rederive(self, repair_key: str) -> bool:
        """Move a pending (or embed_pending) repair behind the rest of its queue without spending
        an attempt (#874)."""
        dialect = self._dialect
        clock = dialect.now("now")
        params: dict[str, Any] = {"repair_key": repair_key}
        params.update(dialect.now_params("now"))
        rows = self.neo4j.execute(
            f"""
            MATCH (rr:DerivedRederiveRepair {{repair_key: $repair_key}})
            WHERE rr.status IN ['pending', 'embed_pending']
            SET rr.deferred_at = {clock}
            RETURN count(rr) AS c
            """,
            params=params,
        )
        return bool(rows) and int(rows[0].get("c") or 0) > 0

    def list_embed_pending_derived_rederive(self, limit: int) -> list[dict[str, Any]]:
        """Rewritten facts whose embedding failed (#1005), oldest first, deferred ones last.

        Each row carries the repair's ``namespace`` so the re-embed stays inside it.
        """
        rows = self.neo4j.execute(
            """
            MATCH (rr:DerivedRederiveRepair)
            WHERE rr.status = 'embed_pending'
            RETURN rr.repair_key AS repair_key, rr.item_uuid AS item_uuid,
                   rr.item_kind AS item_kind, rr.namespace AS namespace
            ORDER BY coalesce(rr.deferred_at, rr.created_at) ASC, rr.repair_key ASC
            LIMIT $limit
            """,
            params={"limit": int(limit)},
        )
        return [dict(row) for row in rows]

    def requeue_failed_derived_rederive(
        self, cooldown_days: float, limit: int, max_requeues: int
    ) -> list[dict[str, Any]]:
        """Move up to ``limit`` 'failed' repairs whose last attempt is older than the cooldown back
        to 'pending' with attempts reset (#1005). Requeued repairs go behind the pending queue. A
        repair already requeued ``max_requeues`` times stays 'failed'.

        Only the repair node changes; the repair key (erasure replay reads it by prefix) is kept.
        """
        dialect = self._dialect
        cooldown_s = int(float(cooldown_days) * 86400)
        clock = dialect.now("now")
        cutoff_expr = dialect.now_shifted("cooldown_s", param="cutoff", later=False)
        params: dict[str, Any] = {
            "cooldown_s": cooldown_s,
            "limit": int(limit),
            "max_requeues": int(max_requeues),
        }
        if dialect.native:
            now = datetime.now(UTC)
            params["now"] = encode_instant(now)
            params["cutoff"] = encode_instant(now - timedelta(seconds=cooldown_s))
        rows = self.neo4j.execute(
            f"""
            MATCH (rr:DerivedRederiveRepair)
            WHERE rr.status = 'failed'
              AND coalesce(rr.requeue_count, 0) < $max_requeues
              AND coalesce(rr.last_attempt_at, rr.created_at) < {cutoff_expr}
            WITH rr
            ORDER BY coalesce(rr.last_attempt_at, rr.created_at) ASC, rr.repair_key ASC
            LIMIT $limit
            SET rr.status = 'pending', rr.attempts = 0, rr.deferred_at = {clock},
                rr.requeued_at = {clock}, rr.requeue_count = coalesce(rr.requeue_count, 0) + 1
            RETURN rr.repair_key AS repair_key, rr.item_kind AS item_kind,
                   rr.last_error AS last_error, rr.requeue_count AS requeue_count
            """,
            params=params,
        )
        return [dict(row) for row in rows]

    def record_derived_rederive_embed_failure(
        self, repair_key: str, error_class: str, max_attempts: int
    ) -> str | None:
        """Count an item-specific re-embed failure of an 'embed_pending' repair (#1005) and move it
        behind that queue; 'embed_failed' at the cap (the fact keeps its text, with no vector)."""
        dialect = self._dialect
        clock = dialect.now("now")
        params: dict[str, Any] = {
            "repair_key": repair_key,
            "error_class": str(error_class)[:80],
            "max_attempts": int(max_attempts),
        }
        params.update(dialect.now_params("now"))
        rows = self.neo4j.execute(
            f"""
            MATCH (rr:DerivedRederiveRepair {{repair_key: $repair_key}})
            WHERE rr.status = 'embed_pending'
            WITH rr, coalesce(rr.embed_attempts, 0) + 1 AS n
            SET rr.embed_attempts = n, rr.last_error = $error_class, rr.deferred_at = {clock},
                rr.status = CASE WHEN n >= $max_attempts THEN 'embed_failed' ELSE 'embed_pending' END,
                rr.finished_at = CASE WHEN n >= $max_attempts THEN {clock} ELSE rr.finished_at END
            RETURN rr.status AS status
            """,
            params=params,
        )
        return str(rows[0]["status"]) if rows else None

    def record_derived_rederive_failure(
        self, repair_key: str, error_class: str, max_attempts: int
    ) -> str | None:
        """Count a failed attempt (error class only, never content); 'failed' at the cap."""
        dialect = self._dialect
        clock = dialect.now("now")
        params: dict[str, Any] = {
            "repair_key": repair_key,
            "error_class": str(error_class)[:80],
            "max_attempts": int(max_attempts),
        }
        params.update(dialect.now_params("now"))
        rows = self.neo4j.execute(
            f"""
            MATCH (rr:DerivedRederiveRepair {{repair_key: $repair_key}})
            WHERE rr.status = 'pending'
            WITH rr, coalesce(rr.attempts, 0) + 1 AS n
            SET rr.attempts = n, rr.last_error = $error_class,
                rr.last_attempt_at = {clock},
                rr.status = CASE WHEN n >= $max_attempts THEN 'failed' ELSE 'pending' END
            RETURN rr.status AS status
            """,
            params=params,
        )
        return str(rows[0]["status"]) if rows else None
