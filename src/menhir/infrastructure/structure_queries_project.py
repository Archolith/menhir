"""write_project: MERGE structural entities and edges from a scan result.

Part of StructureGraphWriter; composed by menhir.infrastructure.structure_queries.
"""

from __future__ import annotations

from datetime import (
    datetime,
    timezone,
)
from uuid import uuid4

from menhir.domain.utils import symbol_structure_path
from menhir.infrastructure.project_identity_binding import NestedTarget
from menhir.infrastructure.project_scanner import (
    SCANNER_SCHEMA_VERSION,
    ProjectScanResult,
)
from menhir.infrastructure.structure_queries_core import (
    STRUCTURE_SOURCE,
    logger,
)


class ProjectWriteMixin:
    """write_project: MERGE structural entities and edges from a scan result."""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def write_project(
        self,
        scan: ProjectScanResult,
        session_id: str,
        user_id: str,
        *,
        nested_targets: dict[str, NestedTarget] | None = None,
    ) -> dict[str, int]:
        """MERGE structural entities + edges from a scan result.

        Returns ``{"entities": N, "edges": M}``.
        """
        now = datetime.now(timezone.utc).isoformat()
        entity_count = 0
        edge_count = 0
        # #99. Read once and thread it through every read-back and every prune below, so the rows
        # this scan retires or deletes are the rows the identity gate authorised it to write --
        # rather than whatever currently answers to the same display name.
        project_id = getattr(scan, "project_id", None)

        unread = set(getattr(scan, "import_sources_unread", None) or [])

        # 0. Incremental diff — compare stored file mtimes to determine which
        #    files actually changed so we can skip symbol rewrites for the rest.
        stored_mtimes = self.get_file_mtimes(scan.name, project_id)
        scan_mtime_map = {f.rel_path: f.file_mtime for f in scan.files}
        stored_cut: set[str] = set()
        stored_schema: int | None = None
        if stored_mtimes:
            stored_cut = self.stored_truncated_paths(scan.name, project_id)
            stored_schema = self._stored_scanner_schema(scan.name, project_id)
        # Adopt after the stored reads, so an adopted file counts as changed, and before the
        # first prune or MERGE below touches the rows.
        self._adopt_rows_under_name(scan.name, project_id)

        if stored_mtimes:
            changed_paths: set[str] | None = {
                p
                for p, mtime in scan_mtime_map.items()
                if stored_mtimes.get(p) != mtime
            }
            # `_mark_symbols_outdated` clears the time of a file nobody edited.
            # A stored 0.0 (cleared, or a duplicated path) is no evidence of an edit either.
            edited_paths = {
                p
                for p in changed_paths
                if stored_mtimes.get(p) != 0.0 and (p in stored_mtimes or p not in stored_cut)
            } - unread
            # A scanner rules change rewrites what a symbol stores (e.g. v11 elides text
            # literals from signatures), so an unchanged mtime no longer proves the stored
            # symbols are current: rewrite every scanned file once. Heat still counts edits only.
            new_schema = stored_schema != SCANNER_SCHEMA_VERSION
            if new_schema:
                changed_paths = set(scan_mtime_map)
            # The symbol cap covers the whole project, so an edit elsewhere can bring an unchanged
            # file's symbols in or push them out. Rewrite it, or they stay missing with no mark.
            changed_paths |= (stored_cut ^ set(scan.truncated_symbol_files)) & set(scan_mtime_map)
            # A file that could not be read keeps its stored symbols until the next scan (step 11d).
            # A changed Lean body with a restored mtime can have an identical outline.
            # Single-step projects are bounded by the publication cost limit.
            if project_id and any(path.endswith(".lean") for path in scan_mtime_map):
                from menhir.infrastructure.structure_proofs import changed_sources

                changed_paths.update(changed_sources(self.neo4j, scan))
            changed_paths -= unread
            deleted_paths = set(stored_mtimes.keys()) - set(scan_mtime_map.keys())
            logger.debug(
                "Incremental diff: project=%s changed=%s deleted=%s",
                scan.name,
                sorted(changed_paths)[:10],
                sorted(deleted_paths)[:10],
            )
            # Same capacity-vs-destruction rule as the stale-role prune below: on a
            # truncated scan, absence from scan.files is the cap's doing, not deletion.
            if deleted_paths and not scan.partial_index:
                self._delete_file_entities(scan.name, list(deleted_paths), project_id)
            elif deleted_paths and scan.partial_index:
                logger.info(
                    "Skipping incremental file prune for project=%s: scan truncated, "
                    "%d stored paths absent from the scan map are not evidence of deletion",
                    scan.name,
                    len(deleted_paths),
                )
                # They keep symbols written under the old rules, and this scan records the new ones.
                if new_schema:
                    self._mark_symbols_outdated(scan.name, sorted(deleted_paths), project_id)
            if edited_paths:
                self._increment_heat(scan.name, list(edited_paths))
        else:
            # A first complete scan can replace all symbols. A partial scan cannot: older
            # symbols may lack file_mtime, so an empty mtime map does not prove that no
            # previously indexed files exist outside this capped view.
            changed_paths = (
                {entry.rel_path for entry in scan.files} - unread if scan.partial_index else None
            )
            deleted_paths = set()

        # 1. Project entity
        self.merge_project_entity(scan, session_id=session_id, user_id=user_id, now=now)
        entity_count += 1

        # 2. Directory entities (batched)
        dir_rows = [
            {
                "uuid": str(uuid4()),
                "structure_project": scan.name,
                "structure_project_id": getattr(scan, "project_id", None),
                "structure_path": d.rel_path,
                "structure_role": "directory",
                "name": d.rel_path.rstrip("/").split("/")[-1],
                "content": d.purpose or f"Directory: {d.rel_path}",
                "session_id": session_id,
                "user_id": user_id,
                "now": now,
            }
            for d in scan.directories
        ]
        entity_count += self._merge_entities_batch(dir_rows)

        # 2b. Prune directories the scan no longer sees. Unlike files this is a full
        #     set-difference, not an mtime diff: directories have no mtime, and a stale one is
        #     identified purely by absence from the current scan. Same capacity rule as
        #     every other prune: a truncated scan is not evidence of absence.
        if not scan.partial_index:
            stale_dirs = self._delete_stale_directories(
                scan.name, [d.rel_path for d in scan.directories], project_id
            )
            if stale_dirs:
                logger.info(
                    "Pruned %d stale directory entities for project=%s",
                    stale_dirs,
                    scan.name,
                )
        else:
            logger.info(
                "Skipping stale-directory pruning for project=%s: scan truncated, "
                "absence from this scan is not evidence of deletion",
                scan.name,
            )

        # 3. File entities (batched) — includes file, entrypoint, config, test roles
        file_rows = [
            {
                "uuid": str(uuid4()),
                "structure_project": scan.name,
                "structure_project_id": getattr(scan, "project_id", None),
                "structure_path": f.rel_path,
                "structure_role": f.role,
                "name": f.rel_path.split("/")[-1],
                "content": f.description or f.rel_path,
                "file_mtime": f.file_mtime,
                "structure_stack_root": getattr(f, "stack_root", "") or "",
                "structure_test_runner": getattr(f, "test_runner", "") or "",
                "session_id": session_id,
                "user_id": user_id,
                "now": now,
            }
            for f in scan.files
        ]
        entity_count += self._merge_entities_batch(file_rows)

        # 3b. Prune file entities the scan no longer sees.
        #
        # The mtime diff above CANNOT do this. `get_file_mtimes` only returns entities with
        # `file_mtime > 0`, so anything written before mtimes existed is absent from
        # `stored_mtimes`, never lands in `deleted_paths`, and survives every future scan.
        # Live proof: workspace-meta carried ~118 `.agent/sandboxes/sbx-test-posix/**`
        # entities for a directory that no longer exists on disk at all.
        #
        # GUARDED ON A NON-TRUNCATED SCAN. Unlike directories, files are subject to
        # `_MAX_KEY_FILES`. When the cap binds, `scan.files` is a TRUNCATED view, and a
        # set-difference against it would retire every eligible file the cap happened to
        # drop -- turning a capacity limit into data loss. Pruning is therefore skipped
        # entirely while `partial_index` is true; a truncated scan is not evidence of
        # absence here either.
        if not scan.partial_index:
            stale_files = self._delete_stale_role_entities_multi(
                scan.name,
                ["file", "entrypoint", "config", "test"],
                [f.rel_path for f in scan.files],
                project_id,
            )
            if stale_files:
                logger.info(
                    "Pruned %d stale file entities for project=%s",
                    stale_files,
                    scan.name,
                )
        elif scan.files:
            logger.warning(
                "Skipping stale-file pruning for project=%s: scan truncated "
                "(%d/%d eligible indexed), so absence from this scan is not evidence the "
                "file is gone.",
                scan.name,
                scan.files_indexed,
                scan.files_eligible,
            )

        # 3c. Prune scanner-written `document` entities the scan no longer sees (PR #125 F5).
        #
        # The A0 orientation docs (`.agent/README.md`, `.agent/architecture.md`, ...) are
        # written through the same batch MERGE as files but carry the `document` role, which
        # the multi-role file prune above deliberately excludes: `ingest_document` writes the
        # same role with absolute-path keys and the `document-ingest` source label, and those
        # are not the scan's to retire. Restricting the prune to STRUCTURE_SOURCE (passed as a
        # parameter, never a literal) makes this the scanner pruning only what the scanner wrote.
        # Same capacity rule: a truncated scan is not evidence of absence. An empty keep-list on
        # a complete scan means the project has no orientation docs any more, and every stale
        # one is retired -- the single-role prune's documented semantics, shared with endpoints
        # and dependencies.
        if not scan.partial_index:
            stale_docs = self._delete_stale_role_entities(
                scan.name,
                "document",
                [f.rel_path for f in scan.files if f.role == "document"],
                project_id,
                source=STRUCTURE_SOURCE,
            )
            if stale_docs:
                logger.info(
                    "Pruned %d stale scanner document entities for project=%s",
                    stale_docs,
                    scan.name,
                )

        # 4. Dependency entities (batched)
        dep_rows = [
            {
                "uuid": str(uuid4()),
                "structure_project": scan.name,
                "structure_project_id": getattr(scan, "project_id", None),
                "structure_path": f"dep:{dep}",
                "structure_role": "dependency",
                "name": dep,
                "content": f"Dependency: {dep}",
                "session_id": session_id,
                "user_id": user_id,
                "now": now,
            }
            for dep in scan.dependencies
        ]
        entity_count += self._merge_entities_batch(dep_rows)

        # 4b. Prune dependencies the scan no longer sees. This role had no prune path at all,
        #     so a removed package kept its entity and its DEPENDS_ON edge forever. Gated on
        #     scan completeness for the same reason as endpoints: manifests are read from the
        #     scanned tree, so a truncated scan can under-report them.
        if not scan.partial_index:
            stale_deps = self._delete_stale_role_entities(
                scan.name, "dependency", [f"dep:{dep}" for dep in scan.dependencies],
                project_id,
            )
            if stale_deps:
                logger.info(
                    "Pruned %d stale dependency entities for project=%s",
                    stale_deps,
                    scan.name,
                )

        # 5. Endpoint entities (batched)
        ep_rows = [
            {
                "uuid": str(uuid4()),
                "structure_project": scan.name,
                "structure_project_id": getattr(scan, "project_id", None),
                "structure_path": f"endpoint:{ep.file_path}:{ep.name}",
                "structure_role": "endpoint",
                "name": ep.name,
                "content": f"{ep.kind}: {ep.name} in {ep.file_path}",
                "session_id": session_id,
                "user_id": user_id,
                "now": now,
            }
            for ep in scan.endpoints
        ]
        entity_count += self._merge_entities_batch(ep_rows)

        # 5b. Prune endpoints the scan no longer sees.
        #
        # GATED ON SCAN COMPLETENESS, NOT ON A NON-EMPTY KEEP-LIST. Endpoints are derived from
        # `scan.files` (see `_detect_endpoints`), so they inherit the file cap and the same rule
        # as files applies: a truncated scan is not evidence of absence. But an EMPTY keep-list
        # on a COMPLETE scan is a real answer -- "this project exposes nothing" -- and the old
        # empty-list guard made that unrepresentable. The archolith umbrella sat on 102 endpoints
        # belonging to nested repos it no longer indexes, permanently, because stopping at repo
        # boundaries dropped its own endpoint count to zero and the guard read that as failure.
        # An unread file reported no endpoints, so its stored ones would look stale.
        if not scan.partial_index and not unread:
            stale_eps = self._delete_stale_role_entities(
                scan.name, "endpoint", [f"endpoint:{ep.file_path}:{ep.name}" for ep in scan.endpoints],
                project_id,
            )
            if stale_eps:
                logger.info(
                    "Pruned %d stale endpoint entities for project=%s",
                    stale_eps,
                    scan.name,
                )

        # 6. CONTAINS edges: project→dir, dir→subdir, dir→file
        contains_edges = self._build_contains_edges(scan)
        edge_count += self._write_edges_batch("CONTAINS", contains_edges, scan.name)

        # 7. DEPENDS_ON edges: project→dependency
        depends_edges = [
            {"source_path": ".", "target_path": f"dep:{dep}"}
            for dep in scan.dependencies
        ]
        edge_count += self._write_edges_batch("DEPENDS_ON", depends_edges, scan.name)

        # 8. TESTS edges: test→source
        test_edges = [
            {"source_path": te.test_path, "target_path": te.source_path}
            for te in scan.test_edges
        ]
        edge_count += self._write_edges_batch("TESTS", test_edges, scan.name)

        # 9. IMPORTS edges: file→file
        import_edges = [
            {"source_path": ie.source_path, "target_path": ie.target_path}
            for ie in scan.imports
        ]
        edge_count += self._write_edges_batch("IMPORTS", import_edges, scan.name)

        # 9b. #680: replace, not accumulate. A file that drops an import, or a test whose name
        #     now points at a better-ranked source, must lose the old edge.
        scanned_paths = [f.rel_path for f in scan.files]
        sources = [p for p in scanned_paths if p not in unread]
        for rel_type, edges in (("TESTS", test_edges), ("IMPORTS", import_edges)):
            stale = self._delete_stale_derived_edges(
                scan.name, rel_type, scanned_paths, edges, project_id, sources=sources
            )
            if stale:
                logger.info(
                    "Pruned %d stale %s edges for project=%s", stale, rel_type, scan.name
                )

        # 10. EXPOSES edges: project→endpoint
        exposes_edges = [
            {"source_path": ".", "target_path": f"endpoint:{ep.file_path}:{ep.name}"}
            for ep in scan.endpoints
        ]
        edge_count += self._write_edges_batch("EXPOSES", exposes_edges, scan.name)

        # 11. Links to other projects
        #     One file that was not read could still hold a reference that was not found again.
        saw_every_file = not scan.partial_index and not unread
        edge_count += self.write_other_projects(
            scan, session_id=session_id, user_id=user_id, now=now, prune_calls=saw_every_file,
            nested_targets=nested_targets,
        )

        # 11d. The symbols of a file that could not be read are old, or missing for a new or returned file.
        if stale_symbols := sorted(unread & set(scan_mtime_map)):
            self._mark_symbols_outdated(scan.name, stale_symbols, project_id)

        # 12. Symbols: delete stale + write new (DETACH DELETE also removes stale CALLS edges)
        #     Incremental: only touch symbols for files whose mtime changed.
        sym_entities, sym_edges = self._write_symbols(
            scan.symbols,
            scan.truncated_symbol_files,
            scan.name,
            project_id=getattr(scan, "project_id", None),
            session_id=session_id,
            user_id=user_id,
            now=now,
            changed_paths=changed_paths,
        )
        entity_count += sym_entities
        edge_count += sym_edges

        # 13. Intra-project CALLS edges: symbol→symbol (function-level call graph)
        if scan.call_edges:
            intra_calls = [
                {"source_path": ce.caller_path, "target_path": ce.callee_path}
                for ce in scan.call_edges
            ]
            edge_count += self._write_edges_batch("CALLS", intra_calls, scan.name)

        # 13b. Replace, not accumulate (#908). A first complete scan starts with new symbols, so it has
        #      nothing to prune. A call can depend on any file (a re-export, a base class), so one file
        #      that was not read is enough to prove nothing.
        if changed_paths is not None and saw_every_file:
            callees: dict[str, list[str]] = {
                symbol_structure_path(s.file_path, s.name, s.parent): []
                for s in scan.symbols if s.kind != "class"
            }
            for ce in scan.call_edges:
                callees.setdefault(ce.caller_path, []).append(ce.callee_path)
            stale_calls = self._delete_stale_call_edges(
                scan.name,
                [{"path": path, "keep": keep} for path, keep in callees.items()],
                project_id,
            )
            if stale_calls:
                logger.info("Pruned %d stale CALLS edges for project=%s", stale_calls, scan.name)

        # 13c. Collect retired file/directory rows that nothing points at (#910). Only a complete
        #      scan can prove every path was seen, so a partial scan keeps all retired rows.
        if not scan.partial_index:
            self._collect_removed_files(scan.name, project_id)

        self.complete_project(scan)

        logger.info(
            "Structure write complete: project=%s entities=%d edges=%d",
            scan.name,
            entity_count,
            edge_count,
        )
        return {"entities": entity_count, "edges": edge_count}

    # ------------------------------------------------------------------
    # Pieces shared with the folder-by-folder save (structure_publication)
    # ------------------------------------------------------------------

    def merge_project_entity(
        self, scan: ProjectScanResult, *, session_id: str, user_id: str, now: str
    ) -> None:
        self._merge_entity(
            structure_project=scan.name,
            structure_project_id=getattr(scan, "project_id", None),
            structure_path=".",
            structure_role="project",
            name=scan.name,
            content=scan.description or f"{scan.stack} project",
            session_id=session_id,
            user_id=user_id,
            now=now,
            extra={
                "stack": scan.stack,
                "root_path": scan.root_path,
                # The description exactly as the scanner read it from .agent/README.md or
                # CLAUDE.md -- empty when neither exists. `content` above substitutes a
                # display placeholder ("python project") for readability; consumers that must
                # not present an invented purpose as indexed fact (Beacon generation) read
                # this property instead (PR #125 F4).
                "indexed_description": scan.description or "",
                # Stored with the first step of a save, so that a scan that continues it keeps the choice.
                **({} if scan.function_folders is None else {"function_folders": scan.function_folders}),
                **({} if scan.filled_folders is None else {"filled_folders": scan.filled_folders}),
            },
        )

    def write_other_projects(
        self,
        scan: ProjectScanResult,
        *,
        session_id: str,
        user_id: str,
        now: str,
        prune_calls: bool,
        nested_targets: dict[str, NestedTarget] | None = None,
    ) -> int:
        """Links to projects this one calls and to repositories nested in it. Returns how many.

        *prune_calls*: every file was read, so a reference that was not found again is gone.
        """
        written = 0
        # 11. CALLS edges: project→project (cross-project)
        for ref in scan.cross_project_refs:
            self._write_calls_edge(scan.name, ref, session_id, user_id, now)
            written += 1

        #     The mechanism is part of the edge, so a pair can have two; prune those not found again.
        if prune_calls:
            stale_refs = self._delete_stale_project_call_edges(
                scan.name,
                [f"{ref.mechanism}:{ref.target_project}" for ref in scan.cross_project_refs],
                scan.project_id,
            )
            if stale_refs:
                logger.info("Pruned %d stale project CALLS edges for project=%s", stale_refs, scan.name)

        # 11b. CONTAINS_REPO edges: umbrella project→nested repository. The scan stops at a
        #      nested repo rather than absorbing its files; this records the containment it
        #      declined to descend through.
        nested_repos = list(getattr(scan, "nested_repos", []) or [])
        for nested in nested_repos:
            target = (nested_targets or {}).get(nested.rel_path)
            self._write_contains_repo_edge(
                scan.name, nested, session_id, user_id, now, target=target
            )
            written += 1

        # 11c. Prune CONTAINS_REPO edges for repos the scan no longer finds. Only the EDGE is
        #      removed; the child project keeps its own entities and is ingested on its own.
        #      Gated on scan completeness like the role prunes -- the file cap cannot truncate
        #      directory traversal, but a partial scan is not a claim about what is absent.
        if not scan.partial_index:
            stale_repos = self._delete_stale_contains_repo_edges(
                scan.name, [n.rel_path for n in nested_repos], scan.project_id
            )
            if stale_repos:
                logger.info(
                    "Pruned %d stale CONTAINS_REPO edges for project=%s",
                    stale_repos,
                    scan.name,
                )
        return written

    def complete_project(self, scan: ProjectScanResult) -> None:
        # This is the completion marker for the entire structural transaction. A failed
        # entity/edge/prune statement never publishes a new fingerprint, coverage or Beacon
        # binding. The adapter commits all of the above and this marker atomically.
        completion = self.neo4j.execute(
            """
            MATCH (p:Entity {structure_project: $name, structure_role: 'project'})
            WHERE p.structure_project_id = $project_id
            SET p.scan_fingerprint = $fingerprint,
                p.proof_scan_generation = $proof_generation,
                p.scan_narrative_marker = coalesce($narrative_marker, p.scan_narrative_marker),
                p.scanner_schema = $scanner_schema,
                p.files_discovered = $discovered,
                p.files_eligible = $eligible,
                p.files_indexed = $indexed,
                p.partial_index = $partial,
                p.files_symbols_truncated = $without_symbols,
                p.folders_without_functions = $folders_without_functions,
                p.files_unfollowed_imports = $unfollowed_imports,
                p.name_uses = $name_uses,
                p.name_uses_partial = $name_uses_partial,
                p.indexed_commit = $commit,
                p.indexed_repository = $repository,
                p.indexed_dirty = $dirty
            RETURN count(p) AS updated
            """,
            {"name": scan.name, "project_id": scan.project_id,
             "fingerprint": scan.scan_fingerprint,
             "proof_generation": None if scan.import_sources_unread or scan.truncated_symbol_files else scan.scan_generation,
             "narrative_marker": getattr(scan, "narrative_marker", None),
             "scanner_schema": SCANNER_SCHEMA_VERSION,
             "discovered": scan.files_discovered, "eligible": scan.files_eligible,
             "indexed": scan.files_indexed, "partial": scan.partial_index,
             "without_symbols": len(scan.truncated_symbol_files),
             "folders_without_functions": scan.folders_without_functions,
             "unfollowed_imports": scan.files_unfollowed_imports,
             "name_uses": None if scan.name_uses is None
             else [f"{n.name} {n.uses} {n.unmatched}" for n in scan.name_uses],
             # A file left out or not read may hold the only use of a name.
             "name_uses_partial": scan.partial_index or bool(scan.import_sources_unread),
             "commit": getattr(scan, "indexed_commit", "") or "",
             "repository": getattr(scan, "indexed_repository", "") or "",
             "dirty": bool(getattr(scan, "indexed_dirty", False))},
        )
        if not completion or int(completion[0].get("updated", 0)) != 1:
            raise RuntimeError(
                f"Structure completion marker for {scan.name!r} did not address exactly "
                "one project node; refusing publication"
            )
