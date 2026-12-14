"""Correlation existence, merge metadata, and veto checks.

Part of CorrelationRepository; composed by menhir.infrastructure.correlation_queries.
"""

from __future__ import annotations

from typing import Any

class CorrelationVetoMixin:
    """Correlation existence, merge metadata, and veto checks."""

    def correlation_exists(self, uuid_a: str, uuid_b: str) -> bool:
        """Check whether a RELATES_TO edge exists between two entities."""
        rows = self._neo4j.execute(
            """
            MATCH (a:Entity {uuid: $a})-[r:RELATES_TO]-(b:Entity {uuid: $b})
            WHERE r.type = 'correlation'
            RETURN count(r) AS cnt
            """,
            params={"a": uuid_a, "b": uuid_b},
        )
        return bool(rows and int(rows[0].get("cnt", 0)) > 0)

    def fetch_entity_merge_metadata(
        self,
        uuids: list[str],
    ) -> list[dict[str, Any]]:
        """Fetch minimal metadata for a list of entity UUIDs to support merge decisions."""
        if not uuids:
            return []
        rows = self._neo4j.execute(
            """
            MATCH (n:Entity)
            WHERE n.uuid IN $uuids
            RETURN n.uuid AS uuid,
                   n.name AS name,
                   n.summary AS summary,
                   n.content AS content,
                   n.source AS source,
                   n.source_confidence AS source_confidence,
                   n.scope AS scope,
                   n.created_at AS created_at,
                   n.structure_role AS structure_role
            ORDER BY n.uuid
            """,
            params={"uuids": uuids},
        )
        return [dict(r) for r in rows]

    def check_co_mention_veto(
        self,
        uuid_a: str,
        uuid_b: str,
    ) -> bool:
        """Co-mention veto: if both entities are MENTIONED by the same episode, they are distinct.

        Returns True if a veto applies (both nodes co-mentioned), False otherwise.

        The provenance edge is ``(:Episodic)-[:MENTIONS]->(:Entity)`` -- see
        ``schema.EDGE_LABELS``. This query previously used a non-existent
        ``MENTIONED_IN`` type, so it matched nothing and the veto never fired
        (fail-open). Matched undirected so the direction of the edge cannot
        silently break it again.
        """
        rows = self._neo4j.execute(
            """
            MATCH (a:Entity {uuid: $a})-[:MENTIONS]-(ep:Episodic)
            MATCH (b:Entity {uuid: $b})-[:MENTIONS]-(ep)
            RETURN count(ep) AS shared_episodes
            """,
            params={"a": uuid_a, "b": uuid_b},
        )
        if rows:
            shared_count = int(rows[0].get("shared_episodes", 0) or 0)
            return shared_count > 0
        return False

    def fetch_pair_name_embeddings(
        self,
        uuid_a: str,
        uuid_b: str,
    ) -> tuple[list[float] | None, list[float] | None]:
        """Read-only: the stored ``name_embedding`` of each entity (``None`` when absent).

        Used by the similarity floor in ``CorrelationService``: the pair cosine is computed from
        vectors already on the nodes, so it makes no embedding call.
        """
        rows = self._neo4j.execute(
            """
            MATCH (n:Entity)
            WHERE n.uuid IN [$a, $b]
            RETURN n.uuid AS uuid, n.name_embedding AS embedding
            """,
            params={"a": uuid_a, "b": uuid_b},
        )
        by_uuid = {str(r.get("uuid")): r.get("embedding") for r in rows or []}

        def _vec(value: Any) -> list[float] | None:
            return [float(x) for x in value] if value else None

        return _vec(by_uuid.get(uuid_a)), _vec(by_uuid.get(uuid_b))

    def check_anchor_project_veto(
        self,
        uuid_a: str,
        uuid_b: str,
    ) -> bool:
        """Anchor-project veto: veto when both entities are anchored and their project sets differ.

        Identical anchor sets (single or multi) are not vetoed (#888); an unanchored side never vetoes.
        """
        rows = self._neo4j.execute(
            """
            MATCH (a:Entity {uuid: $a})-[:ANCHORED_TO]->(proj_a)
            WITH collect(DISTINCT proj_a) AS projs_a
            MATCH (b:Entity {uuid: $b})-[:ANCHORED_TO]->(proj_b)
            WITH projs_a, collect(DISTINCT proj_b) AS projs_b
            RETURN size(projs_a) > 0
                   AND (any(p IN projs_a WHERE NOT p IN projs_b)
                        OR any(p IN projs_b WHERE NOT p IN projs_a)) AS veto_applies
            """,
            params={"a": uuid_a, "b": uuid_b},
        )
        if rows:
            return bool(rows[0].get("veto_applies", False))
        return False

    def check_ineligible_node_veto(
        self,
        survivor_uuid: str,
        absorbed_uuid: str,
    ) -> bool:
        r"""Ineligible-node veto: structural or path-shaped nodes must never merge.

        The rule lives in `_INELIGIBLE_ROLE_PREDICATE` and is interpolated here rather than
        restated, because restating it is exactly how this drifted: structural nodes, derived
        nodes (`is_view` / `is_quantstate` / `view_kind`), and path-shaped names.

        Returns True if EITHER node is ineligible (veto applies), False otherwise.
        """
        rows = self._neo4j.execute(
            f"""
            MATCH (n:Entity) WHERE n.uuid IN [$a, $b]
            WITH n, ({self._ineligible_role_predicate}) AS ineligible_node
            RETURN count(CASE WHEN ineligible_node THEN 1 END) > 0 AS ineligible
            """,
            params={
                "a": survivor_uuid,
                "b": absorbed_uuid,
                "ineligible_path_regex": self._INELIGIBLE_PATH_REGEX,
            },
        )
        if rows:
            return bool(rows[0].get("ineligible", False))
        return False
