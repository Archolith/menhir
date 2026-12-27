"""Which stated values behind returned memories and messages have changed since (recall labels, #1672).

`suppressible_provenance` starts from every episode that mentions a memory, which for the user's own
entity is every message. Recall labels start from the few episodes behind the text it returns.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any

from menhir.domain.assertion_operations import SETS_VALUE_OPS_CYPHER
from menhir.domain.namespace import (
    TenancyScheme,
    normalize_namespace,
    same_memory_scope_params,
    tenant_scope_cypher,
    tenant_scope_params,
    verified_memory_scope_cypher,
)
from menhir.domain.recall_visibility import default_recall_visibility_cypher
from menhir.domain.retirement_marker import stored_memory_retired_cypher
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.replaced_value_cypher import REPLACED_VALUE_FIELDS, replaced_value_match_cypher
from menhir.infrastructure.scalar_read_guards import (
    scalar_assertion_erasure_gate,
    scalar_assertion_visible,
    scalar_effective_by_cutoff,
    scalar_episode_visible,
    scalar_erasure_gate,
    scalar_row_visible,
    scalar_source_lookup,
    scalar_view_sources_check,
)

__all__ = ["TypedAssertionChangeReadMixin"]

#: A memory that more episodes than this mention is a hub (the user's own entity): no single message
#: can be named as the source of its text.
MENTION_CAP = 25


class TypedAssertionChangeReadMixin:
    """Read-only lookups behind the "later value" labels."""

    _neo4j: Any

    def _execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        raise NotImplementedError  # TypedAssertionWriteMixin provides it.

    def changed_values(
        self,
        *,
        namespace: str,
        episode_uuids: Collection[str] = (),
        memory_uuids: Collection[str] = (),
        assertion_ids: Collection[str] = (),
    ) -> dict[str, list[dict[str, Any]]]:
        """The stated values each item can come from, with the slot's current value.

        Keyed by the uuid asked for: an episode, a memory (through the episodes that mention it) or a
        typed assertion. Rows are those of `suppressible_provenance` and carry the same limit: a row
        only shows a shared source, so the caller must check the item's own text, and that the current
        value is later and different.

        An episode's source is its own uuid, the user turn it was projected from, or the turn it was
        admitted on. The last one links an agent's paraphrase to the turn it cites, which is enough
        for a label and not for hiding.
        """
        scope = {
            **tenant_scope_params(normalize_namespace(namespace)),
            **same_memory_scope_params(),
        }
        asked: dict[str, set[str]] = defaultdict(set)  # episode uuid -> uuids asked about
        for uuid in episode_uuids:
            asked[uuid].add(uuid)
        for memory, episode in self._mentioning_episodes(list(dict.fromkeys(memory_uuids)), scope):
            asked[episode].add(memory)
        turns = self._episode_turns(list(asked), scope)
        if not asked and not assertion_ids:
            return {}

        items: dict[str, set[str]] = defaultdict(set)  # assertion source id -> uuids asked about
        for episode, uuids in asked.items():
            for source in (episode, *turns.get(episode, ())):
                items[source] |= uuids
        dialect = dialect_for(self._neo4j)
        rows = self._execute(
            f"""
            MATCH (c:TypedAssertion)
            WHERE (c.episode_uuid IN $sources OR c.assertion_id IN $assertions)
              AND {tenant_scope_cypher("c", scheme=TenancyScheme.NAMESPACE_PROPERTY)}
              AND {scalar_assertion_visible("c")} AND NOT coalesce(c.superseded, false)
              AND c.operation IN {SETS_VALUE_OPS_CYPHER}
            WITH c, c.assertion_id AS assertion_id
            {scalar_assertion_erasure_gate("c", "assertion_id, c")}
            {scalar_effective_by_cutoff(dialect, assertion="c", bindings="assertion_id, c")}
            WITH assertion_id, c, c AS a
            {scalar_source_lookup(dialect)}
            WITH assertion_id, c, turn, episode WHERE turn IS NOT NULL OR episode IS NOT NULL
            {replaced_value_match_cypher(dialect, carry="assertion_id", only_later=True)}
            RETURN assertion_id, c.episode_uuid AS source_id, {REPLACED_VALUE_FIELDS}
            """,
            params={
                **scope, "sources": list(items), "assertions": list(dict.fromkeys(assertion_ids)),
                "scalar_read_cutoff": datetime.now(UTC).isoformat(),
            },
        )
        rows = self._still_stated(rows, scope)
        found: dict[str, list[dict[str, Any]]] = defaultdict(list)
        named = set(assertion_ids)
        for row in rows:
            for uuid in items.get(str(row["source_id"]), ()):
                found[uuid].append(dict(row))
            if row["assertion_id"] in named:
                found[str(row["assertion_id"])].append(dict(row))
        return dict(found)

    def _still_stated(self, rows: list[dict[str, Any]], scope: dict[str, Any]) -> list[dict[str, Any]]:
        """The rows whose message was not retired and whose current value rests only on readable messages.

        A View also folds later changes such as "I sold 17", so its latest setter being readable does not
        show that all of its value is. This is the check of `fetch_current_scalar_view_for_slot`.
        """
        if not rows:
            return []
        native = dialect_for(self._neo4j).native
        evidence = (
            "CALL { WITH n OPTIONAL MATCH (e)-[:MENTIONS]->(n) RETURN collect(e) AS view_evidence }" if native else "")
        visible = default_recall_visibility_cypher(
            "n", incoming_evidence="view_evidence" if native else None, native=native)
        views = {
            row["uuid"] for row in self._execute(
                f"""
                MATCH (n:Entity) WHERE n.uuid IN $views AND {verified_memory_scope_cypher("n")}
                {evidence}
                {scalar_view_sources_check("n")}
                RETURN n.uuid AS uuid, CASE WHEN {visible} AND withheld_view_sources = 0
                                            THEN true ELSE false END AS eligible
                """,
                params={**scope, "views": sorted({str(row["current_view_uuid"]) for row in rows})},
            ) if row["eligible"]
        }
        # Retiring a message marks its queue row and episode, never the turn itself.
        retired = {
            row["turn"] for row in self._execute(
                f"""
                MATCH (t:TurnEvidence) WHERE t.turn_id IN $turns
                MATCH (q:Episodic)-[:ADMITTED_ON]->(t)
                WHERE q.evidence_projection_of = t.turn_id AND {stored_memory_retired_cypher("q")}
                  AND {verified_memory_scope_cypher("q")}
                RETURN DISTINCT t.turn_id AS turn
                """,
                params={**scope, "turns": sorted({str(row["source_id"]) for row in rows})},
            )
        }
        return [row for row in rows if row["current_view_uuid"] in views and row["source_id"] not in retired]

    def _mentioning_episodes(
        self, memory_uuids: list[str], scope: dict[str, Any],
    ) -> list[tuple[str, str]]:
        """``(memory, episode)`` pairs, leaving out a memory that is mentioned too often to say."""
        if not memory_uuids:
            return []
        rows = self._execute(
            f"""
            MATCH (n:Entity)
            WHERE n.uuid IN $uuids AND {verified_memory_scope_cypher("n")} AND {scalar_row_visible("n")}
            CALL {{
                WITH n
                MATCH (epi:Episodic)-[:MENTIONS]->(n)
                RETURN epi LIMIT {MENTION_CAP + 1}
            }}
            WITH n, collect(epi) AS episodes
            WHERE size(episodes) <= {MENTION_CAP}
            UNWIND episodes AS epi
            WITH n, epi
            WHERE {verified_memory_scope_cypher("epi")} AND {scalar_episode_visible("epi")}
            RETURN n.uuid AS memory, epi.uuid AS episode
            """,
            params={**scope, "uuids": memory_uuids},
        )
        return [(str(row["memory"]), str(row["episode"])) for row in rows]

    def _episode_turns(self, episode_uuids: list[str], scope: dict[str, Any]) -> dict[str, set[str]]:
        """The readable user turns behind each episode, through the queue row that resolved to it."""
        if not episode_uuids:
            return {}
        rows = self._execute(
            f"""
            MATCH (q:Episodic)
            WHERE (q.uuid IN $uuids OR q.resolved_episode_uuid IN $uuids)
              AND {verified_memory_scope_cypher("q")} AND {scalar_episode_visible("q")}
            {scalar_erasure_gate("q", "q")}
            OPTIONAL MATCH (q)-[:ADMITTED_ON]->(t:TurnEvidence)
            RETURN q.uuid AS uuid, q.resolved_episode_uuid AS resolved,
                   q.evidence_projection_of AS turn, collect(DISTINCT t.turn_id) AS admitted
            """,
            params={**scope, "uuids": episode_uuids},
        )
        wanted = set(episode_uuids)
        turns: dict[str, set[str]] = defaultdict(set)
        for row in rows:
            behind = {str(turn) for turn in (row["turn"], *(row["admitted"] or ())) if turn}
            for episode in {str(row["uuid"]), str(row["resolved"] or "")} & wanted:
                turns[episode] |= behind
        named = sorted(set().union(*turns.values()))
        if not named:
            return {}
        live = {
            str(row["turn_id"]) for row in self._execute(
                f"""
                MATCH (t:TurnEvidence)
                WHERE t.turn_id IN $turns
                  AND {tenant_scope_cypher("t", scheme=TenancyScheme.NAMESPACE_PROPERTY)}
                  AND {scalar_row_visible("t")} AND NOT {stored_memory_retired_cypher("t")}
                RETURN t.turn_id AS turn_id
                """,
                params={**scope, "turns": named},
            )
        }
        return {episode: ids & live for episode, ids in turns.items()}
