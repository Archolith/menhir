"""Declared relationships: linking, supersession, and relationship reads.

Part of BaseWorkArtifactRepository; composed by menhir.infrastructure.base.work_artifact_base.
"""

from __future__ import annotations

from abc import ABC
from datetime import (
    datetime,
    timezone,
)
from typing import Any

from menhir.domain.work_artifact import (
    ABOUT_EDGE,
    ARTIFACT_RELATIONS,
    ARTIFACT_TYPES,
    DEFAULT_ARTIFACT_NAMESPACE,
    NAMESPACE_COMPATIBILITY_PARAMS,
    REFERENCES_TODO_EDGE,
    SUPERSEDES_EDGE,
    SUPERSESSION_PARAMS,
    TERMINAL_ANY,
    ArtifactStatus,
    namespace_compatibility_cypher,
    namespaces_are_compatible,
    supersession_cypher,
    relation_is_legal,
)
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher


class RelationshipMixin(ABC):
    """Declared relationships: linking, supersession, and relationship reads."""

    # ------------------------------------------------------------------
    # Declared relationships
    # ------------------------------------------------------------------

    def link_artifacts(
        self, source_uuid: str, target_uuid: str, relation: str
    ) -> dict[str, Any]:
        """Declare an artifact-to-artifact relationship.

        Never inferred. Type legality is decided against the *stored* types of
        both artifacts, so a caller cannot assert its way past the constraint.
        Refusals return a reason rather than raising -- a rejected declaration
        is a data-quality signal about the caller's input.
        """
        if relation not in ARTIFACT_RELATIONS:
            return {
                "linked": False,
                "reason": "unsupported_relation",
                "relation": relation,
            }

        rows = self.neo4j.execute(
            """
            MATCH (s:WorkArtifact {artifact_uuid: $source_uuid})
            MATCH (t:WorkArtifact {artifact_uuid: $target_uuid})
            RETURN s.artifact_type AS source_type, t.artifact_type AS target_type,
                   s.namespace AS source_ns, t.namespace AS target_ns
            """,
            {"source_uuid": source_uuid, "target_uuid": target_uuid},
        )
        if not rows:
            return {
                "linked": False,
                "reason": "artifact_not_found",
                "relation": relation,
            }

        row = rows[0]
        ok, reason = relation_is_legal(relation, row["source_type"], row["target_type"])
        if not ok:
            return {"linked": False, "reason": reason, "relation": relation}

        # CF-48: the rule lives in the domain beside `supersession_cypher`, which enforces the
        # same namespace compatibility for the one relation this method refuses.
        if not namespaces_are_compatible(row["source_ns"], row["target_ns"]):
            return {
                "linked": False,
                "reason": "namespace_incompatible",
                "relation": relation,
            }

        edge_type = ARTIFACT_RELATIONS[relation][0]
        self.neo4j.execute(
            f"""
            MATCH (s:WorkArtifact {{artifact_uuid: $source_uuid}})
            MATCH (t:WorkArtifact {{artifact_uuid: $target_uuid}})
            MERGE (s)-[:{edge_type}]->(t)
            """,
            {"source_uuid": source_uuid, "target_uuid": target_uuid},
        )
        return {"linked": True, "relation": relation, "edge_type": edge_type}

    def supersede_artifact(self, new_uuid: str, old_uuid: str) -> dict[str, Any]:
        """Supersede one artifact with another, atomically.

        One Cypher statement, for the same reason ``resolve_todo`` is: the edge
        and the status move together or neither does. Two calls would allow a
        SUPERSEDES edge pointing at an artifact still marked APPROVED, or a
        SUPERSEDED artifact with no record of what replaced it.

        This is the only path that creates SUPERSEDES; ``link_artifacts``
        refuses the relation so an edge can never imply a status change it did
        not make. Same-type only, and an already-superseded artifact is refused
        rather than re-superseded, so the recorded replacement stays the one
        that applied. A terminal replacement is refused too, which keeps
        SUPERSEDES acyclic (#678); chains must therefore be recorded oldest first.
        """
        now = datetime.now(timezone.utc).isoformat()
        first_uuid, second_uuid = sorted((new_uuid, old_uuid))
        rows = self.neo4j.execute(
            """
            MATCH (first:WorkArtifact {artifact_uuid: $first_uuid})
            SET first.lifecycle_revision = coalesce(first.lifecycle_revision, 0) + 1
            WITH first
            MATCH (second:WorkArtifact {artifact_uuid: $second_uuid})
            SET second.lifecycle_revision = coalesce(second.lifecycle_revision, 0) + 1
            WITH first, second
            WITH CASE WHEN first.artifact_uuid = $new_uuid THEN first ELSE second END AS new,
                 CASE WHEN first.artifact_uuid = $old_uuid THEN first ELSE second END AS old
            WHERE """
            + supersession_cypher()
            + f"""
            MERGE (new)-[:{SUPERSEDES_EDGE}]->(old)
            SET old.status = $superseded, old.status_changed_at = $now, old.updated_at = $now
            RETURN count(old) AS applied
            """,
            {
                "new_uuid": new_uuid,
                "old_uuid": old_uuid,
                "first_uuid": first_uuid,
                "second_uuid": second_uuid,
                # CF-48: bound by the domain's own `supersession_cypher`, from `TERMINAL_ANY`.
                **SUPERSESSION_PARAMS,
                "known_types": sorted(ARTIFACT_TYPES),
                "superseded": ArtifactStatus.SUPERSEDED,
                "default_ns": DEFAULT_ARTIFACT_NAMESPACE,
                "now": now,
            },
        )
        if rows and int(rows[0].get("applied", 0)) > 0:
            return {"applied": True, "status": ArtifactStatus.SUPERSEDED}
        # Diagnostic read after the refusal, outside the write; it only names the reason.
        replacement = self.neo4j.execute(
            "MATCH (new:WorkArtifact {artifact_uuid: $uuid}) RETURN new.status AS status",
            {"uuid": new_uuid},
        )
        if replacement and replacement[0].get("status") in TERMINAL_ANY:
            return {"applied": False, "reason": "replacement_terminal"}
        return {
            "applied": False,
            "reason": "type_mismatch_already_terminal_or_namespace_incompatible",
        }

    def link_subject(self, artifact_uuid: str, entity_uuid: str) -> dict[str, Any]:
        """Declare what an artifact is ABOUT.

        Targets an existing durable semantic :Entity rather than a bespoke
        subject label: "OAuth" already exists as one, and a second identity for
        the same concept is exactly the duplication the modeling primitives
        forbid. Structural nodes are ineligible -- a file is not a subject.
        """
        rows = self.neo4j.execute(
            f"""
            MATCH (a:WorkArtifact {{artifact_uuid: $artifact_uuid}})
            MATCH (e:Entity {{uuid: $entity_uuid}})
            WHERE e.scope = 'PERSISTENT' AND e.structure_role IS NULL
            MERGE (a)-[:{ABOUT_EDGE}]->(e)
            RETURN count(e) AS linked
            """,
            {"artifact_uuid": artifact_uuid, "entity_uuid": entity_uuid},
        )
        if rows and int(rows[0].get("linked", 0)) > 0:
            return {"linked": True, "edge_type": ABOUT_EDGE}
        return {"linked": False, "reason": "entity_ineligible_or_not_found"}

    def link_todo(self, artifact_uuid: str, todo_uuid: str) -> dict[str, Any]:
        """Declare that an artifact references an operational todo.

        Named distinctly from a generic REFERENCES because a graph accumulating
        several referent classes should not overload one edge type, and
        traversals are type-specific.
        """
        rows = self.neo4j.execute(
            f"""
            MATCH (a:WorkArtifact {{artifact_uuid: $artifact_uuid}})
            MATCH (t:Todo {{uuid: $todo_uuid}})
            WHERE {namespace_compatibility_cypher()}
            MERGE (a)-[:{REFERENCES_TODO_EDGE}]->(t)
            RETURN count(t) AS linked
            """,
            {
                "artifact_uuid": artifact_uuid,
                "todo_uuid": todo_uuid,
                # CF-48: bound by the domain's own `namespace_compatibility_cypher`.
                **NAMESPACE_COMPATIBILITY_PARAMS,
            },
        )
        if rows and int(rows[0].get("linked", 0)) > 0:
            return {"linked": True, "edge_type": REFERENCES_TODO_EDGE}
        return {"linked": False, "reason": "todo_not_found_or_namespace_incompatible"}

    def artifact_relationships(
        self, artifact_uuid: str, *, namespace: str | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        """Declared relationships in both directions, plus subjects and todos."""
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        ns = str(namespace).strip() if namespace is not None else ""
        scope_params = tenant_scope_params(ns or None)
        edge_types = [spec[0] for spec in ARTIFACT_RELATIONS.values()] + [
            SUPERSEDES_EDGE
        ]
        outgoing = self.neo4j.execute(
            f"""
            MATCH (a:WorkArtifact {{artifact_uuid: $uuid}})-[r]->(t:WorkArtifact)
            WHERE type(r) IN $edge_types AND t.artifact_uuid IS NOT NULL
              AND {tenant_scope_cypher("a")} AND {tenant_scope_cypher("t")}
            {row_erasure_gate_cypher("a", "a, r, t", id_prop="artifact_uuid")}
            {row_erasure_gate_cypher("t", "r, t", id_prop="artifact_uuid")}
            RETURN type(r) AS relation, t.artifact_uuid AS target_uuid,
                   t.title AS target_title, t.artifact_type AS target_type
            """,
            {"uuid": artifact_uuid, "edge_types": edge_types, **scope_params},
        )
        incoming = self.neo4j.execute(
            f"""
            MATCH (s:WorkArtifact)-[r]->(a:WorkArtifact {{artifact_uuid: $uuid}})
            WHERE type(r) IN $edge_types AND s.artifact_uuid IS NOT NULL
              AND {tenant_scope_cypher("a")} AND {tenant_scope_cypher("s")}
            {row_erasure_gate_cypher("a", "s, r, a", id_prop="artifact_uuid")}
            {row_erasure_gate_cypher("s", "s, r", id_prop="artifact_uuid")}
            RETURN type(r) AS relation, s.artifact_uuid AS source_uuid,
                   s.title AS source_title, s.artifact_type AS source_type
            """,
            {"uuid": artifact_uuid, "edge_types": edge_types, **scope_params},
        )
        subjects = self.neo4j.execute(
            f"""
            MATCH (a:WorkArtifact {{artifact_uuid: $uuid}})-[:{ABOUT_EDGE}]->(e:Entity)
            WHERE e.uuid IS NOT NULL
              AND {tenant_scope_cypher("a")} AND {tenant_scope_cypher("e")}
            {row_erasure_gate_cypher("a", "a, e", id_prop="artifact_uuid")}
            {row_erasure_gate_cypher("e", "e")}
            RETURN e.uuid AS entity_uuid, e.name AS name
            """,
            {"uuid": artifact_uuid, **scope_params},
        )
        todos = self.neo4j.execute(
            f"""
            MATCH (a:WorkArtifact {{artifact_uuid: $uuid}})-[:{REFERENCES_TODO_EDGE}]->(t:Todo)
            WHERE t.uuid IS NOT NULL
              AND {tenant_scope_cypher("a")} AND {tenant_scope_cypher("t")}
            RETURN t.uuid AS todo_uuid, t.status AS status
            """,
            {"uuid": artifact_uuid, **scope_params},
        )
        return {
            "outgoing": [r for r in outgoing if r.get("relation")],
            "incoming": incoming,
            "subjects": subjects,
            "todos": todos,
        }
