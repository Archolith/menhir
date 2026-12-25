"""Replay source access, seed preparation, and restore.

Part of FalkorBackend; composed by menhir.infrastructure.falkor_backend.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from menhir.infrastructure.base.graph_writes import (
    REPLAY_SEED_INSTANTS,
    REPLAY_TURN_INSTANTS,
    map_replay_instants,
)
from menhir.infrastructure.departed_subjects import departures_for_rows, record_departures
from menhir.infrastructure.erasure_fence_cypher import ERASED_RETRY_KEY_LABEL
from menhir.infrastructure.falkor_backend.core import _encode_replay_seed_instant

class TimelineReplayMixin:
    """Replay source access, seed preparation, and restore."""

    def replay_source_access(self, queue_uuid: str, twin_uuid: str) -> dict[str, Any]:
        rows = self._store.execute(
            "OPTIONAL MATCH (q:Episodic {uuid: $q}) OPTIONAL MATCH (t:Episodic {uuid: $t}) "
            "RETURN q.erased_at AS qe, q.processing_substage AS qs, t.erased_at AS te, "
            "t.processing_substage AS ts, t.ingest_graphiti_publish_seq AS seq, t.uuid AS tu",
            params={"q": queue_uuid, "t": twin_uuid},
        )
        return dict(rows[0]) if rows else {}

    def replay_published_sources(self, namespace: str) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
        from menhir.infrastructure.falkor import decode_instant

        rows = self._store.execute(
            f"MATCH (t:Episodic) WHERE {tenant_scope_cypher('t')} "
            "AND t.ingest_graphiti_publish_seq IS NOT NULL "
            "OPTIONAL MATCH (q:Episodic) WHERE q.resolved_episode_uuid = t.uuid "
            "RETURN properties(t) AS twin, properties(q) AS queue ORDER BY t.ingest_graphiti_publish_seq",
            params=tenant_scope_params(namespace),
        )
        published = []
        for row in rows:
            result = dict(row)
            if result["queue"] is not None:
                # Source receipts hash the claimed Python instant, not the stored ISO spelling.
                result["queue"] = map_replay_instants(
                    result["queue"], frozenset({"reference_time", "queued_at"}), decode_instant
                )
            published.append(result)
        return published

    def reextract_queue_state(self, queue_uuid: str) -> dict[str, Any] | None:
        rows = self._store.execute(
            "MATCH (q:Episodic {uuid: $u}) RETURN q.processing_state AS state, "
            "q.resolved_episode_uuid AS resolved, q.reextract_run_id AS run_id, "
            "coalesce(q.reextracted_from, []) AS reextracted_from",
            params={"u": queue_uuid},
        )
        return dict(rows[0]) if rows else None

    def reextract_run_queues(self, namespace: str, run_id: str) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
        from menhir.infrastructure.falkor import decode_instant

        rows = self._store.execute(
            f"MATCH (q:Episodic) WHERE {tenant_scope_cypher('q')} "
            "AND q.reextract_run_id = $run_id RETURN properties(q) AS queue",
            params={**tenant_scope_params(namespace), "run_id": run_id},
        )
        # Same instant decoding as replay_published_sources: these rows feed the source receipt.
        return [
            map_replay_instants(
                dict(row["queue"]), frozenset({"reference_time", "queued_at"}), decode_instant
            )
            for row in rows
        ]

    def namespace_entity_scopes(self, namespace: str) -> dict[str, int]:
        from menhir.domain.namespace import namespace_to_group_id
        from menhir.infrastructure.build_report_queries import ENTITY_SCOPE_COUNT_QUERY

        rows = self._store.execute(
            ENTITY_SCOPE_COUNT_QUERY, params={"ns": namespace_to_group_id(namespace)}
        )
        return {str(row["scope"]): int(row["c"]) for row in rows}

    def count_replay_erased_twins(self, namespace: str) -> int:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self._store.execute(
            f"MATCH (t:Episodic) WHERE {tenant_scope_cypher('t')} "
            "AND t.processing_substage = 'deleted_by_user' RETURN count(t) AS n",
            params=tenant_scope_params(namespace),
        )
        return int(rows[0]["n"])

    def replay_admitted_turns(self, queue_uuid: str) -> tuple[dict[str, Any], ...]:
        rows = self._store.execute(
            "MATCH (:Episodic {uuid: $u})-[:ADMITTED_ON]->(t:TurnEvidence) RETURN properties(t) AS t",
            params={"u": queue_uuid},
        )
        return tuple(dict(row["t"]) for row in rows)

    def replay_target_is_empty(self) -> bool:
        return not self._store.execute("MATCH (n) RETURN count(n) AS n")[0]["n"]

    def replay_target_has_twin(self, twin_uuid: str, *, migrated: bool) -> bool:
        marker = "migrated_from" if migrated else "replayed_from"
        rows = self._store.execute(
            f"MATCH (t:Episodic {{uuid: $u}}) WHERE t.ingest_graphiti_{marker} "
            "IS NOT NULL RETURN count(t) AS n",
            params={"u": twin_uuid},
        )
        return bool(rows and rows[0]["n"])

    def replay_semantic_nodes(self, namespace: str) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self._store.execute(
            f"MATCH (n) WHERE {tenant_scope_cypher('n')} AND NOT n:{ERASED_RETRY_KEY_LABEL} "
            "RETURN labels(n) AS labels, properties(n) AS node",
            params=tenant_scope_params(namespace),
        )
        return [dict(row) for row in rows]

    def replay_semantic_edges(self, namespace: str) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self._store.execute(
            f"MATCH (a)-[r]->(b) WHERE {tenant_scope_cypher('a')} "
            "RETURN type(r) AS type, a.uuid AS a, b.uuid AS b, properties(r) AS rel",
            params=tenant_scope_params(namespace),
        )
        return [dict(row) for row in rows]

    def prepare_replay_seed(
        self, episode: Mapping[str, Any], turns: tuple[Mapping[str, Any], ...]
    ) -> tuple[dict[str, Any], tuple[Mapping[str, Any], ...]]:
        return (
            map_replay_instants(episode, REPLAY_SEED_INSTANTS, _encode_replay_seed_instant),
            tuple(map_replay_instants(turn, REPLAY_TURN_INSTANTS, _encode_replay_seed_instant) for turn in turns),
        )

    def replay_queue_link_state(self, queue_uuid: str) -> str | None:
        """The queue node's state when its publish already linked a twin, else None (read-only)."""
        rows = self._store.execute(
            "MATCH (n:Episodic {uuid: $u}) WHERE n.resolved_episode_uuid IS NOT NULL "
            "RETURN coalesce(n.processing_state, 'UNKNOWN') AS state",
            params={"u": queue_uuid},
        )
        return str(rows[0]["state"]) if rows else None

    def reset_incomplete_replay_episode(self, queue_uuid: str) -> None:
        from menhir.infrastructure.erasure_fence import fence_key_cypher
        from menhir.infrastructure.falkor import cleanup_unlinked_twin

        lookup = (
            "MATCH (n:Episodic {uuid: $u}) WHERE n.resolved_episode_uuid IS NULL "
            f"RETURN n.uuid AS uuid, {fence_key_cypher('n')} AS fence_key, "
            "n.reserved_twin_uuids AS reserved_twin_uuids"
        )
        params = {"u": queue_uuid}
        rows = self._store.execute(lookup, params=params)
        if not rows:
            return
        with self._store.fence_locks.hold([rows[0]["fence_key"]]):
            rows = self._store.execute(lookup, params=params)
            if not rows:
                return
            # The queue node is the only thing naming its reserved twins, so record both before
            # either goes (#895): a crash before the re-create would lose them.
            record_departures(departures_for_rows(rows))
            for twin_uuid in rows[0].get("reserved_twin_uuids") or []:
                if twin_uuid:
                    cleanup_unlinked_twin(self._store, q_uuid=queue_uuid, episode_uuid=twin_uuid)
            self._store.execute(
                "MATCH (n:Episodic {uuid: $u}) WHERE n.resolved_episode_uuid IS NULL DETACH DELETE n",
                params=params,
            )

    def restore_replay_episode_metadata(
        self, queue_uuid: str, carried: dict[str, Any], turns: tuple[Mapping[str, Any], ...]
    ) -> None:
        if carried:
            self._store.execute(
                "MATCH (n:Episodic {uuid: $u}) SET n += $props", params={"u": queue_uuid, "props": carried}
            )
        for turn in turns:
            self._store.execute(
                "MATCH (n:Episodic {uuid: $u}) MERGE (t:TurnEvidence {turn_id: $turn_id}) "
                "SET t += $props MERGE (n)-[:ADMITTED_ON]->(t)",
                params={"u": queue_uuid, "turn_id": turn["turn_id"], "props": dict(turn)},
            )

    def read_replay_output(self, queue_uuid: str, twin_uuid: str) -> tuple[str | None, str | None]:
        rows = self._store.execute(
            "MATCH (q:Episodic {uuid: $q}) OPTIONAL MATCH (t:Episodic {uuid: $t}) "
            "RETURN t.ingest_graphiti_output_sha256 AS out, q.processing_state AS state",
            params={"q": queue_uuid, "t": twin_uuid},
        )
        return (rows[0].get("out"), rows[0].get("state")) if rows else (None, None)
