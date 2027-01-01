"""Keep the graph row of a removed file while a memory or todo still points at it.

Part of StructureGraphWriter; composed by menhir.infrastructure.structure_queries.
"""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.cypher_dialect import dialect_for

# The role of a row whose file is gone. Such a row has no symbols, no code links and no stored time.
REMOVED_FILE_ROLE = "removed_file"

_KEPT_LINKS = "['ANCHORED_TO', 'REFERENCES_FILE']"


class RetireMixin:
    """Retire file rows, and collect the retired rows that nothing points at (#910)."""

    def _retire_rows(
        self, project_name: str, project_id: str | None, condition: str, params: dict[str, Any]
    ) -> int:
        """Turn the owned rows `n` that match *condition* into removed-file rows.

        The scan that sees the path again finds the same row by its key and gives it its role back, so the
        memory and todo links survive. The change mark stays: a memory older than the removal is stale.
        """
        retired = 0
        for owner in self._owner_arms("n", project_id):
            values = {**self._owner_params(project_name, project_id), **params}
            self.neo4j.execute(
                f"""
                MATCH (n:Entity)-[:DEFINES]->(sym:Entity {{structure_role: 'symbol'}})
                WHERE {owner} AND ({condition})
                  AND {self._joined_symbol_owner(project_id)}
                WITH DISTINCT sym
                OPTIONAL MATCH (dep:Entity)-[:PROOF_USES|STATEMENT_USES]->(sym)
                WHERE ({" OR ".join(self._owner_arms("dep", project_id))})
                SET dep.proof_state = 'pending', dep.proof_artifact = null, dep.proof_generation = null
                WITH DISTINCT sym
                DETACH DELETE sym
                """,
                values,
            )
            rows = self.neo4j.execute(
                f"""
                MATCH (n:Entity)
                WHERE {owner} AND {condition}
                SET n.structure_role = '{REMOVED_FILE_ROLE}', n.file_mtime = null,
                    n.symbols_truncated = false, n.structure_test_runner = '',
                    n.structure_dirty = true, n.dirty_at = {self._edge_clock_expression}
                WITH n
                OPTIONAL MATCH (n)-[r]-()
                WHERE NOT (type(r) IN {_KEPT_LINKS} AND endNode(r) = n)
                DELETE r
                RETURN count(DISTINCT n) AS deleted
                """,
                {**values, **dialect_for(self.neo4j).now_params("now")},
            )
            retired += int(rows[0].get("deleted", 0)) if rows else 0
        return retired

    def _collect_removed_files(self, project_name: str, project_id: str | None) -> int:
        """Delete the retired rows without links. Only after a complete scan, as its last prune.

        Two statements: the first write-locks every retired row, so on Neo4j a link that committed first is
        seen by the second and a later one waits. It must write a label: from Neo4j 2026.11 a property
        write no longer holds off new links. Plain DELETE, so a link can never be removed here.
        """
        collected = 0
        for owner in self._owner_arms("n", project_id):
            params = self._owner_params(project_name, project_id)
            match = f"MATCH (n:Entity {{structure_role: '{REMOVED_FILE_ROLE}'}}) WHERE {owner}"
            self.neo4j.execute(f"{match} SET n:Entity, n.structure_role = '{REMOVED_FILE_ROLE}'", params)
            rows = self.neo4j.execute(
                f"{match} AND NOT (n)--() DELETE n RETURN count(*) AS deleted", params
            )
            collected += int(rows[0].get("deleted", 0)) if rows else 0
        return collected
