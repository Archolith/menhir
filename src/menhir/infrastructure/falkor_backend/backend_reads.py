"""Embedding health, symbol queries, and backend misc reads.

Part of FalkorBackend; composed by menhir.infrastructure.falkor_backend.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from menhir.domain.candidate_write import CandidateWrite
    from menhir.infrastructure.graph_structure_reads import GraphStructureReads


class BackendReadsMixin:
    """Embedding health, symbol queries, and backend misc reads."""

    def embedding_dimension_health(self, expected_dim: int) -> dict[str, object]:
        from menhir.infrastructure.embedding_dimensions import embedding_dimension_health


        def dimension_rows(match: str, alias: str, prop: str) -> list[dict[str, Any]]:
            # The Falkor driver decodes Vectorf32 as a list, while Cypher size() rejects it.
            # Page by graph ID to bound the vectors held in memory during the health sweep.
            counts: dict[int, int] = {}
            after = -1
            while True:
                rows = self._store.execute(
                    f"MATCH {match} WHERE {alias}.{prop} IS NOT NULL AND id({alias}) > $after "
                    f"RETURN id({alias}) AS row_id, {alias}.{prop} AS vector "
                    "ORDER BY row_id LIMIT 256",
                    params={"after": after},
                )
                for row in rows:
                    dim = len(row["vector"])
                    counts[dim] = counts.get(dim, 0) + 1
                if len(rows) < 256:
                    break
                after = rows[-1]["row_id"]
            return [{"dim": dim, "count": count} for dim, count in counts.items()]

        return embedding_dimension_health(
            self._store, expected_dim=expected_dim, dimension_rows=dimension_rows
        )

    def facet_graph_reader(self, *, namespace: str | None = None) -> Any:
        from menhir.infrastructure.facet_graph_reader import Neo4jFacetGraphReader

        return Neo4jFacetGraphReader(self._store, namespace=namespace)

    def query_symbols(self, project: str, path: str = "") -> dict[str, Any]:
        """Return symbols for a normalized file path, directory prefix (trailing /), or whole project."""
        if not path:
            sym_rows = self._store.execute(
                """
                MATCH (sym:Entity {structure_project: $p, structure_role: 'symbol'})
                RETURN sym.name AS name, sym.symbol_kind AS kind,
                       sym.symbol_signature AS sig, sym.content AS doc,
                       sym.symbol_line AS line, sym.symbol_parent AS parent,
                       sym.symbol_decorator AS decorator,
                       sym.structure_path AS fqpath
                ORDER BY sym.structure_path, sym.symbol_line, sym.name
                """,
                {"p": project},
            )
            trunc_rows = self._store.execute(
                """
                MATCH (f:Entity {structure_project: $p, symbols_truncated: true})
                RETURN count(f) > 0 AS any_truncated
                """,
                {"p": project},
            )
        elif path.endswith("/"):
            sym_rows = self._store.execute(
                """
                MATCH (sym:Entity {structure_project: $p, structure_role: 'symbol'})
                WHERE sym.structure_path STARTS WITH $prefix
                RETURN sym.name AS name, sym.symbol_kind AS kind,
                       sym.symbol_signature AS sig, sym.content AS doc,
                       sym.symbol_line AS line, sym.symbol_parent AS parent,
                       sym.symbol_decorator AS decorator,
                       sym.structure_path AS fqpath
                ORDER BY sym.structure_path, sym.symbol_line, sym.name
                """,
                {"p": project, "prefix": path},
            )
            trunc_rows = self._store.execute(
                """
                MATCH (f:Entity {structure_project: $p, symbols_truncated: true})
                WHERE f.structure_path STARTS WITH $prefix
                RETURN count(f) > 0 AS any_truncated
                """,
                {"p": project, "prefix": path},
            )
        else:
            sym_rows = self._store.execute(
                """
                MATCH (sym:Entity {structure_project: $p, structure_role: 'symbol'})
                WHERE sym.structure_path STARTS WITH $prefix
                RETURN sym.name AS name, sym.symbol_kind AS kind,
                       sym.symbol_signature AS sig, sym.content AS doc,
                       sym.symbol_line AS line, sym.symbol_parent AS parent,
                       sym.symbol_decorator AS decorator,
                       sym.structure_path AS fqpath
                ORDER BY sym.symbol_line, sym.name, sym.structure_path
                """,
                {"p": project, "prefix": path + "::"},
            )
            trunc_rows = self._store.execute(
                """
                MATCH (f:Entity {structure_project: $p, structure_path: $file_path})
                RETURN coalesce(f.symbols_truncated, false) AS any_truncated
                """,
                {"p": project, "file_path": path},
            )

        symbols = [
            {
                "name": str(r.get("name", "")),
                "kind": str(r.get("kind", "")),
                "sig": str(r.get("sig", "")),
                "doc": str(r.get("doc", "")),
                "line": int(r["line"]) if r.get("line") is not None else 0,
                "parent": str(r.get("parent", "")),
                "decorator": str(r.get("decorator", "")),
            }
            for r in sym_rows
        ]
        any_truncated = (
            bool(trunc_rows[0].get("any_truncated", False)) if trunc_rows else False
        )
        return {"symbols": symbols, "truncated": any_truncated}

    def fetch_assertion_candidate_metadata(
        self, assertion_ids: list[str]
    ) -> list[dict[str, object]]:
        """Hydrate scoring/display fields for surfaced :TypedAssertion observations by id."""
        if not assertion_ids:
            return []
        return self._store.execute(
            """
            MATCH (a:TypedAssertion)
            WHERE a.assertion_id IN $ids
              AND NOT coalesce(a.superseded, false)
              AND NOT coalesce(a.binding_pending, false)
            RETURN a.assertion_id AS assertion_id, a.stated_span AS stated_span,
                   a.subject_uuid AS subject_uuid, a.subject_display AS subject_display,
                   a.attribute AS attribute, a.scope AS scope, a.value_kind AS value_kind,
                   a.unit AS unit, a.namespace AS namespace, a.evidence_tier AS evidence_tier,
                   a.operation AS operation, a.value AS value, toString(a.valid_at) AS valid_at
            """,
            params={"ids": list(assertion_ids)},
        )

    def structure_reads(self) -> GraphStructureReads:
        from menhir.infrastructure.graph_structure_reads import GraphStructureReads

        return GraphStructureReads(self._store)

    def phase_one_constraint_duplicates(self) -> dict[str, int]:
        from menhir.infrastructure.schema import PHASE_ONE_REQUIRED_CONSTRAINTS

        counts: dict[str, int] = {}
        for name, _type, _entity, labels, properties in PHASE_ONE_REQUIRED_CONSTRAINTS:
            label = ":".join(f"`{item}`" for item in labels)
            present = " AND ".join(f"n.`{prop}` IS NOT NULL" for prop in properties)
            keys = ", ".join(f"n.`{prop}` AS k{idx}" for idx, prop in enumerate(properties))
            rows = self._store.execute(
                f"MATCH (n:{label}) WHERE {present} "
                f"WITH {keys}, count(*) AS n WHERE n > 1 RETURN count(*) AS duplicates"
            )
            value = int(rows[0].get("duplicates", 0)) if rows else 0
            if value:
                counts[name] = value
        return counts

    def fetch_node_namespaces(self, uuids: list[str]) -> dict[str, str]:
        wanted = list(dict.fromkeys(str(u) for u in uuids if u))
        if not wanted:
            return {}
        rows = self._namespace_rows(
            "MATCH (n:Entity) WHERE n.uuid IN $uuids "
            "RETURN n.uuid AS uuid, "
            "coalesce(n.namespace, n.group_id) AS namespace",
            wanted,
        )
        # An entity in the default namespace may store none: it is found, so it needs no full scan.
        missing = [u for u in wanted if u not in rows]
        if missing:
            rows.update(self._namespace_rows(
                "MATCH (n) WHERE n.uuid IN $uuids "
                "RETURN n.uuid AS uuid, "
                "coalesce(n.namespace, n.group_id) AS namespace",
                missing,
            ))
        return {uuid: namespace for uuid, namespace in rows.items() if namespace}

    def _namespace_rows(self, query: str, uuids: list[str]) -> dict[str, str]:
        rows = self._store.execute(query, params={"uuids": uuids})
        return {
            str(r["uuid"]): str(r.get("namespace") or "")
            for r in (rows or [])
            if r.get("uuid")
        }

    def fetch_artifact_source_owner(self, source_uuid: str) -> str | None:
        rows = self._store.execute(
            """
            MATCH (a:WorkArtifact)-[:EMBODIED_IN]->(s:ArtifactSource {source_uuid: $source_uuid})
            RETURN a.artifact_uuid AS artifact_uuid
            """,
            {"source_uuid": source_uuid},
        )
        return rows[0].get("artifact_uuid") if rows else None

    def write_approved_candidate(
        self,
        *,
        candidate_uuid: str,
        approval_token: str,
        namespace: str | None,
        subject_uuid: str,
        write: CandidateWrite,
        read_epoch: int | None,
        extra_source_uuids: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Native FalkorDBLite implementation: one fenced statement (design E3 Revision 2)."""
        from menhir.infrastructure.candidate_write_repository import write_approved_candidate

        return write_approved_candidate(
            self._store,
            candidate_uuid=candidate_uuid,
            approval_token=approval_token,
            namespace=namespace,
            subject_uuid=subject_uuid,
            write=write,
            read_epoch=read_epoch,
            extra_source_uuids=extra_source_uuids,
        )

    def read_candidate_approval(
        self, *, uuid: str, namespace: str | None
    ) -> dict[str, Any] | None:
        """Read a candidate's approval state for the approval saga."""
        from menhir.infrastructure.candidate_approval_repository import read_candidate_approval

        return read_candidate_approval(self._store, uuid=uuid, namespace=namespace)

    def pending_candidate_assertion_ids(
        self, *, uuid: str, namespace: str | None
    ) -> list[str]:
        """The assertion ids a candidate's turn evidence founds that are still pending."""
        from menhir.infrastructure.candidate_approval_repository import (
            pending_candidate_assertion_ids,
        )

        return pending_candidate_assertion_ids(self._store, uuid=uuid, namespace=namespace)

    def unembedded_candidate_assertions(
        self, *, uuid: str | None, limit: int
    ) -> list[dict[str, Any]]:
        """Approval-founded scalar assertions still missing a name embedding."""
        from menhir.infrastructure.candidate_approval_repository import (
            unembedded_candidate_assertions,
        )

        return unembedded_candidate_assertions(self._store, uuid=uuid, limit=limit)

    def store_candidate_assertion_vectors(
        self, *, rows: list[dict[str, Any]], embed_version: str
    ) -> int:
        """Set missing name embeddings on rows that still match their read snapshot."""
        from menhir.infrastructure.candidate_approval_repository import (
            store_candidate_assertion_vectors,
        )

        return store_candidate_assertion_vectors(
            self._store, rows=rows, embed_version=embed_version
        )

    def claim_candidate_approval(
        self,
        *,
        uuid: str,
        namespace: str | None,
        subject_uuid: str,
        token: str,
        tier: str,
        started_at: str,
        allowed_from: tuple[str, ...] = ("pending", "failed"),
    ) -> dict[str, Any] | None:
        """Claim a candidate for approval, stamping its token, tier and start time."""
        from menhir.infrastructure.candidate_approval_repository import claim_candidate_approval

        return claim_candidate_approval(
            self._store,
            uuid=uuid,
            namespace=namespace,
            subject_uuid=subject_uuid,
            token=token,
            tier=tier,
            started_at=started_at,
            allowed_from=allowed_from,
        )

    def fail_candidate_approval(
        self, *, uuid: str, namespace: str | None, token: str, code: str
    ) -> bool:
        """Mark a claimed candidate approval as failed with ``code``."""
        from menhir.infrastructure.candidate_approval_repository import fail_candidate_approval

        return fail_candidate_approval(
            self._store, uuid=uuid, namespace=namespace, token=token, code=code
        )

    def claim_candidate_ingest(
        self,
        *,
        uuid: str,
        namespace: str | None,
        token: str,
        tier: str,
        started_at: str,
        allowed_from: tuple[str, ...] = ("pending", "failed"),
        keep_episode_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        """Claim a mention-form candidate for ingest, stamping its token, tier and start time."""
        from menhir.infrastructure.candidate_approval_repository import claim_candidate_ingest

        return claim_candidate_ingest(
            self._store,
            uuid=uuid,
            namespace=namespace,
            token=token,
            tier=tier,
            started_at=started_at,
            allowed_from=allowed_from,
            keep_episode_uuid=keep_episode_uuid,
        )

    def set_candidate_episode(
        self, *, uuid: str, namespace: str | None, token: str, episode_uuid: str
    ) -> bool:
        """Store the evidence episode uuid on a claimed candidate ingest."""
        from menhir.infrastructure.candidate_approval_repository import set_candidate_episode

        return set_candidate_episode(
            self._store,
            uuid=uuid,
            namespace=namespace,
            token=token,
            episode_uuid=episode_uuid,
        )

    def bind_candidate_subject(
        self, *, uuid: str, namespace: str | None, token: str, subject_uuid: str
    ) -> dict[str, Any] | None:
        """Bind the resolved subject to a claimed candidate ingest."""
        from menhir.infrastructure.candidate_approval_repository import bind_candidate_subject

        return bind_candidate_subject(
            self._store,
            uuid=uuid,
            namespace=namespace,
            token=token,
            subject_uuid=subject_uuid,
        )

    def begin_candidate_reject(
        self,
        *,
        uuid: str,
        namespace: str | None,
        token: str | None = None,
        stale_after_s: float = 300.0,
    ) -> dict[str, Any] | None:
        """Begin rejecting a structured candidate, returning its approval fields."""
        from menhir.infrastructure.candidate_approval_repository import begin_candidate_reject

        return begin_candidate_reject(
            self._store, uuid=uuid, namespace=namespace, token=token, stale_after_s=stale_after_s
        )

    def abort_candidate_reject(
        self, *, uuid: str, namespace: str | None, code: str, token: str | None = None
    ) -> bool:
        """Abort a begun candidate rejection, marking it failed with ``code``."""
        from menhir.infrastructure.candidate_approval_repository import abort_candidate_reject

        return abort_candidate_reject(
            self._store, uuid=uuid, namespace=namespace, code=code, token=token
        )

    def list_stuck_candidate_approvals(
        self, *, binding_older_than: str, limit: int
    ) -> list[dict[str, Any]]:
        """Structured candidates the scheduler should advance, across namespaces."""
        from menhir.infrastructure.candidate_approval_repository import (
            list_stuck_candidate_approvals,
        )

        return list_stuck_candidate_approvals(
            self._store, binding_older_than=binding_older_than, limit=limit
        )

    def fetch_mention_candidates(
        self, *, episode_uuid: str, namespace: str | None
    ) -> list[dict[str, Any]]:
        """Entities the queue episode or its twin mention, for subject resolution."""
        from menhir.infrastructure.candidate_approval_repository import fetch_mention_candidates

        return fetch_mention_candidates(
            self._store, episode_uuid=episode_uuid, namespace=namespace
        )

    # --- Erased queue nodes and their Graphiti twins (#1158) ------------------------------------

    def erasure_compensation_pending(self, episode_uuid: str) -> bool:
        """True when an erased queue node still links a twin that needs erasing."""
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            erasure_compensation_pending_falkor,
        )

        return erasure_compensation_pending_falkor(self._store, episode_uuid)

    def clear_erasure_compensation(self, episode_uuid: str) -> bool:
        """Clear the pending flag once the twin no longer exists."""
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            clear_erasure_compensation_falkor,
        )

        return clear_erasure_compensation_falkor(self._store, episode_uuid)

    def unlinked_erased_twin_candidates(
        self, *, episode_uuid: str, name: object, since: object, tenant: str
    ) -> list[dict[str, Any]]:
        """Graphiti twins no queue node links, named like *episode_uuid*'s node and created since."""
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            find_unlinked_erased_twin_falkor,
        )

        return find_unlinked_erased_twin_falkor(
            self._store, episode_uuid=episode_uuid, name=name, since=since, tenant=tenant
        )

    def list_unlinked_erased_queue_nodes(self, limit: int) -> list[str]:
        """Erased queue nodes with no twin link that the backstop has not yet examined."""
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            list_unlinked_erased_queue_nodes_falkor,
        )

        return list_unlinked_erased_queue_nodes_falkor(self._store, limit)
