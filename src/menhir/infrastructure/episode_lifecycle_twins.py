"""Episodic twins and erasure-compensation records.

Part of EpisodeLifecycleRepository; composed by menhir.infrastructure.episode_lifecycle.
"""

from __future__ import annotations

import uuid as uuidlib
from typing import TYPE_CHECKING, Any

from menhir.domain.candidate_write import TURN_ID_NAMESPACE
from menhir.domain.episode_nodes import graphiti_episode_cypher

from menhir.domain.namespace import normalize_namespace

if TYPE_CHECKING:
    from menhir.infrastructure.graph_backend import GraphBackend


def _add_approval_episodes(episodes: object, node_uuid: str, into: list[str]) -> None:
    """Append a structured candidate's evidence episode uuids (B13) to ``into``, once each."""
    for episode in list(episodes or []):  # type: ignore[call-overload]
        if episode and episode != node_uuid and episode not in into:
            into.append(str(episode))


def _silo(namespace: object, group_id: object = None) -> str:
    """Same precedence as the delete cascade's namespace key: namespace, then group_id."""
    return normalize_namespace(namespace if namespace is not None else group_id)


def _candidate_turn_id(candidate_uuid: str) -> str:
    """The deterministic approval turn id of a structured candidate."""
    return str(uuidlib.uuid5(TURN_ID_NAMESPACE, "cand:" + candidate_uuid))


def _candidate_of_session(session_id: object) -> str:
    """The candidate uuid named by an approval evidence node's session id, if any."""
    if not isinstance(session_id, str) or not session_id.startswith("candidate:"):
        return ""
    return session_id[len("candidate:"):]


def _append_evidence(items: list[str], uuid: object, node_uuid: str) -> None:
    """Append ``uuid`` to ``items`` once, never the erased target itself."""
    if uuid and str(uuid) != node_uuid and str(uuid) not in items:
        items.append(str(uuid))


class EpisodeTwinMixin:
    """Episodic twins and erasure-compensation records."""

    def episodic_twin_uuids(
        self, node_uuid: str, *, caller_namespace: str | None = None
    ) -> list[str]:
        """The other `:Episodic` node(s) of the same memory, in the same namespace (read-only).

        Each memory has Menhir's queue node and the Graphiti episode it resolves to
        (`resolved_episode_uuid`). Erasing one must erase the other: the Graphiti episode keeps the
        verbatim content (audit Q1 / #119). Returns the Graphiti episode for a queue node and the
        queue node(s) for a Graphiti episode; nothing for any other uuid. A twin in a different
        canonical namespace is never returned -- the erasure was authorized for the target's silo.

        When no `:Episodic` has this uuid, the queue node(s) that still name it are returned
        (``_leftover_queue_uuids``); ``caller_namespace`` bounds only that case.
        """
        rows = self._execute(
            """
            MATCH (n:Episodic {uuid: $uuid})
            OPTIONAL MATCH (g:Episodic)
            WHERE n.resolved_episode_uuid IS NOT NULL AND g.uuid = n.resolved_episode_uuid
            OPTIONAL MATCH (q:Episodic)
            WHERE q.resolved_episode_uuid = n.uuid
            WITH n, [t IN collect(DISTINCT g) + collect(DISTINCT q) WHERE t IS NOT NULL] AS twins
            UNWIND CASE WHEN size(twins) = 0 THEN [null] ELSE twins END AS t
            RETURN n.namespace AS n_namespace, n.group_id AS n_group_id,
                   t.uuid AS uuid, t.namespace AS t_namespace, t.group_id AS t_group_id
            """,
            params={"uuid": node_uuid},
        )
        if not rows:
            return self._leftover_queue_uuids(node_uuid, caller_namespace)
        twins: list[str] = []
        for row in rows:
            twin = row.get("uuid")
            if not twin or twin == node_uuid or twin in twins:
                continue
            if _silo(row.get("t_namespace"), row.get("t_group_id")) != _silo(
                row.get("n_namespace"), row.get("n_group_id")
            ):
                continue
            twins.append(str(twin))
        return twins

    def _leftover_queue_uuids(self, gone_uuid: str, caller_namespace: str | None) -> list[str]:
        """Queue nodes whose Graphiti episode ``gone_uuid`` was erased without them (#895).

        Releases before 0.3.0 erased only the node they were given, so the queue node can still
        hold the verbatim content. The gone uuid has no silo of its own: a scoped caller reaches
        only its own silo, and an unscoped one nothing when the nodes span several. A tombstone
        that holds no content is already erased.
        """
        rows = self._execute(
            """
            MATCH (q:Episodic)
            WHERE q.resolved_episode_uuid = $uuid
            RETURN q.uuid AS uuid, q.namespace AS namespace, q.group_id AS group_id,
                   ((q['erased_at'] IS NOT NULL
                     OR coalesce(q.processing_substage, '') = 'deleted_by_user')
                    AND coalesce(q.content, '') = '') AS erased
            """,
            params={"uuid": gone_uuid},
        )
        found = {
            str(row["uuid"]): _silo(row.get("namespace"), row.get("group_id"))
            for row in rows or []
            if row.get("uuid") and not row.get("erased")
        }
        if caller_namespace is not None:
            scope = normalize_namespace(caller_namespace)
            return sorted(uuid for uuid, home in found.items() if home == scope)
        return sorted(found) if len(set(found.values())) == 1 else []

    def episode_erased_by_user(self, episode_uuid: str) -> bool:
        """True when the queue node was flipped by an erase (substage deleted_by_user)."""
        rows = self.neo4j.execute(
            """
            MATCH (n:Episodic {uuid: $episode_uuid})
            WHERE (n['erased_at'] IS NOT NULL OR n.processing_substage = 'deleted_by_user')
            RETURN count(n) AS c
            """,
            params={"episode_uuid": episode_uuid},
        )
        return bool(rows) and int(rows[0].get("c") or 0) > 0

    def link_erased_twin(self, episode_uuid: str, resolved_episode_uuid: str) -> bool:
        """Guarded write: link an erased queue node to its Graphiti twin and flag compensation."""
        rows = self.neo4j.execute(
            """
            MATCH (n:Episodic {uuid: $episode_uuid})
            WHERE (n['erased_at'] IS NOT NULL OR n.processing_substage = 'deleted_by_user')
              AND n.resolved_episode_uuid IS NULL
            SET n.resolved_episode_uuid = $resolved,
                n.erasure_compensation_pending = true
            RETURN count(n) AS c
            """,
            params={"episode_uuid": episode_uuid, "resolved": resolved_episode_uuid},
        )
        return bool(rows) and int(rows[0].get("c") or 0) > 0

    def mark_erasure_leftover(
        self, episode_uuid: str, copy_uuid: str, *, require_name_proof: bool
    ) -> bool:
        """Mark a Graphiti copy of an erased queue node, so it is erased even if never linked (#883).

        False when the queue node is not erased, the copy is gone, or another queue node owns it.
        ``require_name_proof`` is for a copy found by name: the shared name must end with the queue
        node's own uuid, because any other name can also belong to an unrelated memory.
        """
        rows = self.neo4j.execute(
            f"""
            MATCH (n:Episodic {{uuid: $episode_uuid}})
            WHERE (n['erased_at'] IS NOT NULL OR n.processing_substage = 'deleted_by_user')
            MATCH (e:Episodic {{uuid: $copy_uuid}})
            WHERE e.uuid <> n.uuid
              AND {graphiti_episode_cypher("e")}
              AND ($require_name_proof = false
                   OR (e.name = n.name AND e.name ENDS WITH n.uuid))
            OPTIONAL MATCH (q:Episodic)
            WHERE q.resolved_episode_uuid = e.uuid AND q.uuid <> n.uuid
            WITH n, e, count(q) AS owners
            WHERE owners = 0
            SET e.erasure_leftover_of = n.uuid
            RETURN count(e) AS c
            """,
            params={
                "episode_uuid": episode_uuid,
                "copy_uuid": copy_uuid,
                "require_name_proof": require_name_proof,
            },
        )
        return bool(rows) and int(rows[0].get("c") or 0) > 0

    def list_erasure_leftovers(self, limit: int) -> list[dict]:
        """Marked copies no queue node links; a linked one belongs to that node, which may be live.

        Least-tried first, so copies whose erase keeps failing cannot hold back the others.
        """
        rows = self.neo4j.execute(
            """
            MATCH (e:Episodic)
            WHERE e.erasure_leftover_of IS NOT NULL
            OPTIONAL MATCH (q:Episodic)
            WHERE q.resolved_episode_uuid = e.uuid
            WITH e, count(q) AS links
            WHERE links = 0
            RETURN e.uuid AS uuid, e.erasure_leftover_of AS queue_uuid
            ORDER BY coalesce(e.erasure_leftover_tries, 0), e.uuid
            LIMIT $limit
            """,
            params={"limit": int(limit)},
        )
        return [dict(row) for row in rows]

    def count_erasure_leftover_try(self, copy_uuid: str) -> None:
        """Count an erase attempt on a marked copy; ``list_erasure_leftovers`` orders by it."""
        self.neo4j.execute(
            """
            MATCH (e:Episodic {uuid: $copy_uuid})
            WHERE e.erasure_leftover_of IS NOT NULL
            SET e.erasure_leftover_tries = coalesce(e.erasure_leftover_tries, 0) + 1
            """,
            params={"copy_uuid": copy_uuid},
        )

    def list_erased_twin_compensations(self, limit: int) -> list[dict]:
        """Erased queue nodes whose linked twin still needs erasing."""
        rows = self.neo4j.execute(
            """
            MATCH (n:Episodic)
            WHERE (n['erased_at'] IS NOT NULL OR n.processing_substage = 'deleted_by_user')
              AND n.erasure_compensation_pending = true
            RETURN n.uuid AS uuid, n.resolved_episode_uuid AS resolved_episode_uuid,
                   n.namespace AS namespace
            LIMIT $limit
            """,
            params={"limit": int(limit)},
        )
        return [dict(row) for row in rows]

    def _graph_backend(self) -> GraphBackend:
        from menhir.infrastructure.graph_backend import build_graph_backend

        return getattr(self, "_backend", None) or build_graph_backend(self.neo4j)

    def erasure_compensation_pending(self, episode_uuid: str) -> bool:
        """True when an erased queue node still links a twin that needs erasing."""
        return self._graph_backend().erasure_compensation_pending(episode_uuid)

    def clear_erasure_compensation(self, episode_uuid: str) -> bool:
        """Clear the pending flag once the twin no longer exists."""
        return self._graph_backend().clear_erasure_compensation(episode_uuid)

    def find_unlinked_erased_twin(self, episode_uuid: str) -> dict:
        """Find the unlinked Graphiti twin of an erased queue node (crash backstop).

        Returns {"match": uuid} for exactly one candidate, {"ambiguous": n} for several, {} for none.
        """
        node_rows = self.neo4j.execute(
            """
            MATCH (n:Episodic {uuid: $episode_uuid})
            WHERE (n['erased_at'] IS NOT NULL OR n.processing_substage = 'deleted_by_user')
              AND n.resolved_episode_uuid IS NULL
            RETURN n.namespace AS namespace, n.group_id AS group_id, n.name AS name,
                   coalesce(n.processing_started_at, n.created_at) AS since
            """,
            params={"episode_uuid": episode_uuid},
        )
        if not node_rows:
            return {}
        node = node_rows[0]
        if node.get("name") is None or node.get("since") is None:
            return {}
        # Never None: an unscoped tenant fragment would match twins in every namespace. '' and
        # 'default' are one silo, so the default namespace must still be searched.
        tenant = str(node.get("namespace") or node.get("group_id") or "").strip() or "default"
        rows = self._graph_backend().unlinked_erased_twin_candidates(
            episode_uuid=episode_uuid, name=node.get("name"), since=node.get("since"), tenant=tenant
        )
        uuids = sorted({str(row["uuid"]) for row in rows if row.get("uuid")})
        if len(uuids) == 1:
            return {"match": uuids[0]}
        if len(uuids) > 1:
            return {"ambiguous": len(uuids)}
        return {}

    def list_unlinked_erased_queue_nodes(self, limit: int) -> list[str]:
        """Erased queue nodes with no twin link that the backstop has not yet examined."""
        return self._graph_backend().list_unlinked_erased_queue_nodes(limit)

    def mark_compensation_checked(self, episode_uuid: str, outcome: str) -> None:
        """Record that the backstop examined this erased queue node."""
        self.neo4j.execute(
            """
            MATCH (n:Episodic {uuid: $episode_uuid})
            SET n.erasure_compensation_checked = $outcome
            RETURN count(n) AS c
            """,
            params={"episode_uuid": episode_uuid, "outcome": outcome},
        )

    def erasure_evidence_uuids(
        self, node_uuid: str, *, caller_namespace: str | None = None, include_owner: bool = True
    ) -> list[str]:
        """The captured evidence that carries an erased memory's words (read-only).

        For an `:Episodic`: the turns it is `ADMITTED_ON`. For a `:TurnEvidence` (addressed by
        `turn_id`): itself. For each such turn: its evidence projection (a verbatim copy of the turn)
        and that projection's Graphiti twin. Returned as turn ids, then episode uuids; never
        `node_uuid` itself, and nothing outside the target's canonical namespace.

        Without these, erasing a memory left its turn behind and the next Phase 3 pass re-perceived
        it, so the deleted claim came back (#170 item 5). A turn admitted by several memories is
        erased with any of them: the cascade already retracts that turn's assertions in that case.

        ``include_owner`` (default on) adds the reverse direction: evidence of an approved
        structured candidate (an approval episode, or a turn keyed ``cand:<uuid>``) also returns the
        owning candidate, its other evidence and its deterministic turn id, which an approval may
        commit later. Pass ``include_owner=False`` when expanding a candidate's own evidence.

        ``caller_namespace`` (CF-326): when set and the target's home is another namespace, nothing
        is returned, so a scoped caller never expands into a foreign silo.
        """
        rows = self._execute(
            """
            MATCH (n)
            WHERE (n:Episodic AND n.uuid = $uuid) OR (n:TurnEvidence AND n.turn_id = $uuid)
                  OR (n:Entity AND n.uuid = $uuid AND n.candidate_structured IS NOT NULL)
            OPTIONAL MATCH (n)-[:ADMITTED_ON]->(admitted:TurnEvidence)
            OPTIONAL MATCH (cand:TurnEvidence {turn_id: $candidate_turn_id})
            WHERE n:Entity
            WITH n, [t IN collect(DISTINCT admitted) + collect(DISTINCT cand) WHERE t IS NOT NULL]
                    + CASE WHEN n:TurnEvidence THEN [n] ELSE [] END AS turns
            UNWIND CASE WHEN size(turns) = 0 THEN [null] ELSE turns END AS t
            OPTIONAL MATCH (p:Episodic)
            WHERE t IS NOT NULL AND p.evidence_projection_of = t.turn_id
            RETURN n.namespace AS n_namespace, n.group_id AS n_group_id,
                   t.turn_id AS turn_id, t.namespace AS t_namespace,
                   p.uuid AS projection_uuid, p.namespace AS p_namespace,
                   p.group_id AS p_group_id,
                   CASE WHEN n:Entity THEN n.approval_episode_uuids ELSE null END
                       AS approval_episodes,
                   CASE WHEN n:Episodic THEN true ELSE false END AS is_episode,
                   CASE WHEN n:TurnEvidence THEN true ELSE false END AS is_turn_evidence,
                   n.source AS source, n.session_id AS session_id
            """,
            params={
                "uuid": node_uuid,
                "candidate_turn_id": _candidate_turn_id(node_uuid),
            },
        )

        turn_ids: list[str] = []
        projections: list[str] = []
        home: str | None = None
        scope = normalize_namespace(caller_namespace) if caller_namespace is not None else None
        for row in rows:
            home = _silo(row.get("n_namespace"), row.get("n_group_id"))
            if scope and home != scope:
                return []
            _add_approval_episodes(row.get("approval_episodes"), node_uuid, projections)
            turn_id = row.get("turn_id")
            if not turn_id or _silo(row.get("t_namespace")) != home:
                continue
            if turn_id != node_uuid and turn_id not in turn_ids:
                turn_ids.append(str(turn_id))
            projection = row.get("projection_uuid")
            if (projection and projection != node_uuid and projection not in projections
                    and _silo(row.get("p_namespace"), row.get("p_group_id")) == home):
                projections.append(str(projection))
        episodes = list(projections)
        for projection in projections:
            for twin in self.episodic_twin_uuids(projection, caller_namespace=home):
                if twin != node_uuid and twin not in episodes:
                    episodes.append(twin)
        result = turn_ids + episodes
        if include_owner and home is not None:
            self._add_owner_evidence(result, node_uuid, rows, home)
        return result

    def _add_owner_evidence(
        self, result: list[str], node_uuid: str, rows: list[dict[str, Any]], home: str
    ) -> None:
        """Append the candidates this evidence was approved from, and their other evidence."""
        is_turn = any(row.get("is_turn_evidence") for row in rows)
        if not is_turn and not any(row.get("is_episode") for row in rows):
            return
        source = next((row["source"] for row in rows if row.get("source")), None)
        session_id = next((row["session_id"] for row in rows if row.get("session_id")), None)
        for owner in self._evidence_owner_uuids(
            node_uuid, is_turn=is_turn, source=source, session_id=session_id, home=home
        ):
            _append_evidence(result, owner, node_uuid)
            expanded = self.erasure_evidence_uuids(
                owner, caller_namespace=home, include_owner=False
            )
            for item in expanded:
                _append_evidence(result, item, node_uuid)
            turn_id = _candidate_turn_id(owner)
            existing = self._execute(
                """
                MATCH (t:TurnEvidence {turn_id: $turn_id})
                RETURN t.namespace AS namespace, t.group_id AS group_id
                """,
                params={"turn_id": turn_id},
            )
            # An approval may commit the owner's turn later; another silo's turn is not ours.
            if any(_silo(r.get("namespace"), r.get("group_id")) != home for r in existing or []):
                continue
            _append_evidence(result, turn_id, node_uuid)

    def _evidence_owner_uuids(
        self, node_uuid: str, *, is_turn: bool, source: object, session_id: object, home: str
    ) -> list[str]:
        """The structured candidates whose approval owns this evidence node, in its own silo."""
        candidate = _candidate_of_session(session_id)
        if is_turn:
            if not candidate or node_uuid != _candidate_turn_id(candidate):
                return []
            params = {"uuid": "", "candidate": candidate}
        else:
            params = {"uuid": node_uuid,
                      "candidate": candidate if source == "candidate-approval" else ""}
        rows = self._execute(
            """
            MATCH (c:Entity)
            WHERE c.candidate_structured IS NOT NULL
              AND ($uuid IN coalesce(c.approval_episode_uuids, [])
                   OR ($candidate <> '' AND c.uuid = $candidate))
            RETURN c.uuid AS uuid, c.namespace AS namespace, c.group_id AS group_id
            """,
            params=params,
        )
        owners: list[str] = []
        for row in rows or []:
            owner = row.get("uuid")
            if (owner and owner != node_uuid and owner not in owners
                    and _silo(row.get("namespace"), row.get("group_id")) == home):
                owners.append(str(owner))
        return owners
