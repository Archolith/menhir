"""Schema bootstrap and structure publication delegates.

Part of Neo4jBackend; composed by menhir.infrastructure.neo4j_backend.
"""

from __future__ import annotations

from typing import Any


class SchemaStructureMixin:
    """Schema bootstrap and structure publication delegates."""

    def phase_one_schema_ready(self, *, require_graphiti: bool = True, schema_only: bool = False) -> bool:
        from menhir.infrastructure.schema import (
            GRAPHITI_OWNED_INDEXES,
            PHASE_ONE_REQUIRED_CONSTRAINTS,
            PHASE_ONE_REQUIRED_INDEXES,
        )

        required = [
            name
            for name in PHASE_ONE_REQUIRED_INDEXES
            if require_graphiti or name not in GRAPHITI_OWNED_INDEXES
        ]
        rows = self._store.execute(
            """
            SHOW INDEXES YIELD name, state
            WHERE name IN $names AND state = 'ONLINE'
            RETURN collect(name) AS names
            """,
            params={"names": required},
        )
        online = {str(name) for name in (rows[0].get("names", []) if rows else [])}
        if not all(name in online for name in required):
            return False

        required_constraints = {
            name: (constraint_type, entity_type, labels, properties)
            for name, constraint_type, entity_type, labels, properties
            in PHASE_ONE_REQUIRED_CONSTRAINTS
        }
        constraint_rows = self._store.execute(
            """
            SHOW CONSTRAINTS
            YIELD name, type, entityType, labelsOrTypes, properties
            WHERE name IN $names
            RETURN name, type, entityType, labelsOrTypes, properties
            """,
            params={"names": list(required_constraints)},
        )
        actual_constraints = {
            str(row.get("name") or ""): (
                str(row.get("type") or ""),
                str(row.get("entityType") or ""),
                tuple(str(value) for value in (row.get("labelsOrTypes") or [])),
                tuple(str(value) for value in (row.get("properties") or [])),
            )
            for row in constraint_rows
        }
        return all(
            actual_constraints.get(name) == expected
            for name, expected in required_constraints.items()
        )

    def scalar_state_schema_ready(self) -> bool:
        from menhir.infrastructure.schema import SCALAR_STATE_REQUIRED_INDEXES

        rows = self._store.execute(
            """
            SHOW INDEXES YIELD name, state
            WHERE name IN $names AND state = 'ONLINE'
            RETURN collect(name) AS names
            """,
            params={"names": list(SCALAR_STATE_REQUIRED_INDEXES)},
        )
        online = {str(name) for name in (rows[0].get("names", []) if rows else [])}
        return all(name in online for name in SCALAR_STATE_REQUIRED_INDEXES)

    def bootstrap_phase_one(self, *, require_graphiti: bool = False, schema_only: bool = False) -> Any:
        from menhir.infrastructure.memory_graph_adapter import PhaseOneSchemaResult
        from menhir.infrastructure.schema import get_phase1_bootstrap_queries

        queries = get_phase1_bootstrap_queries(schema_only=schema_only)
        failures: list[str] = []
        for query in queries:
            try:
                self._store.execute(query)
            except Exception as exc:  # pragma: no cover - external dependency behavior
                failures.append(str(exc))
        return PhaseOneSchemaResult(
            success=len(failures) == 0,
            queries_executed=len(queries),
            failures=failures,
        )

    def retire_obsolete_indexes(self) -> list[str]:
        from menhir.infrastructure.schema import get_retired_index_queries

        failures: list[str] = []
        for query in get_retired_index_queries():
            try:
                self._store.execute(query)
            except Exception as exc:  # pragma: no cover - external dependency behavior
                failures.append(str(exc))
        return failures

    def ensure_vector_indexes(self, *, embedding_dimensions: int | None = None) -> dict[str, str]:
        import logging

        from menhir.infrastructure.vector_indexes import (
            ensure_vector_indexes,
            resolve_vector_dimensions,
        )

        try:
            dimensions = resolve_vector_dimensions(embedding_dimensions, self._store.execute)
        except Exception as exc:  # pragma: no cover - external dependency behavior
            logging.getLogger(__name__).warning("Vector index dimension lookup failed: %s", exc)
            dimensions = None
        return ensure_vector_indexes(self._store.execute, dimensions)

    def write_project_structure(
        self,
        scan: Any,
        session_id: str,
        user_id: str,
        *,
        host: str | None = None,
        observation_at: int | None = None,
        attribution: object | None = None,
    ) -> dict[str, int]:
        from menhir.infrastructure.project_identity_binding import (
            binding_host,
            resolve_nested_repos,
            root_key_for,
        )
        from menhir.infrastructure.structure_publication import SaveStep, plan_folder_saves, save_steps
        from menhir.infrastructure.structure_queries import StructureGraphWriter
        from menhir.infrastructure.structure_write_fence import (
            WRITE_AUTH_SYSTEM,
            IdentityClaim,
            StaleStructureScan,
            WriteAttribution,
            admit_structure_writer,
            lock_structure_project,
            release_structure_writer,
            renew_structure_writer,
        )

        if not getattr(scan, "project_id", None):
            raise ValueError(
                f"Refusing to write structure for {getattr(scan, 'name', '<unknown>')!r} with no "
                "structure_project_id. Callers must settle identity first "
                "(services.project_identity_service.settle_project_identity). An id-less node is "
                "invisible to the composite uniqueness constraint, so it erodes the invariant "
                "without failing."
            )
        claim = IdentityClaim(
            project_id=str(scan.project_id),
            root_key=root_key_for(str(getattr(scan, "root_path", "") or "")),
            generation=int(getattr(scan, "identity_generation", 0) or 0),
            host=host or binding_host(),
        )
        generation = getattr(scan, "scan_generation", None)
        if generation is None:
            raise StaleStructureScan(
                "Structure scan has no graph-issued generation. Begin a fresh scan before "
                "traversal; a captured payload cannot be authorized at write time."
            )
        if attribution is None:
            attribution = WriteAttribution(by=user_id, source=session_id, auth=WRITE_AUTH_SYSTEM)
        label = str(getattr(scan, "name", "") or "")
        handle = admit_structure_writer(self._store, label=label, claim=claim)
        try:
            nested_repos = list(getattr(scan, "nested_repos", []) or [])
            nested_targets = resolve_nested_repos(
                self._store,
                str(getattr(scan, "root_path", "") or ""),
                [
                    str(nested.rel_path)
                    for nested in nested_repos
                    if getattr(nested, "rel_path", None)
                ],
                host=claim.host,
            )
            # The publish writes their project rows, so it locks every name it refers to.
            referred_names = [
                ref.target_project for ref in (getattr(scan, "cross_project_refs", []) or [])
            ] + [nested.name for nested in nested_repos] + [
                target.child_name
                for target in nested_targets.values()
                if target.child_name
            ] + [f"{label}/{rel_path}" for rel_path in nested_targets]

            def _publish(step: SaveStep | None) -> dict[str, int]:
                def _work(tx: Any) -> dict[str, int]:
                    lock_structure_project(
                        tx, claim, scan_generation=int(generation),
                        structure_name=str(getattr(scan, "name", "") or ""),
                        referred_names=referred_names,
                        observation_at=observation_at,
                        attribution=attribution,
                        record=step is None or step.final,
                    )
                    writer = StructureGraphWriter(tx)
                    if step is None:
                        if nested_repos:
                            return writer.write_project(
                                scan, session_id, user_id, nested_targets=nested_targets
                            )
                        return writer.write_project(scan, session_id, user_id)
                    return step.apply(writer)

                return self._store.execute_write(_work)

            def _renew() -> None:
                nonlocal handle
                handle = renew_structure_writer(self._store, handle, label=label, claim=claim)

            steps = plan_folder_saves(
                StructureGraphWriter(self._store), scan, session_id, user_id, nested_targets
            )
            return save_steps(steps, _publish, _renew)
        finally:
            release_structure_writer(self._store, handle)

    def write_document(
        self,
        file_path: str,
        content: str,
        *,
        project: str,
        structure_path: str,
        project_id: str,
        identity_generation: int,
        identity_root: str,
        session_id: str,
        user_id: str,
        document_type: str = "generic",
    ) -> None:
        from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
        from menhir.infrastructure.structure_queries import StructureGraphWriter
        from menhir.infrastructure.structure_write_fence import (
            IdentityClaim,
            admit_structure_writer,
            lock_structure_project,
            release_structure_writer,
        )

        if not project_id:
            raise ValueError(
                f"Refusing to write document structure for {project!r} with no "
                "structure_project_id. Callers must settle identity first."
            )
        if not identity_root:
            raise ValueError(
                f"Refusing to write document structure for {project!r} with no identity root."
            )
        if identity_generation is None:
            raise ValueError(
                f"Refusing to write document structure for {project!r} with no identity "
                "generation."
            )
        claim = IdentityClaim(
            project_id=str(project_id),
            root_key=root_key_for(str(identity_root)),
            generation=int(identity_generation),
            host=binding_host(),
        )
        handle = admit_structure_writer(self._store, label=project, claim=claim)
        try:
            def _publish_document(tx: Any) -> None:
                # Documents check only another bound owner of the name; no rename check.
                lock_structure_project(
                    tx, claim, structure_name=project, rename_check=False
                )
                StructureGraphWriter(tx).write_document(
                    file_path, content, project=project, structure_path=structure_path,
                    structure_project_id=str(project_id), session_id=session_id,
                    user_id=user_id, document_type=document_type,
                )

            self._store.execute_write(_publish_document)
        finally:
            release_structure_writer(self._store, handle)

    def refresh_indexed_binding(
        self,
        project_name: str,
        fingerprint: str,
        commit: str,
        repository: str,
        dirty: bool,
        *,
        claim: Any,
        scan_generation: int,
        observation_at: int | None = None,
        attribution: object | None = None,
    ) -> bool:
        from menhir.infrastructure.structure_queries import StructureGraphWriter
        from menhir.infrastructure.structure_write_fence import (
            admit_structure_writer,
            lock_structure_project,
            release_structure_writer,
        )

        handle = admit_structure_writer(self._store, label=project_name, claim=claim)
        try:
            def _refresh(tx: Any) -> bool:
                lock_structure_project(
                    tx, claim, scan_generation=scan_generation, structure_name=project_name,
                    observation_at=observation_at, attribution=attribution,
                )
                return StructureGraphWriter(tx).refresh_indexed_binding(
                    project_name, fingerprint, commit, repository, dirty,
                    project_id=claim.project_id,
                )

            return self._store.execute_write(_refresh)
        finally:
            release_structure_writer(self._store, handle)

    def stale_anchored_memories(
        self,
        *,
        project: str | None = None,
        limit: int = 200,
        namespace: str | None = None,
        memory_uuids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.tool_event_repository import ToolEventRepository

        return ToolEventRepository(self._store)._stale_anchored_memories_impl(
            project=project,
            limit=limit,
            namespace=namespace,
            memory_uuids=memory_uuids,
        )

    def get_session_episode_neighbors(
        self,
        session_id: str,
        anchor_uuid: str,
        *,
        window: int = 2,
        namespace: str | None = None,
        sources: Any = None,
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._get_session_episode_neighbors_neo4j(
            session_id,
            anchor_uuid,
            window=window,
            namespace=namespace,
            sources=sources,
        )
