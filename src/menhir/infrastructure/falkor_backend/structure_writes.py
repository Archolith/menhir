"""Project structure and document writes under the structure fence.

Part of FalkorBackend; composed by menhir.infrastructure.falkor_backend.
"""

from __future__ import annotations

from typing import Any

class StructureWritesMixin:
    """Project structure and document writes under the structure fence."""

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

            def _publish(step: SaveStep | None) -> dict[str, int]:
                return self._store.publish_project(
                    claim, scan, session_id, user_id, observation_at=observation_at,
                    attribution=attribution, step=step, nested_targets=nested_targets,
                )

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
            StructureGraphWriter(self._store).write_document(
                file_path, content, project=project, structure_path=structure_path,
                structure_project_id=str(project_id), session_id=session_id,
                user_id=user_id, document_type=document_type, claim=claim,
            )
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
            release_structure_writer,
        )

        handle = admit_structure_writer(self._store, label=project_name, claim=claim)
        try:
            return StructureGraphWriter(self._store).refresh_indexed_binding(
                project_name, fingerprint, commit, repository, dirty,
                project_id=claim.project_id, claim=claim, scan_generation=scan_generation,
                observation_at=observation_at, attribution=attribution,
            )
        finally:
            release_structure_writer(self._store, handle)
