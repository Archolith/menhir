"""Linked-entity fetches, self entity, self tiers, and self forks.

Part of EpisodeLifecycleRepository; composed by menhir.infrastructure.episode_lifecycle.
"""

from __future__ import annotations

import uuid
from typing import Any

from menhir.domain.namespace import namespace_to_group_id
from menhir.domain.self_identity import self_uuid_for_namespace
from menhir.domain.self_identity import inferred_self_uuid_for_namespace
from menhir.infrastructure.cypher import (
    Cypher,
    non_derived_view_cypher,
)
from menhir.infrastructure.erasure_fence import (
    fence_lock_cypher,
    warn_if_on_event_loop,
)
from menhir.infrastructure.episode_lifecycle_core import (
    _SELF_ENTITY_NAME,
    logger,
)


class EpisodeSelfMixin:
    """Linked-entity fetches, self entity, self tiers, and self forks."""

    def fetch_linked_entity_uuids_for_episode(self, episode_uuid: str) -> list[str]:
        query = (
            Cypher()
            .match("(e:Episodic)-[]-(n:Entity)")
            .where("e.uuid = $episode_uuid")
            .return_raw("DISTINCT n.uuid AS uuid")
            .build()
        )
        rows = self._execute(query, params={"episode_uuid": episode_uuid})
        return [str(row["uuid"]) for row in rows if row.get("uuid")]

    def fetch_linked_entity_uuids_for_episodes(
        self, episode_uuids: list[str]
    ) -> dict[str, list[str]]:
        """Same as the singular form, for many episodes in ONE round trip.

        CF-75: the recall path ran the singular query once per resolved episode, serially, each
        awaiting a full round trip before starting the next. The saving here is round trips, NOT
        database work -- measured against Neo4j 5, the batched form costs slightly MORE dbHits
        (1,150 vs 900 for 50 episodes) because of the UNWIND and the aggregation. That is the
        opposite of the edge-weight loop, where batching removes N whole-store scans, and the
        difference is why the two were measured separately rather than assumed to share a profile.

        Returns a uuid -> linked-entity-uuids map. The caller re-orders by its own input list, so
        this deliberately does not promise UNWIND's row order survives the aggregation.
        """
        if not episode_uuids:
            return {}
        rows = self._execute(
            """
            UNWIND $episode_uuids AS episode_uuid
            MATCH (e:Episodic)-[]-(n:Entity)
            WHERE e.uuid = episode_uuid
            RETURN episode_uuid AS episode_uuid, collect(DISTINCT n.uuid) AS uuids
            """,
            params={"episode_uuids": list(dict.fromkeys(episode_uuids))},
        )
        return {
            str(row["episode_uuid"]): [str(u) for u in (row.get("uuids") or []) if u]
            for row in rows
            if row.get("episode_uuid")
        }

    def ensure_self_entity(
        self, namespace: str, *, entity_kind: str | None = None
    ) -> str | None:
        """Idempotently MERGE the ONE canonical self :Entity for `namespace` and return its uuid.

        The uuid is DETERMINISTIC per namespace (uuid5), so replay never forks a second self node and
        distinct namespaces never collide (one stable self identity per user silo). It is a PLAIN
        :Entity (no is_view/is_quantstate/view_kind), so the typed-assertion write's
        `OPTIONAL MATCH (n:Entity {uuid})` binding check resolves it and clears `binding_pending` for a
        first-person scalar assertion. It is intentionally NOT episode-linked: first-person binding goes
        through the perception self-seam, not lexical MENTIONS matching, so no per-episode `user` node is
        ever minted. Marked `is_self` + `entity_role='self'` for provenance/observability.

NON-DESTRUCTIVE. It creates or updates the canonical target and nothing else. If same-named
        forks exist it REPORTS them (`SELF_FORKS_REQUIRE_MIGRATION`) and leaves them untouched;
        consolidating them is an operator-only, journaled migration, never a side effect of a write."""
        warn_if_on_event_loop("ensure_self_entity")
        if not namespace:
            raise ValueError("ensure_self_entity requires a non-empty namespace")
        self_uuid = self_uuid_for_namespace(namespace)
        # G-create: lock the namespace fence in the same statement; refuse while an erase holds it.
        # A refusal returns None (callers treat a falsy uuid as "self-binding skipped").
        entity_kind_set = (
            ",\n                    n.entity_kind = $entity_kind" if entity_kind is not None else ""
        )
        params: dict[str, Any] = {
            "fence_nonce": uuid.uuid4().hex,
            "fence_key": str(namespace).strip() or "default",
            "self_uuid": self_uuid,
            "name": _SELF_ENTITY_NAME,
            "namespace": namespace,
            # Logical `default` maps to physical "". Writing the logical name here is the
            # activation hazard the RCA recorded: it would target a partition holding none of
            # the production data.
            "group_id": namespace_to_group_id(namespace),
            "summary": "Canonical first-person self identity for this namespace.",
        }
        if entity_kind is not None:
            params["entity_kind"] = entity_kind
        created = self._execute(
            f"""
            {fence_lock_cypher("$fence_key", now_expression=self._clock_expression)}
            WITH f, coalesce(size(f.erasing_ops), 0) = 0 AS open
            FOREACH (_ IN CASE WHEN open THEN [1] ELSE [] END |
                MERGE (n:Entity {{uuid: $self_uuid}})
                ON CREATE SET n.created_at = {self._clock_expression}, n.summary = $summary
                ON CREATE SET n.created_epoch = coalesce(f.erasure_epoch, 0)
                SET n.name = $name,
                    n.namespace = $namespace,
                    n.group_id = $group_id,
                    n.is_self = true,
                    n.entity_role = 'self'{entity_kind_set})
            RETURN open AS open
            """,
            params=params,
        )
        if created and created[0].get("open") is False:
            logger.info("ensure_self_entity refused namespace=%s: erase in progress", namespace)
            return None
        forks = self.detect_self_forks(namespace=namespace, self_uuid=self_uuid)
        if forks:
            # DO NOT absorb here. The old path bulk-rewired and DETACH DELETEd every same-named
            # node, which is lossy (it drops fork-to-canonical edges as "split artifacts") and
            # cannot be reviewed or undone. Consolidation is now an operator-only, journaled
            # migration driven by an approved UUID manifest -- never a side effect of a write.
            logger.warning(
                "SELF_FORKS_REQUIRE_MIGRATION namespace=%s canonical=%s forks=%d",
                namespace, self_uuid, len(forks),
            )
        return self_uuid

    def link_self_tiers(self, namespace: str, *, executor: Any = None) -> bool:
        """Link the anchored self to the inferred self with an INFERRED_VIEW_OF edge.

        Structural link only: created only when BOTH tiers already exist (MATCH-only, never
        creates either node), and it carries no fact and no authority. Returns True when the
        link exists after the call."""
        if not namespace:
            raise ValueError("link_self_tiers requires a non-empty namespace")
        rows = self._execute(
            f"""
            MATCH (a:Entity {{uuid: $anchored}})
            WHERE a.group_id = $group_id AND coalesce(a.is_self, false)
            MATCH (i:Entity {{uuid: $inferred}})
            WHERE i.group_id = $group_id AND toLower(coalesce(i.entity_role, '')) = 'inferred_self'
            MERGE (a)-[r:INFERRED_VIEW_OF]->(i)
            ON CREATE SET r.created_at = {self._clock_expression}
            RETURN count(r) AS linked
            """,
            params={
                "anchored": self_uuid_for_namespace(namespace),
                "inferred": inferred_self_uuid_for_namespace(namespace),
                "group_id": namespace_to_group_id(namespace),
            },
        )
        return any(int(row.get("linked") or 0) > 0 for row in rows)

    def detect_self_forks(self, *, namespace: str, self_uuid: str) -> list[str]:
        """Return the uuids of same-named self forks in `namespace`. READ ONLY.

        Replaces `_absorb_self_entity_forks`, which rewired every incident relationship and ended
        in `DETACH DELETE` as a side effect of an ordinary write. That was lossy and unreviewable:
        its `m.uuid <> $self_uuid` predicates deliberately DROPPED fork-to-canonical relationships
        as "split artifacts". Consolidation is now an operator-only, journaled migration driven by
        an approved UUID manifest, and its relationship contract preserves exactly those edges --
        so that Cypher must not be revived, adapted, or used as a migration template.

        Transitional read: accepts BOTH physical spellings. The old writer stamped
        `group_id = $namespace`, so a `default` namespace wrote group "default", while the
        namespace SSOT maps `default` -> "". Detection must see forks under either.

        Matches only the exact canonical name, and never `is_view`/`is_quantstate` nodes: a View is
        a projection, and folding one into the subject it describes would destroy a derived answer.
        """
        group_ids = [namespace_to_group_id(namespace)]
        if namespace not in group_ids:
            group_ids.append(namespace)
        return [
            str(row["uuid"])
            for row in self._execute(
                f"""
                MATCH (f:Entity)
                WHERE f.group_id IN $group_ids AND f.uuid <> $self_uuid
                      AND toLower(f.name) = $name
                      AND f.self_tier IS NULL AND toLower(coalesce(f.entity_role, '')) <> 'inferred_self'
                      AND {non_derived_view_cypher("f")}
                RETURN f.uuid AS uuid
                """,
                params={
                    "group_ids": group_ids,
                    "self_uuid": self_uuid,
                    "name": _SELF_ENTITY_NAME,
                },
            )
            if row.get("uuid")
        ]

    def lookup_entities_by_normalized_names(
        self, namespace: str, spellings: list[str],
    ) -> list[dict[str, str]]:
        """Exact same-namespace :Entity lookup by a bounded list of NORMALIZED name spellings — the
        optional repository fallback for typed-scalar binding AFTER exact local episode matching fails
        (C.4.3). Returns `{uuid, name}` rows, or [] when nothing matches.

        Deliberately exact and bounded — this is a name-equality query over a caller-provided list of
        normalized spellings, NOT fuzzy/substring/stem/synonym matching; the caller still runs the
        unique fail-closed binder over the returned rows. Fail-closed on every axis:
          * requires a NONBLANK `namespace` — an empty/absent namespace returns [] (never a
            namespace-blind lookup that could leak across tenants);
          * applies the shared tenant-scope predicate, including both persisted spellings of the
            default silo, so a subject cannot bind to another namespace's entity;
          * matches only `toLower(trim(n.name)) IN $spellings` — the SAME normalize-then-lower form the
            unique binder uses (`str(name).strip().lower()`), so a name that carries surrounding
            whitespace is still found;
          * EXCLUDES derived View nodes (`is_view`/`is_quantstate`/`view_kind`), so a scalar assertion
            can never bind to a projection;
          * EXCLUDES blank-uuid rows.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).lookup_entities_by_normalized_names(
            namespace, spellings
        )

    def fetch_linked_entities_for_episode(self, episode_uuid: str) -> list[dict[str, str]]:
        """Surviving REAL entities linked to an episode as {uuid, name} rows — the post-finalization
        binding candidates for ScalarStateView typed-scalar perception (C.4.3). Name-carrying variant
        of `fetch_linked_entity_uuids_for_episode`: binding matches the extracted subject_text against
        these names, so the uuid list alone is insufficient.

        `episode_uuid` accepts EITHER identifier kind, because the scalar batch does not always key on
        an episode. When `:TurnEvidence` exists, `load_next_scalar_batch` takes the G14 branch and
        returns rows keyed by `turn_id` ("turn_id as the grounding anchor"), which then flows through
        `build_episodes` into the proposal's `episode_uuid`. Matching that id against `Episodic.uuid`
        alone can NEVER hit, so the candidate list came back empty on every call and every non-self
        subject abstained from authority — silently, because `_resolve_subject` tries the self seam
        first and that path bypasses this lookup entirely. So a turn_id is resolved to its episode
        through the `ADMITTED_ON` admission join. Accepting both kinds here (rather than at the call
        site) keeps the single-id contract the binder and the repair pass share.

        DERIVED View nodes are EXCLUDED. Recallable Views (counter and scalar_state) are themselves
        stored as `:Entity` (carrying `is_view`/`view_kind`, and counters `is_quantstate`) and are
        linked to their source episodes via `(:Episodic)-[:MENTIONS]->(view:Entity)` — and the
        scheduler writes counter Views BEFORE typed-scalar binding runs, so an unfiltered lookup would
        offer a View as a binding target and could bind a scalar assertion to a projection. Filtered
        BOTH in Cypher (at source) and in Python (defense-in-depth on the returned rows). DISTINCT by
        uuid."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_linked_entities_for_episode(episode_uuid)
