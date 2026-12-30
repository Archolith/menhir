"""Take over rows that earlier identities left under a project's name.

Part of StructureGraphWriter; composed by menhir.infrastructure.structure_queries.
"""

from __future__ import annotations

# Rows of the name that this publish may take. The publication guard has proved that no other bound
# identity has a project row here, but one can still have documents, and those stay its own.
_ADOPTABLE = """
    OPTIONAL MATCH (i:ProjectIdentity)
    WHERE i.project_id <> $project_id AND coalesce(i.state, 'bound') = 'bound'
    WITH collect(i.project_id) AS bound_ids
    MATCH (o:Entity {structure_project: $project})
    WHERE o.structure_role IS NOT NULL AND NOT coalesce(o.structure_project_id, '') IN bound_ids
"""

# The publisher's scanned rows left under another name. A scan MERGEs on the name, so without this it
# would add a second row with the same id and path, which the unique constraint refuses. The publication
# guard has proved there is no project row there. Ingested documents may be filed under any name, so
# they stay.
_MOVE_OWN_ROWS = """
    MATCH (own:Entity {structure_project_id: $project_id})
    WHERE own.structure_path IS NOT NULL AND own.structure_project <> $project
      AND (own.structure_role <> 'document' OR own.source = 'project-scan')
    SET own.structure_project = $project
"""

# One line per losing row: the publisher's own row is kept, then an unstamped one (the stored file times
# include it), then another identity's. The publisher's documents under other names count too: a second
# row stamped with its id would break the unique constraint.
_DUPLICATES = (
    _ADOPTABLE
    + """
    WITH collect(o) AS named
    OPTIONAL MATCH (own:Entity {structure_project_id: $project_id})
    WHERE own.structure_path IS NOT NULL AND own.structure_project <> $project
    WITH named, collect(own) AS elsewhere
    UNWIND named + elsewhere AS o
    WITH o WHERE o.structure_path IS NOT NULL
    WITH o, CASE WHEN o.structure_project_id = $project_id THEN 0
                 WHEN o.structure_project_id IS NULL THEN 1 ELSE 2 END AS rank
    ORDER BY rank, o.uuid
    WITH o.structure_path AS path, collect(o) AS same_path
    WHERE size(same_path) > 1 AND any(x IN same_path WHERE x.structure_project = $project)
    WITH same_path[0] AS kept, same_path[1..] AS losing
    UNWIND losing AS old
    WITH kept, old
"""
)


class AdoptMixin:
    """Leave one row per path under the name, owned by the publishing identity."""

    def _adopt_rows_under_name(self, project_name: str, project_id: str | None) -> None:
        """Merge duplicate rows and stamp what an unbound identity left behind (#915, #907).

        Call it after the stored mtimes are read, so that an adopted file counts as changed, and before
        the first prune or MERGE. Merging must come before stamping: two rows on one path cannot both
        carry the publisher's id under the unique constraint.
        """
        if not project_id:
            return
        params = {"project": project_name, "project_id": project_id}
        for query in self._adopt_statements():
            self.neo4j.execute(query, params)

    def rows_to_adopt(self, project_name: str, project_id: str | None) -> list[dict[str, object]]:
        """What `adopt_rows` would touch, so that a caller can plan for it; nothing when it is not needed.

        That is a row another identity left behind, a row without an id, which may double one of the
        publisher's own, and one of its own rows under another name.
        """
        if not project_id:
            return []
        columns = "o.structure_path AS path, o.structure_role AS role, o.source AS source"
        params = {"project": project_name, "project_id": project_id}
        return [
            *self.neo4j.execute(
                _ADOPTABLE
                + f"""
      AND o.structure_path IS NOT NULL AND coalesce(o.structure_project_id, '') <> $project_id
      AND (o.structure_project_id IS NOT NULL OR o.structure_role <> 'document' OR o.source = 'project-scan')
    RETURN {columns}
""",
                params,
            ),
            *self.neo4j.execute(
                f"""
                MATCH (o:Entity {{structure_project_id: $project_id}})
                WHERE o.structure_path IS NOT NULL AND o.structure_project <> $project
                  AND (o.structure_role <> 'document' OR o.source = 'project-scan')
                RETURN {columns}
                """,
                params,
            ),
        ]

    def adopt_rows(self, project_name: str, project_id: str | None) -> None:
        self._adopt_rows_under_name(project_name, project_id)

    @staticmethod
    def _adopt_statements() -> list[str]:
        def move(rel_type: str, key: str | None = None) -> str:
            props = f" {{{key}: coalesce(r.{key}, '')}}" if key else ""
            role = "WHERE old.structure_role = 'project'" if key else ""
            return (
                _DUPLICATES
                + f"""
    MATCH (source)-[r:{rel_type}]->(old) {role}
    MERGE (source)-[moved:{rel_type}{props}]->(kept)
    ON CREATE SET moved = properties(r)
"""
            )

        return [
            _MOVE_OWN_ROWS,
            # Lock the losing rows before their links are read: on Neo4j a link committed between the
            # moves and the delete would otherwise be deleted with the row. It must write a label: from
            # Neo4j 2026.11 a property write no longer holds off new links.
            _DUPLICATES + "    SET old:Entity, old.structure_role = old.structure_role\n",
            # A stale DEFINES edge can cross projects. Only remove the loser's own symbols,
            # preserving any that a name-keyed edge write also linked to the kept row.
            _DUPLICATES
            + """
    MATCH (old)-[:DEFINES]->(s:Entity {structure_role: 'symbol'})
    WHERE s.structure_project = old.structure_project
      AND (s.structure_project_id = old.structure_project_id
           OR (s.structure_project_id IS NULL AND old.structure_project_id IS NULL))
      AND NOT (kept)-[:DEFINES]->(s)
    DETACH DELETE s
""",
            # A memory anchored to the losing row stays stale if that row was marked changed.
            _DUPLICATES
            + """
    WITH kept, old WHERE old.structure_dirty = true
    WITH kept, max(old.dirty_at) AS dirty_at
    SET kept.dirty_at = CASE WHEN kept.dirty_at IS NULL OR dirty_at > kept.dirty_at
                             THEN dirty_at ELSE kept.dirty_at END,
        kept.structure_dirty = true
""",
            move("ANCHORED_TO"),
            move("REFERENCES_FILE"),
            move("CALLS", "mechanism"),
            move("CONTAINS_REPO", "rel_path"),
            _DUPLICATES + "    DETACH DELETE old\n",
            _ADOPTABLE
            + """
      AND o.structure_project_id IS NOT NULL AND o.structure_project_id <> $project_id
    SET o.structure_project_id = $project_id, o.file_mtime = null
""",
        ]
