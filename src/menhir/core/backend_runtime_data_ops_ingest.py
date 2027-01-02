"""Document ingest and project scan/write.

Part of RuntimeProviderDataOpsMixin; composed by menhir.core.backend_runtime_data_ops.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any
from menhir.config import MemorySettings
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.infrastructure.project_scanner_symbols import clean_function_folders
from menhir.infrastructure.scan_memory import memory_of
from menhir.infrastructure.text_io import read_text_utf8
from menhir.services.project_ingest import build_project_narrative, narrative_marker
from .request_context import get_request_tier
from .backend_shared import _push_background_error

if TYPE_CHECKING:
    from menhir.infrastructure.project_scanner import ProjectScanResult
    from menhir.infrastructure.structure_write_fence import IdentityClaim, WriteAttribution


#: Strong references to detached ingest writes (the event loop holds tasks weakly).
_INGEST_WRITE_TASKS: set[asyncio.Task[None]] = set()


def _retain_task(task: asyncio.Task[None]) -> None:
    _INGEST_WRITE_TASKS.add(task)
    task.add_done_callback(_INGEST_WRITE_TASKS.discard)


def _local_write_attribution(user_id: str, session_id: str) -> WriteAttribution:
    """Who asked for this local write and how far that id can be trusted (request-scoped)."""
    from menhir.core.request_context import request_write_auth
    from menhir.infrastructure.structure_write_fence import WriteAttribution as _Attribution

    return _Attribution(by=user_id, source=session_id, auth=request_write_auth())


def _marked_narrative(scan: ProjectScanResult, namespace: str | None) -> str:
    """Build the scan's narrative and record on the scan which one it is."""
    narrative = build_project_narrative(scan)
    scan.narrative_marker = narrative_marker(narrative, namespace)
    return narrative


class IngestScanMixin:
    """Document ingest and project scan/write."""

    def _refuse_remote_project(self, project_name: str) -> str:
        from menhir.services.remote_projects import refuse_if_remote

        if project_name:
            refuse_if_remote(self.built.graph_adapter, project_name)
        return project_name

    async def _refuse_structure_rename(self, project_name: str, claim: IdentityClaim) -> None:
        """Refuse before the scan when this identity is already indexed under another name.

        The fingerprint lookup is keyed by (name, id), so a rename would scan in full and only
        fail in the detached write. The gate in `_do_write` stays as the race backstop.
        """
        from menhir.infrastructure.structure_write_fence import (
            StructureNameConflict, _name_conflict_message,
        )

        existing_names = await self._off_loop(
            self.built.graph_adapter.get_structure_existing_names,
            project_name, claim.project_id,
        )
        if existing_names:
            raise StructureNameConflict(
                _name_conflict_message(project_name, claim.project_id, list(existing_names))
            )

    async def ingest_document(
        self,
        path: str,
        *,
        project: str | None,
        session_id: str,
        user_id: str,
        document_type: str = "generic",
        identity_action: str | None = None,
        adopt_project_id: str | None = None,
    ) -> dict[str, Any]:
        import asyncio
        from pathlib import Path

        from menhir.core.ingest_guard import ensure_ingest_path_allowed
        from menhir.domain.project_identity import OPERATOR_TIER, ProjectIdentityRefused
        from menhir.services.project_identity_service import settle_project_identity

        target_name = project or Path(path).parent.name or Path(path).stem
        self._refuse_remote_project(target_name)

        # SEC-02: confine non-operator callers to the allowed ingest roots before reading.
        tier = get_request_tier()
        # Path.resolve/exists/is_file hit the filesystem; keep them off the event loop.
        def _resolve_ingest_path() -> tuple[Path, bool, str, str]:
            resolved = ensure_ingest_path_allowed(path, tier=tier)
            not_regular = resolved.exists() and not resolved.is_file()
            return resolved, not_regular, str(resolved.resolve()), str(resolved.parent.resolve())

        p, not_regular, structure_path, parent_root = await asyncio.to_thread(_resolve_ingest_path)
        # A FIFO or device file would block or never end the read below. A missing path keeps
        # its ordinary not-found error from the read.
        if not_regular:
            from menhir.core.ingest_guard import IngestPathNotAllowedError

            raise IngestPathNotAllowedError(f"ingest path {p} is not a regular file")
        structure_project = project or p.parent.name or p.stem
        recorded_root_path = await self._off_loop(
            self.built.graph_adapter.get_project_root_path, structure_project
        )
        identity_root = recorded_root_path or parent_root

        if identity_action and tier != OPERATOR_TIER:
            raise ProjectIdentityRefused(
                f"identity_action={identity_action!r} transfers a project identity and requires "
                f"{OPERATOR_TIER} tier; this request is {tier!r}. Document ingest does not "
                "require it."
            )

        # A document is a structural writer just as a project scan is. Settle before reading the
        # content or constructing narrative eligibility, so a decision response cannot drift into
        # either the structural graph or the semantic queue through a later branch.
        claim, resolution = await asyncio.to_thread(
            settle_project_identity,
            self.built.graph_adapter,
            root_path=identity_root,
            display_name=structure_project,
            identity_action=identity_action,
            adopt_project_id=adopt_project_id,
        )
        if claim is None:
            return resolution.as_dict()

        content_raw = await asyncio.to_thread(read_text_utf8, p)
        # Scrub before slicing so a credential cut by the 2000-char boundary is still recognised.
        content_excerpt = str(ensure_scrubbed(content_raw))[:2000]
        narrative = content_raw[:4000]

        await asyncio.to_thread(
            self.built.graph_adapter.write_document,
            str(p),
            content_excerpt,
            project=structure_project,
            structure_path=structure_path,
            project_id=claim.project_id,
            identity_generation=claim.generation,
            identity_root=identity_root,
            session_id=session_id,
            user_id=user_id,
            document_type=document_type,
        )
        return {
            "entity_written": True,
            "structure_project": structure_project,
            "structure_path": structure_path,
            "content_length": len(content_raw),
            "document_type": document_type,
            "narrative": f'Document "{p.name}" ({structure_project}):\n\n{narrative}',
        }

    async def _scan_folders(self, path: str, chosen: list[str] | None, project_id: str) -> dict[str, list[str]]:
        """The folders that keep all functions: the *chosen* ones, or those stored when this call does not say.

        A new choice keeps what the background fill added. With the fill switched off nothing would bring
        the other folders back, so there it leaves exactly the folders that were chosen.
        """
        stored = await self._off_loop(self.built.graph_adapter.get_scan_folders, project_id)
        if chosen is None:
            return stored
        folders = clean_function_folders(chosen)
        missing = await asyncio.to_thread(lambda: [f for f in folders if not Path(path, f).is_dir()])
        if missing:
            raise ValueError(f"Project scan refused: no such folder in the project: {', '.join(missing)}")
        fills = MemorySettings.from_env().structure_fill_enabled
        return {"function_folders": folders, "filled_folders": stored["filled_folders"] if fills else []}

    async def _nested_links_wrong(self, project_name: str, scan: ProjectScanResult, host: str) -> bool:
        nested = [str(n.rel_path) for n in (getattr(scan, "nested_repos", None) or [])]
        if not nested:
            return False
        return await self._off_loop(
            self.built.graph_adapter.nested_links_wrong, project_name, scan.root_path, nested, host
        )

    async def _narrative_still_owed(self, scan: ProjectScanResult, narrative: str) -> str:
        """*narrative* if the scan that wrote this structure was to save it, else nothing (#1810).

        Changed wording or another namespace has no retry key yet, so it would bring back erased text.
        """
        expected = await self._off_loop(
            self.built.graph_adapter.get_scan_narrative_marker, scan.name, project_id=scan.project_id
        )
        return narrative if expected == scan.narrative_marker else ""

    async def scan_and_write_project(
        self,
        path: str,
        *,
        name: str | None,
        force: bool,
        session_id: str,
        user_id: str,
        force_identity: bool = False,
        identity_action: str | None = None,
        adopt_project_id: str | None = None,
        function_folders: list[str] | None = None,
        narrative_namespace: str | None = None,
    ) -> dict[str, Any]:
        import asyncio
        import logging as _logging
        from menhir.core.ingest_guard import ensure_ingest_path_allowed
        from menhir.infrastructure.project_scanner import ProjectScanner, ScanSelectionRefused, identity_counts
        _log = _logging.getLogger(__name__)
        from menhir.domain.project_identity import ensure_scan_root_owns_identity
        from menhir.infrastructure.repo_topology import classify_root
        # SEC-02: confine non-operator callers to the allowed ingest roots before scanning.
        tier = get_request_tier()
        project_name = self._refuse_remote_project(name or path.rstrip("/\\").split("/")[-1].split("\\")[-1])
        path = str(await asyncio.to_thread(ensure_ingest_path_allowed, path, tier=tier))

        # CF-257 phase 0. Project identity is a directory basename, so a worktree, a submodule or
        # a fork sharing that basename writes into the canonical project's silo -- and because the
        # fingerprint is looked up by the same name it mismatches, so the scan runs in full and
        # the per-project stale prune deletes the rows that copy does not have.
        #
        # Ordered BEFORE the scan, not before the write: scanning a large tree we are going to
        # refuse costs minutes for nothing, and the refusal does not depend on anything the scan
        # produces.
        topology = await asyncio.to_thread(classify_root, path)
        recorded_root_path = await self._off_loop(
            self.built.graph_adapter.get_project_root_path, project_name
        )
        ensure_scan_root_owns_identity(
            topology=topology,
            project_name=project_name,
            recorded_root_path=recorded_root_path,
            tier=tier,
            force=force_identity,
        )

        # CF-257 phase 1. Settle WHICH identity this scan writes under, before scanning: an
        # undecidable identity is not worth a multi-minute walk, and the decision cannot depend on
        # anything the scan produces. `project_id` is stamped alongside the name -- the MERGE key
        # is still the name until phase 3, so this records the identity without yet relying on it.
        from menhir.domain.project_identity import OPERATOR_TIER, ProjectIdentityRefused
        from menhir.services.project_identity_service import settle_project_identity

        # `scan_and_write_project` is agent tier by design -- scanning is ordinary work. But
        # `adopt` and `new` TRANSFER an identity: adopt re-points an existing project's id at a
        # different directory, and new abandons the id a checkout currently holds. Left at agent
        # tier, any caller could submit an arbitrary adopt_project_id and rebind a project it has
        # no relationship to. Scanning stays agent; changing which project a directory IS does not.
        #
        # FAIL CLOSED. `tier and tier != OPERATOR_TIER` let an UNBOUND tier through, and
        # `get_request_tier()` returns "" whenever no auth is configured or the ContextVar was
        # never set for this call -- so the gate was open on exactly the deployments least able
        # to notice. Identity transfer and `force_identity` both cross an identity boundary, so
        # both require the tier to be present AND to be operator. Ordinary scans remain available
        # without either override.
        if identity_action and tier != OPERATOR_TIER:
            raise ProjectIdentityRefused(
                f"identity_action={identity_action!r} transfers a project identity and requires "
                f"{OPERATOR_TIER} tier; this request is {tier!r}. Scanning does not require it."
            )

        claim, resolution = await asyncio.to_thread(
            settle_project_identity,
            self.built.graph_adapter,
            root_path=path,
            display_name=project_name,
            identity_action=identity_action,
            adopt_project_id=adopt_project_id,
        )
        if claim is None:
            # A typed result, not an exception: the callers are one-shot MCP and HTTP requests
            # with no interactive channel, and the watcher is unattended. Returning the payload
            # lets each decide -- retry with an action, or skip and report.
            return resolution.as_dict()

        await self._refuse_structure_rename(project_name, claim)

        scan_generation = await self._off_loop(
            self.built.graph_adapter.begin_structure_scan, claim
        )
        try:
            # `force` also reads every file again, for when what is remembered of them is in doubt.
            scan = await asyncio.to_thread(
                ProjectScanner().scan, path, project_name, memory=memory_of(path, fresh=force),
                **await self._scan_folders(path, function_folders, claim.project_id),
            )
        except (OSError, ScanSelectionRefused) as exc:
            # A failed walk leaves the existing index untouched. Give stdio callers
            # the reason through the backend refusal path instead of an opaque 500.
            raise ValueError(f"Project scan refused: {exc}") from exc
        # Carried on the scan so every writer under `write_project` stamps it without a second
        # parameter threaded through four batch helpers.
        scan.project_id = claim.project_id
        scan.identity_generation = claim.generation
        scan.scan_generation = scan_generation
        narrative = _marked_narrative(scan, narrative_namespace)

        if not force:
            stored_fp = await self._off_loop(
                self.built.graph_adapter.get_scan_fingerprint, project_name,
                project_id=claim.project_id,
            )
            # An unchanged scan still rewrites when the umbrella's nested-repo links are wrong.
            if (
                stored_fp
                and stored_fp == scan.scan_fingerprint
                and not await self._nested_links_wrong(project_name, scan, claim.host)
            ):
                # Same files, possibly a new commit: keep the evidence binding current.
                await self._off_loop(
                    self.built.graph_adapter.refresh_indexed_binding,
                    project_name,
                    scan.scan_fingerprint,
                    scan.indexed_commit,
                    scan.indexed_repository,
                    scan.indexed_dirty,
                    claim=claim,
                    scan_generation=scan_generation,
                    attribution=_local_write_attribution(user_id, session_id),
                )
                return {
                    "counts": {},
                    "narrative": await self._narrative_still_owed(scan, narrative),
                    "skipped": True,
                    "project_id": claim.project_id,
                }
            _log.debug(
                "Fingerprint mismatch: project=%s stored=%s computed=%s",
                project_name,
                stored_fp,
                scan.scan_fingerprint,
            )

        meta = {
            "dirs": len(scan.directories),
            "files": len(scan.files),
            "deps": len(scan.dependencies),
            "endpoints": len(scan.endpoints),
            "imports": len(scan.imports),
            "test_edges": len(scan.test_edges),
            "cross_refs": len(scan.cross_project_refs),
            "symbols": len(scan.symbols),
            **identity_counts(scan),
            "call_edges": len(scan.call_edges),
        }

        # Write in background — Neo4j MERGE for thousands of symbols/edges can exceed
        # the HTTP client timeout.  Scan meta is available immediately; write completes
        # asynchronously and is logged on completion.
        # The default argument is evaluated here, on the request, so the detached task keeps the
        # request's attribution rather than relying on contextvars reaching the worker thread.
        async def _do_write(
            attribution: object = _local_write_attribution(user_id, session_id),
        ) -> None:
            try:
                # CF-257 phase 0. The ownership decision above was made BEFORE the scan, and
                # scanning a large tree takes minutes; this task then runs later still. In that
                # window another root can claim the name, or this directory can become a
                # worktree -- after which the write below would land under an identity that is no
                # longer this root's, and the per-project stale prune would delete the other
                # copy's files. Re-checked here for the same reason `_background_symbol_rescan`
                # re-checks: a detached task cannot inherit a decision's freshness, only its
                # value. The root was scannable moments ago, so shape is observable and the full
                # refusal applies.
                from menhir.domain.project_identity import (
                    ProjectIdentityRefused, ensure_scan_root_owns_identity,
                )
                from menhir.infrastructure.repo_topology import classify_root
                try:
                    ensure_scan_root_owns_identity(
                        topology=await asyncio.to_thread(classify_root, path),
                        project_name=project_name,
                        recorded_root_path=await self._off_loop(
                            self.built.graph_adapter.get_project_root_path, project_name
                        ),
                        tier=tier,
                        force=force_identity,
                        # Kind captured at scan start: a root that changed shape since (clone ->
                        # worktree, worktree -> submodule) stops, not only a non-scannable one.
                        expected_kind=topology.kind,
                    )
                except ProjectIdentityRefused as exc:
                    _log.warning(
                        "scan_and_write_project write refused: project=%s error=%s",
                        project_name, exc,
                    )
                    _push_background_error(
                        session_id, f"ingest {project_name} refused: {exc}"
                    )
                    return
                counts = await asyncio.to_thread(
                    self.built.graph_adapter.write_project_structure,
                    scan,
                    session_id,
                    user_id,
                    attribution=attribution,
                )
                _log.info(
                    "scan_and_write_project complete: project=%s entities=%s edges=%s symbols=%d call_edges=%d",
                    project_name,
                    counts.get("entities"),
                    counts.get("edges"),
                    len(scan.symbols),
                    len(scan.call_edges),
                )
            except Exception as exc:
                _log.warning(
                    "scan_and_write_project write failed: project=%s error=%s",
                    project_name,
                    exc,
                )
                _push_background_error(
                    session_id, f"ingest {project_name} failed: {exc}"
                )

        # Hold a strong reference: the loop keeps only weak refs to tasks, so an unreferenced
        # detached write can be garbage-collected mid-flight.
        _retain_task(asyncio.create_task(_do_write(), name=f"menhir-ingest-{project_name}"))
        return {
            "counts": {},
            "narrative": narrative,
            "skipped": False,
            "meta": meta,
            "background": True,
            "project_id": claim.project_id,
        }
