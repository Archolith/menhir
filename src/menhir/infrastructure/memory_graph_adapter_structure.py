"""Structure graph delegates: scans, documents, beacon evidence, and structure queries.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from typing import Any


class StructureMixin:
    """Structure graph delegates: scans, documents, beacon evidence, and structure queries."""

    # -------------------------------------------------------------------------
    # Structure graph delegates → StructureGraphWriter
    # -------------------------------------------------------------------------

    def begin_structure_scan(self, claim: Any) -> int:
        """Issue an ordering token before reading a project's filesystem."""
        return self._backend.begin_structure_scan(claim)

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
        """Write a project's structure graph, subject to the migration fence."""
        kwargs: dict[str, Any] = {}
        if attribution is not None:
            kwargs["attribution"] = attribution
        if host is not None:
            kwargs["host"] = host
        if observation_at is not None:
            kwargs["observation_at"] = observation_at
        return self._backend.write_project_structure(scan, session_id, user_id, **kwargs)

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
        """Write one document under the same durable identity fence as a project scan."""
        self._backend.write_document(
            file_path,
            content,
            project=project,
            structure_path=structure_path,
            project_id=project_id,
            identity_generation=identity_generation,
            identity_root=identity_root,
            session_id=session_id,
            user_id=user_id,
            document_type=document_type,
        )

    def get_scan_fingerprint(
        self, project_name: str, *, project_id: str | None = None
    ) -> str | None:
        return self._structure.get_scan_fingerprint(project_name, project_id=project_id)

    def get_scan_narrative_marker(self, project_name: str, *, project_id: str) -> str | None:
        return self._structure.get_scan_narrative_marker(project_name, project_id=project_id)

    def nested_links_wrong(
        self, project_name: str, root_path: str, rel_paths: list[str], host: str
    ) -> bool:
        """True when the umbrella's stored CONTAINS_REPO links disagree with its bindings."""
        return self._structure.nested_links_wrong(project_name, root_path, rel_paths, host)

    def get_scan_folders(self, project_id: str) -> dict[str, list[str]]:
        return self._structure.get_scan_folders(project_id)

    def list_projects_to_fill(self) -> list[dict[str, Any]]:
        return self._structure.list_projects_to_fill()

    def get_fill_state(self, project: str) -> dict[str, Any]:
        return self._structure.get_fill_state(project)

    def files_with_functions_left_out(self, project: str, paths: list[str]) -> list[str]:
        return self._structure.files_with_functions_left_out(project, paths)

    def get_scan_generation(self, project_id: str) -> int:
        return self._structure.get_scan_generation(project_id)

    def note_fill(self, project_id: str, values: dict[str, Any]) -> None:
        self._structure.note_fill(project_id, values)

    def get_beacon_evidence_guard_by_id(self, project_id: str) -> dict[str, Any]:
        return self._structure.get_beacon_evidence_guard_by_id(project_id)

    def list_indexed_repositories(self) -> list[dict[str, str]]:
        return self._structure.list_indexed_repositories()

    def describe_active_writers(self, project_id: str) -> list[dict[str, Any]]:
        return self._structure.describe_active_writers(project_id)

    def query_evidence_overview(self, project_id: str) -> dict[str, Any]:
        return self._structure.query_evidence_overview(project_id)

    def query_evidence_files(self, project_id: str) -> list[dict[str, str]]:
        return self._structure.query_evidence_files(project_id)

    def query_evidence_documents(self, project_id: str) -> list[dict[str, str]]:
        return self._structure.query_evidence_documents(project_id)

    def get_beacon_evidence_guard(
        self, project_name: str, root_path: str | None = None
    ) -> dict[str, Any]:
        return self._structure.get_beacon_evidence_guard(project_name, root_path)

    def refresh_indexed_binding(
        self, project_name: str, fingerprint: str, commit: str, repository: str, dirty: bool,
        *, claim: Any, scan_generation: int, observation_at: int | None = None,
        attribution: object | None = None,
    ) -> bool:
        kwargs: dict[str, Any] = {}
        if attribution is not None:
            kwargs["attribution"] = attribution
        if observation_at is not None:
            kwargs["observation_at"] = observation_at
        return self._backend.refresh_indexed_binding(
            project_name,
            fingerprint,
            commit,
            repository,
            dirty,
            claim=claim,
            scan_generation=scan_generation,
            **kwargs,
        )

    def remote_structure_project_names(self) -> set[str]:
        return self._backend.remote_structure_project_names()

    def get_project_root_path(self, project_name: str) -> str | None:
        return self._backend.get_project_root_path(project_name)

    def get_structure_existing_names(self, project_name: str, project_id: str) -> list[str]:
        """Other names *project_id* is already indexed under; non-empty means a rename."""
        return self._backend.get_structure_existing_names(project_name, project_id)

    def query_structure(self, project: str, query_type: str, **kwargs: Any) -> Any:
        if query_type not in self.STRUCTURE_QUERY_TYPES:
            # Same message and type as before: an unknown type was already a ValueError, and a
            # now-refused-but-existing method must be indistinguishable from a typo, or the error
            # itself enumerates the private surface.
            raise ValueError(f"Unknown structure query type: {query_type}")
        method = getattr(self._structure, f"query_{query_type}", None)
        if method is None:
            raise ValueError(f"Unknown structure query type: {query_type}")
        return method(project, **kwargs)

    def query_documents(
        self, project: str, path_filter: str = "", document_type: str | None = None
    ) -> list[dict[str, str]]:
        """List document entities for a project."""
        return self._structure.query_documents(project, path_filter, document_type)

    def list_structure_projects(self) -> list[dict[str, str]]:
        return self._backend.list_structure_projects()

    def list_orphan_structure_projects(self) -> list[dict[str, Any]]:
        return self._backend.list_orphan_structure_projects()
