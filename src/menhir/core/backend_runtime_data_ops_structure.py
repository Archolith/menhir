"""Project-structure writes, symbol rescan, and structure queries.

Part of RuntimeProviderDataOpsMixin; composed by menhir.core.backend_runtime_data_ops.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from menhir.services.structure_fill import say_what_is_not_filled

if TYPE_CHECKING:
    from menhir.infrastructure.repo_topology import RootKind
from .request_context import get_request_tier
from .backend_shared import _project_scan_from_dict, _push_background_error, _to_jsonable


class StructureOpsMixin:
    """Project-structure writes, symbol rescan, and structure queries."""

    async def write_project_structure(
        self, scan: dict[str, Any], *, session_id: str, user_id: str
    ) -> dict[str, int]:
        """DEPRECATED (CF-257) -- removed after phase 3. Use `scan_and_write_project`.

        This writes a structure payload the CALLER produced and judges it with a `root_path` the
        same caller supplied, so the server classifies a path string rather than the directory
        that produced the payload. A stale or secondary checkout reporting the canonical path is
        accepted, and the write carries the per-project stale prune -- so it deletes rows. No
        metadata check closes that, because every input to the check is caller-controlled.

        Operator tier is a MIGRATION BRIDGE, not the design: it makes the failure loud for
        agent-tier callers while legitimate use is measured. Removal is gated on an observation
        window through phase 3 showing no admitted calls, plus a release note.
        """
        import asyncio as _asyncio

        from menhir.core.ingest_guard import ensure_ingest_path_allowed
        from menhir.domain.project_identity import (
            ProjectIdentityRefused,
            ensure_scan_root_owns_identity,
        )
        from menhir.infrastructure.repo_topology import classify_root
        from menhir.services.remote_projects import refuse_if_remote

        remote_name = (
            scan.get("name", "") if isinstance(scan, dict) else getattr(scan, "name", "")
        )
        if remote_name:
            refuse_if_remote(self.built.graph_adapter, str(remote_name))

        scan_obj = _project_scan_from_dict(scan)

        # CF-257 phase 0, second entry point. `scan_and_write_project` scans and writes; THIS
        # writes a scan the caller already produced, at agent tier, so guarding only the former
        # left the refusals bypassable by choosing this endpoint instead -- an older or
        # client-side scanner can submit a worktree's or a fork's structure under a canonical
        # project's name and it lands unchallenged.
        #
        # This is the same miss SEC-02 records in the block below ("The guard was applied to that
        # sibling and skipped here"), in the same function, one guard later. A new refusal has to
        # be applied to every writer, not to the path where the refusal was conceived.
        #
        # `allow_unobservable_root`: the payload's root_path may legitimately name a directory
        # that exists only on the sender's machine, so shape cannot be observed here. That makes
        # the submodule refusal unavailable BY CONSTRUCTION on this path -- stated
        # rather than silently true -- while the recorded-root refusal, which is what catches a
        # fork, still applies with full force.
        identity_tier = get_request_tier()
        # CF-257. Identity here is VALIDATED against the graph, never SETTLED from the payload.
        #
        # Settling was the bypass. `settle_project_identity` mints and binds, so calling it with a
        # caller-supplied `root_path` let this endpoint CREATE an identity for any path string --
        # or, worse, resolve to an existing project's id and write a caller-authored payload into
        # its silo, complete with the per-project stale prune. A non-null `project_id` proved only
        # that the field was populated, which is not a fact about the sender.
        #
        # What can be established here is narrow but real: whether THIS host has an active binding
        # for the claimed directory. That is server-side state keyed on (host, normalized root),
        # not anything the caller sends. It holds only when the sender is on the same machine as
        # the server -- which is the in-process MCP case, the one legitimate remaining use -- and
        # refuses everything else, as the review requires. Refusals are still recorded, so the
        # observation window continues to measure the endpoint while it is closed to misuse.
        backend = self.built.graph_adapter.backend
        supplied_id = getattr(scan_obj, "project_id", None)
        bound_id = None
        if scan_obj.root_path:
            bound_id = await _asyncio.to_thread(
                backend.active_project_id_for_root, scan_obj.root_path
            )
        if not bound_id:
            raise ProjectIdentityRefused(
                f"write_project_structure cannot establish an identity for "
                f"{scan_obj.root_path!r}: no active project binding exists for that directory on "
                f"this host. This endpoint judges a payload by a path the caller supplied, so an "
                f"identity it cannot verify server-side is refused rather than invented. Use "
                f"scan_and_write_project, which scans the directory it writes."
            )
        if supplied_id and supplied_id != bound_id:
            raise ProjectIdentityRefused(
                f"write_project_structure was given project_id={supplied_id!r} for "
                f"{scan_obj.root_path!r}, which is bound to {bound_id!r} on this host. A supplied "
                f"identity must match the authoritative binding for the directory it claims."
            )
        # Re-bind the id we just read. Idempotent for an already-correct binding (the MERGE sets
        # `claim_generation` only ON CREATE), and it stamps `root_key` on a binding written before
        # that property existed, which is what lets the write boundary match on it at all.
        #
        # #98. It must NOT supply the claim generation. This used to overwrite
        # `scan_obj.identity_generation` with the value read back here, microseconds before the
        # fence compared that field against the same row -- so the compare-and-set compared a
        # number with itself and could never fail. The race the generation exists to catch (the
        # caller settles, time passes, the identity transfers to another checkout, the caller
        # writes anyway) was wide open on this path, which is the one path where the caller is
        # furthest away in time from its own scan.
        #
        # The generation therefore comes from the CALLER and is passed through untouched. This
        # call may reject; it may not supply.
        if scan_obj.identity_generation is None:
            raise ProjectIdentityRefused(
                "write_project_structure requires the identity_generation the caller settled its "
                "scan under. Without it there is nothing to compare the current binding against, "
                "and a write admitted on a generation the server filled in for itself is not "
                "checked at all. Re-scan and resubmit, or use scan_and_write_project."
            )

        await _asyncio.to_thread(
            backend.project_identity_bindings().bind_project_identity,
            project_id=bound_id,
            root_path=scan_obj.root_path,
        )
        scan_obj.project_id = bound_id
        write_topology = await _asyncio.to_thread(classify_root, scan_obj.root_path)
        ensure_scan_root_owns_identity(
            topology=write_topology,
            project_name=scan_obj.name,
            recorded_root_path=await self._off_loop(
                self.built.graph_adapter.get_project_root_path, scan_obj.name
            ),
            tier=identity_tier,
            force=False,
            allow_unobservable_root=True,
        )

        # If 'symbols' key is absent, the sender is an older MCP process that
        # predates symbol extraction.  Write the structural data now (fast), then
        # fire off a background task to rescan and fill in symbol nodes.
        if "symbols" not in scan:
            # SEC-02: the rescan reads the caller-supplied root off disk, so it is subject to the
            # same containment policy as ingest_document. The guard was applied to that sibling
            # and skipped here, which let an agent-tier caller have ProjectScanner walk any
            # directory on the host and persist its structure (signatures include default
            # argument values). The tier is captured HERE, on the request, because it lives in a
            # ContextVar that a detached task is not guaranteed to inherit.
            tier = get_request_tier()
            root = str(ensure_ingest_path_allowed(scan_obj.root_path, tier=tier))
            name = scan_obj.name
            _asyncio.create_task(
                self._background_symbol_rescan(
                    root, name, session_id, user_id, tier=tier,
                    expected_kind=write_topology.kind,
                ),
                name=f"menhir-symbol-rescan-{name}",
            )
        from menhir.core.request_context import request_write_auth
        from menhir.infrastructure.structure_write_fence import WriteAttribution

        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.write_project_structure,
                scan_obj,
                session_id,
                user_id,
                attribution=WriteAttribution(
                    by=user_id, source=session_id, auth=request_write_auth()
                ),
            )
        )

    async def _background_symbol_rescan(
        self, root: str, name: str, session_id: str, user_id: str, *, tier: str | None,
        expected_kind: RootKind | None = None,
    ) -> None:
        import asyncio as _asyncio
        import logging as _logging
        import os as _os
        from menhir.core.ingest_guard import IngestPathNotAllowedError, ensure_ingest_path_allowed
        from menhir.infrastructure.project_scanner import ProjectScanner as _PS

        _log = _logging.getLogger(__name__)
        from menhir.domain.project_identity import ProjectIdentityRefused as _Refused
        from menhir.infrastructure.structure_write_fence import (
            WRITE_AUTH_SYSTEM,
            WriteAttribution,
        )
        from menhir.services.remote_projects import refuse_if_remote

        try:
            refuse_if_remote(self.built.graph_adapter, name)
        except _Refused as exc:
            _log.warning("Background symbol rescan skipped: %s", exc)
            return
        if not root or not await _asyncio.to_thread(_os.path.isdir, root):
            return
        # Re-checked here rather than trusted from the scheduling site: this coroutine is a
        # detached task and the tier it must be judged against is the one passed in, never a
        # ContextVar read from whatever context happens to be current when it runs.
        try:
            root = str(ensure_ingest_path_allowed(root, tier=tier))
        except IngestPathNotAllowedError as exc:
            _log.warning("Background symbol rescan refused: project=%s error=%s", name, exc)
            return
        # Re-checked here for the reason stated directly above about the ingest path: this is a
        # detached task, so the decision made at the scheduling site is stale by the time it runs.
        # The directory can be replaced by a worktree, or the project can be claimed by another
        # root, in that window -- and unlike the caller-supplied write, this one reads the tree
        # off disk, so the shape IS observable and the full refusal applies.
        from menhir.domain.project_identity import (
            ProjectIdentityRefused, ensure_scan_root_owns_identity,
        )
        from menhir.infrastructure.repo_topology import classify_root
        try:
            ensure_scan_root_owns_identity(
                topology=await _asyncio.to_thread(classify_root, root),
                project_name=name,
                recorded_root_path=await _asyncio.to_thread(
                    self.built.graph_adapter.get_project_root_path, name
                ),
                tier=tier,
                force=False,
                expected_kind=expected_kind,
            )
        except ProjectIdentityRefused as exc:
            _log.warning("Background symbol rescan refused: project=%s error=%s", name, exc)
            return
        # CF-257. This writer produces its OWN scan, so it carries no identity from the request
        # that scheduled it -- and the choke point refuses an id-less scan, which would have made
        # every symbol rescan a silent failure. It settles with no action: this path may resolve
        # an identity that already exists, never transfer one, because it runs detached from any
        # caller that could hold operator authority.
        from menhir.services.project_identity_service import settle_project_identity
        try:
            rescan_claim, resolution = await _asyncio.to_thread(
                settle_project_identity,
                self.built.graph_adapter,
                root_path=root,
                display_name=name,
            )
        except Exception as exc:
            _log.warning("Background symbol rescan identity failed: project=%s error=%s", name, exc)
            return
        if rescan_claim is None:
            _log.warning(
                "Background symbol rescan skipped: project=%s needs an identity decision (%s)",
                name, resolution.reason,
            )
            return
        try:
            scan_generation = await _asyncio.to_thread(
                self.built.graph_adapter.begin_structure_scan, rescan_claim
            )
            folders = await _asyncio.to_thread(
                self.built.graph_adapter.get_scan_folders, rescan_claim.project_id
            )
            fresh_scan = await _asyncio.to_thread(_PS().scan, root, name, **folders)
            fresh_scan.project_id = rescan_claim.project_id
            fresh_scan.identity_generation = rescan_claim.generation
            fresh_scan.scan_generation = scan_generation
            await _asyncio.to_thread(
                self.built.graph_adapter.write_project_structure,
                fresh_scan,
                session_id,
                user_id,
                attribution=WriteAttribution(
                    by=user_id, source="system:rescan", auth=WRITE_AUTH_SYSTEM
                ),
            )
            _log.info(
                "Background symbol rescan complete: project=%s symbols=%d",
                name,
                len(fresh_scan.symbols),
            )
        except Exception as exc:
            _log.warning(
                "Background symbol rescan failed: project=%s error=%s", name, exc
            )
            _push_background_error(session_id, f"symbol-rescan {name} failed: {exc}")

    async def query_structure(
        self, project: str, query_type: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | list[Any]:
        if query_type == "projects":
            return _to_jsonable(
                await self._off_loop(self.built.graph_adapter.list_structure_projects)
            )
        if query_type == "orphan_structure_projects":
            return _to_jsonable(
                await self._off_loop(self.built.graph_adapter.list_orphan_structure_projects)
            )
        if query_type == "beacon_evidence":
            # `project` is the stable project id. Refusals come back as {"error": ...} so the
            # MCP tool can report them without an exception crossing the transport.
            from menhir.services.beacon_evidence import (
                BeaconEvidenceError,
                build_provider_evidence,
            )

            try:
                return await self._off_loop(
                    build_provider_evidence, self.built.graph_adapter, project
                )
            except BeaconEvidenceError as exc:
                return {"error": str(exc)}
        if query_type == "beacon_projects_for_repository":
            # `project` is a repository origin: which indexed projects Beacon may ask for.
            from menhir.services.beacon_evidence import (
                BeaconEvidenceError,
                find_projects_by_repository,
            )

            try:
                return {
                    "projects": await self._off_loop(
                        find_projects_by_repository, self.built.graph_adapter, project
                    )
                }
            except BeaconEvidenceError as exc:
                return {"error": str(exc)}
        if query_type == "documents":
            # params: optional path_filter (via "path"), document_type (via "doc_type")
            path_filter = params.get("path", "") if params else ""
            doc_type = params.get("doc_type") if params else None
            return _to_jsonable(
                await self._off_loop(
                    self.built.graph_adapter.query_documents,
                    project,
                    path_filter=path_filter,
                    document_type=doc_type,
                )
            )
        answer = await self._off_loop(
            self.built.graph_adapter.query_structure,
            project,
            query_type,
            **(params or {}),
        )
        await self._off_loop(
            say_what_is_not_filled, self.built.graph_adapter, project, query_type, params or {}, answer
        )
        return _to_jsonable(answer)
