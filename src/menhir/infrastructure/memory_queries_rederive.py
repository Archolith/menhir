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

from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.memory_queries_core import MemoryQueryBase


class DerivedRederiveMixin(MemoryQueryBase):
    """Derived-rederive repair queue reads and writes."""

    def list_pending_derived_rederive(self, limit: int) -> list[dict[str, Any]]:
        """Pending DerivedRederiveRepair nodes, oldest first; a deferred one goes behind the rest.

        ``deferred_at`` is set when a provider fault stopped the batch on that repair (#874), so
        one item whose call always times out cannot stop every run at the head of the queue.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).list_pending_derived_rederive(limit)

    def load_derived_rederive_item(self, item_kind: str, item_uuid: str) -> dict[str, Any] | None:
        """Snapshot a flagged item plus its remaining source episode contents.

        Returns None when the item no longer exists. ``episodes`` is the CAS token (with
        ``flagged_at``); ``sources`` is the content of the remaining source episodes.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).load_derived_rederive_item(item_kind, item_uuid)

    def _load_derived_rederive_item_impl(
        self, item_kind: str, item_uuid: str, *, native: bool = False
    ) -> dict[str, Any] | None:
        edge_match = self._REDERIVE_EDGE_MATCH_NATIVE if native else self._REDERIVE_EDGE_MATCH
        if item_kind == "fact":
            rows = self.neo4j.execute(
                edge_match
                + """
                RETURN coalesce(r['rederive_pending'], false) AS pending,
                       toString(r['rederive_flagged_at']) AS flagged_at,
                       coalesce(r.episodes, []) AS episodes, r.fact AS text,
                       coalesce(startNode(r).name, '?') + ' ' + coalesce(r.name, 'RELATES_TO')
                           + ' ' + coalesce(endNode(r).name, '?') AS name
                LIMIT 1
                """,
                params={"item_uuid": item_uuid},
            )
        else:
            rows = self.neo4j.execute(
                """
                MATCH (e:Entity {uuid: $item_uuid})
                RETURN coalesce(e['rederive_pending'], false) AS pending,
                       toString(e['rederive_flagged_at']) AS flagged_at,
                       [(ep:Episodic)-[:MENTIONS|RETENTION_SOURCE]->(e) | ep.uuid] AS episodes,
                       e.summary AS text, e.name AS name
                LIMIT 1
                """,
                params={"item_uuid": item_uuid},
            )
        if not rows:
            return None
        row = dict(rows[0])
        episodes_raw = [str(u) for u in (row.get("episodes") or [])]
        episodes = list(dict.fromkeys(str(u) for u in (row.get("episodes") or []) if u))
        source_rows = (
            self.neo4j.execute(
                """
                MATCH (ep:Episodic)
                WHERE ep.uuid IN $episodes AND ep.content IS NOT NULL
                RETURN ep.uuid AS uuid, ep.content AS content
                ORDER BY ep.uuid
                LIMIT 20
                """,
                params={"episodes": episodes},
            )
            if episodes
            else []
        )
        return {
            "pending": bool(row.get("pending")),
            "flagged_at": row.get("flagged_at"),
            "episodes": episodes,
            "episodes_raw": episodes_raw if item_kind == "fact" else episodes,
            "text": row.get("text"),
            "name": row.get("name"),
            "sources": [str(s.get("content") or "") for s in source_rows if s.get("content")],
        }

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
    ) -> bool:
        """CAS write of a re-derive result; True only when it applied.

        Applies only if the item still has ``rederive_pending`` with the same
        ``rederive_flagged_at`` and the same source-episode set the caller read. The repair node
        is finished in the same statement ('done', or 'deleted' for a deleted fact edge).

        ``embedding_missing`` (fact rewrite whose embedder failed, #1005): the rewrite applies but
        the repair becomes 'embed_pending' instead of 'done'. ``reembed`` writes only the
        embedding of an 'embed_pending' repair's fact, and only while the edge is unflagged and its
        fact still equals ``new_text``; the repair then becomes 'done'.
        """
        dialect = self._dialect
        clock = dialect.now("now")
        edge_match = self._rederive_edge_match()
        params: dict[str, Any] = {
            "repair_key": repair_key,
            "item_uuid": item_uuid,
            "flagged_at": flagged_at,
            "episodes": list(episodes),
            "new_text": new_text,
            "embedding": list(embedding) if embedding is not None else None,
            "embedding_missing": bool(embedding_missing),
        }
        params.update(dialect.now_params("now"))
        edge_guard = (
            "coalesce(r['rederive_pending'], false) "
            "AND toString(r['rederive_flagged_at']) = $flagged_at "
            "AND coalesce(r.episodes, []) = $episodes"
        )
        if item_kind == "fact" and reembed:
            if embedding is None:
                return False
            query = (
                "MATCH (rr:DerivedRederiveRepair {repair_key: $repair_key}) "
                "WHERE rr.status = 'embed_pending' "
                + edge_match
                + " AND NOT coalesce(r['rederive_pending'], false) AND r.fact = $new_text "
                f"SET r.fact_embedding = $embedding, rr.status = 'done', rr.finished_at = {clock} "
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
                "SET r.fact = $new_text, r.fact_embedding = $embedding, "
                + self._REDERIVE_CLEAR.format(v="r")
                + ", rr.status = CASE WHEN $embedding_missing THEN 'embed_pending' ELSE 'done' END, "
                f"rr.finished_at = CASE WHEN $embedding_missing THEN null ELSE {clock} END "
                "RETURN count(r) AS c"
            )
        else:
            query = (
                "MATCH (rr:DerivedRederiveRepair {repair_key: $repair_key}) "
                "MATCH (e:Entity {uuid: $item_uuid}) "
                "WHERE coalesce(e['rederive_pending'], false) "
                "AND toString(e['rederive_flagged_at']) = $flagged_at "
                "WITH rr, e, [(ep:Episodic)-[:MENTIONS|RETENTION_SOURCE]->(e) | ep.uuid] AS cur "
                "WHERE all(x IN cur WHERE x IN $episodes) AND all(x IN $episodes WHERE x IN cur) "
                "SET e.summary = $new_text, "
                + self._REDERIVE_CLEAR.format(v="e")
                + f", rr.status = 'done', rr.finished_at = {clock} "
                "RETURN count(e) AS c"
            )
        rows = self.neo4j.execute(query, params=params)
        return bool(rows) and int(rows[0].get("c") or 0) > 0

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
        """Rewritten facts whose embedding failed (#1005), oldest first, deferred ones last."""
        rows = self.neo4j.execute(
            """
            MATCH (rr:DerivedRederiveRepair)
            WHERE rr.status = 'embed_pending'
            RETURN rr.repair_key AS repair_key, rr.item_uuid AS item_uuid,
                   rr.item_kind AS item_kind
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
        native = self._dialect.native
        cooldown_s = int(float(cooldown_days) * 86400)
        clock = self._dialect.now("now")
        cutoff_expr = "$cutoff" if native else "datetime() - duration({seconds: $cooldown_s})"
        params: dict[str, Any] = {
            "cooldown_s": cooldown_s,
            "limit": int(limit),
            "max_requeues": int(max_requeues),
        }
        if native:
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
