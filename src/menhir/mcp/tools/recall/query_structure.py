"""MCP tool: query_structure — query the structural project graph."""

from __future__ import annotations

import os
from collections import Counter

from menhir.domain.structure_paths import (
    is_absolute_spelling,
    normalize_query_path,
    normalize_query_paths,
)
from menhir.infrastructure.polyglot_treesitter_core import import_link_gap, symbol_read_gap
from menhir.infrastructure.project_identity_binding import binding_host
from menhir.mcp.contracts import ToolScope
from menhir.mcp.tools.base import BaseTextTool
from menhir.mcp.tools.recall.impact_providers import optional_impact
from menhir.mcp.telemetry.tracker import McpToolRefusal

# Read-time existence check on a project's root_path — the structural-graph analogue of
# stale_labeling.py's file-anchor advisory. The structural graph reflects the last
# ingest_project scan, not live filesystem state: a project whose root_path was deleted
# or moved keeps returning its last-known files/symbols/imports with no signal that the
# checkout is gone (e.g. after a branch merge that removed the worktree). Label-only —
# does not filter, delete, or refuse the query; the caller decides whether to trust it.
STRUCT_STALE_REASON = "project_root_missing"
STRUCT_STALE_ACTION = "verify_project_path_or_reingest"
STRUCT_STALE_ADVISORY = (
    "root_path no longer exists on disk. This reflects the last ingest_project scan, not "
    "live filesystem state — files/symbols/imports below may be gone, moved, or merged "
    "elsewhere (e.g. a branch merged into another checkout). Verify the path before "
    "relying on this, or re-run ingest_project if the project moved."
)


def _root_status(entry: dict) -> str:
    """Classify a project by whether its recorded root still exists on disk.

    Four states, not two. A project node with NO `root_path` is not evidence that the root is
    fine -- it is a project that was never scanned. Those nodes are created as MERGE targets by
    the CONTAINS_REPO and CALLS writers, which record a name and nothing else, and they also
    predate root_path being persisted. Collapsing "unrecorded" into "ok" is what let
    `menhir` keep 3,199 entities while passing every staleness check. Nor is a project bound to
    ANOTHER host's directory anything this machine can classify: only the host that owns the
    root can say whether it still exists, and a local lookup would read "not on this machine"
    as "deleted". That is decided first, without touching the filesystem.

    Returns "ok", "missing" (root recorded, directory gone), "unscanned" (no root recorded), or
    "other_host" (bound to a host other than this server's).
    """
    host = str(entry.get("bound_host", "") or "")
    if host and host.casefold() != binding_host().casefold():
        return "other_host"
    root = str(entry.get("root_path", ""))
    if not root:
        return "unscanned"
    return "ok" if os.path.isdir(root) else "missing"


def _root_missing(projects: list[dict], project: str) -> str:
    """Return the stale project's root_path if its directory no longer exists, else "".

    An other-host project never reports: its root is not this machine's to check.
    """
    for p in projects:
        if str(p.get("name", "")) == project:
            root = str(p.get("root_path", ""))
            return root if _root_status(p) == "missing" else ""
    return ""


def _attr_value(value: object) -> str:
    """Compact, single-line, ASCII-only rendering of a user-influenced attribution value."""
    text = "".join(
        c if c.isascii() and c.isprintable() and c not in "[]" else "?" for c in str(value)
    )
    text = " ".join(text.split())
    return text[:60] or "?"


def _last_write_tag(last_write: object) -> str:
    """` [last write: by=.. auth=.. source=..]` for a project line, or "" when unattributed."""
    if not isinstance(last_write, dict) or last_write.get("by") is None:
        return ""
    parts = [
        f"{key}={_attr_value(last_write[key])}"
        for key in ("by", "auth", "source")
        if last_write.get(key) is not None
    ]
    return f" [last write: {' '.join(parts)}]"


def _indexed_tag(entry: dict) -> str:
    """` [indexed: <commit8>]`, ` +uncommitted` when dirty, or "" with no recorded commit."""
    commit = str(entry.get("indexed_commit", "") or "")
    if not commit:
        return ""
    dirty = " +uncommitted" if entry.get("indexed_dirty") else ""
    return f" [indexed: {_attr_value(commit[:8])}{dirty}]"


def _import_coverage(query_type: str, raw_path: str, path: str, _meta: dict, coverage: dict) -> list[str]:
    if query_type in _IMPORT_QUERY_TYPES:
        if _scripts_may_import(raw_path.split(",")):
            coverage["files_unfollowed_imports"] = _meta.get("files_unfollowed_imports")
        paths = [p.strip() for p in path.split(",") if p.strip()]
        if paths and (link_gap := _link_gap_clause(paths)):
            coverage["import_link_gap"] = link_gap
        return paths
    return []


def _project_banner(_meta: dict, project: str, projects: list) -> str:
    other_host_note = _other_host_note(_meta, project)
    stale_root = _root_missing(projects, project)
    return other_host_note or (
        f"[STALE] {project} {STRUCT_STALE_ADVISORY} (root_path={stale_root})\n\n"
        if stale_root
        else ""
    )


def _other_host_note(entry: dict, project: str) -> str:
    """One-line note for a project indexed on another host, or "" for any other project."""
    if _root_status(entry) != "other_host":
        return ""
    host = _attr_value(entry.get("bound_host"))
    return (
        f"Note: {project} was indexed on host {host}; its root cannot be checked from here, "
        "so this is as of its last scan.\n\n"
    )


async def query_structure(
    query_type: str,
    project: str = "",
    path: str = "",
    namespace: str = "",
    audit_cursor: str = "",
) -> str:
    """Query the structural code graph for project layout, files, imports, tests, and endpoints.

    Use this tool to understand project structure, find files, trace imports,
    identify test coverage, list endpoints, or see cross-project dependencies.

    Args:
        query_type: What to query. One of:
            - "projects" — list all ingested projects
            - "overview" — project summary with entity/edge counts
            - "files" — list files (optionally filtered by path prefix)
            - "imports" — what a file imports and what imports it (requires path)
            - "tests" — test→source mappings (optionally filtered to a source file via path)
            - "endpoints" — all MCP tools and HTTP routes exposed by the project
            - "dependencies" — external packages the project depends on
            - "cross_refs" — cross-project references (CALLS edges)
            - "blast_radius" — trace impact of changed files, including projects that depend on
              this one (comma-separated files), or trace one Lean theorem with File.lean::Name
            - "affected_tests" — minimal test set for changed files, one command per stack
              (path = comma-separated file paths)
            - "symbols" — list functions/classes/methods (path = exact file, dir prefix with /, or empty for all)
            - "context" — full picture of one file: summary + symbols + imports + tests (requires path)
            - "documents" — scanned and ingested documents of the project (path = optional path filter)
        project: Project name (e.g. "menhir"). Required for all query types except "projects".
        path: File path filter. Used by "files" (prefix filter), "imports" (exact file), "tests" (source file),
            "blast_radius" and "affected_tests" (comma-separated list of changed file paths).
            For theorem blast_radius use File.lean::Qualified.name (8 hops, 5000 nodes,
            20000 edges, 10 examples). Missing proof evidence is inconclusive.
            "symbols" (exact file, dir prefix with trailing /, or empty), "context" (exact file).

        audit_cursor: Continue optional audit links for the same file blast_radius request.

    Returns:
        Structured text result with the requested information.
    """
    return await QueryStructureTool().execute(
        query_type=query_type, project=project, path=path, namespace=namespace, audit_cursor=audit_cursor
    )


class QueryStructureTool(BaseTextTool):
    name = "query_structure"
    scope = ToolScope.NAMESPACED
    required_tier = "readonly"
    title = "Query Structure"
    oauth_scopes = ("menhir:read",)
    read_only_hint = True
    destructive_hint = False
    open_world_hint = False
    description = (
        "Inspect indexed project layout, symbols, imports, tests, endpoints, dependencies and "
        "change impact. For recorded decisions or historical rationale, use recall_memories; "
        "linked memory previews here are not a substitute for targeted recall."
    )

    async def endpoint(
        self,
        query_type: str,
        project: str = "",
        path: str = "",
        namespace: str = "",
        audit_cursor: str = "",
    ) -> str:
        """query_type: projects, overview, files, imports, tests, endpoints,
        dependencies, cross_refs, blast_radius, affected_tests, symbols, context,
        documents.
        project is required except for projects. Check projects before trusting
        project-scoped results.

        path: prefix for files; exact file for imports, tests or context;
        comma-separated files for blast_radius or affected_tests. For theorem
        blast_radius use File.lean::Qualified.name (8 hops, 5000 nodes, 20000
        edges, 10 examples). Use an exact file,
        directory prefix ending in /, or empty for symbols.

        Repeat file blast_radius with audit_cursor from the previous page for more audit links.
        Results reflect the index, not necessarily the current checkout. Verify
        stale anchors and missing/partial indexes against current files. An empty
        result does not establish no dependencies, tests or impact.
        """
        if audit_cursor and (query_type != "blast_radius" or ".lean::" in path):
            raise McpToolRefusal("audit_cursor requires file blast_radius.")
        backend = self.get_backend()

        if query_type == "projects":
            projects = await backend.query_structure("", "projects")
            if not projects:
                return "No projects ingested yet. Use ingest_project to scan a project first."
            lines = ["Ingested projects:"]
            stale_names: list[str] = []
            unscanned_names: list[str] = []
            other_host_names: list[str] = []
            partial_names: list[str] = []
            for p in projects:
                status = _root_status(p)
                host = str(p.get("bound_host", "") or "")
                if status == "missing":
                    stale_names.append(str(p["name"]))
                elif status == "unscanned":
                    unscanned_names.append(str(p["name"]))
                elif status == "other_host":
                    other_host_names.append(str(p["name"]))
                tag = {
                    "missing": " [STALE: root_path missing]",
                    "unscanned": " [NEVER SCANNED: no root_path]",
                    "other_host": f" [OTHER HOST: {_attr_value(host)}]",
                }.get(status, "")
                tag += _indexed_tag(p)
                if saving := _save_under_way(p):
                    tag += f" [STILL BEING SAVED: {saving}]"
                elif p.get("partial_index"):
                    partial_names.append(str(p["name"]))
                    tag += (
                        f" [PARTIAL INDEX: {p.get('files_indexed')}/"
                        f"{p.get('files_eligible')} files]"
                    )
                lines.append(
                    f"  {p['name']} ({p.get('stack', '?')}){tag}"
                    f"{_last_write_tag(p.get('last_write'))} — {p.get('description', '')[:80]}"
                )
            if partial_names:
                lines.append("")
                lines.append(f"PARTIAL INDEX ({len(partial_names)}): {', '.join(partial_names)}")
                lines.append(
                    "  The file cap dropped eligible files in these projects. A negative "
                    "structural answer (no dependents, no tests) is NOT evidence of absence "
                    "for them. Re-scan with ingest_project(force=True) after raising the cap."
                )
            if stale_names:
                lines.append("")
                lines.append(f"STALE ({len(stale_names)}): {', '.join(stale_names)}")
                lines.append(f"  {STRUCT_STALE_ADVISORY}")
            if other_host_names:
                lines.append("")
                lines.append(
                    f"OTHER HOST ({len(other_host_names)}): {', '.join(other_host_names)}"
                    f" (checked from host {_attr_value(binding_host())})"
                )
                lines.append(
                    "  These projects were indexed on another machine, so their root cannot "
                    "be checked from here and their index is as of its last scan. To refresh, "
                    "scan from that host (for a remote: host run "
                    "`menhir sync --send-observation <PROJECT_KEY>`). If this server's "
                    "machine was renamed, run ingest_project here with "
                    'identity_action="adopt" and adopt_project_id=<id> (operator tier; a '
                    "plain ingest_project lists the candidate ids)."
                )
            if unscanned_names:
                lines.append("")
                lines.append(
                    f"NEVER SCANNED ({len(unscanned_names)}): {', '.join(unscanned_names)}"
                )
                lines.append(
                    "  These project nodes record no root_path, so whether the project still "
                    "exists on disk cannot be checked. Most are name-only stubs created by the "
                    "CONTAINS_REPO/CALLS writers. Run ingest_project against the real path to "
                    "resolve, or treat their entities as unverified."
                )
            # Rows must carry an `entities` count to be orphan rows. A backend that does not
            # implement this query type can echo back some other payload, and a diagnostic
            # banner must never be the thing that breaks the listing it is appended to.
            orphans = [
                o
                for o in (await backend.query_structure("", "orphan_structure_projects") or [])
                if isinstance(o, dict) and "entities" in o and o.get("name")
            ]
            if orphans:
                lines.append("")
                lines.append(
                    f"NO PROJECT NODE ({len(orphans)}): "
                    + ", ".join(f"{o['name']} ({o['entities']} entities)" for o in orphans)
                )
                lines.append(
                    "  Entities carry these structure_project values but no project entity "
                    "exists, so they appear in no listing and no staleness check reaches them. "
                    "Re-ingest to restore the project node, or delete the orphaned entities."
                )
            return "\n".join(lines)

        if not project:
            raise McpToolRefusal("project name is required for this query type.")

        projects = await backend.query_structure("", "projects")
        # A save can start or finish between the listing and the answer. Retry against the
        # newer listing, including misses, without ever returning an unstable all-clear.
        for _ in range(3):
            meta = next((p for p in projects if p.get("name") == project), None)
            if meta is None:
                raise McpToolRefusal(_format_unknown_project(project, projects), code="not_found")
            miss = None
            try:
                answer = await self._project_answer(
                    query_type, project, path, backend, namespace, projects, meta, audit_cursor,
                )
            except McpToolRefusal as exc:
                if exc.code != "not_indexed":
                    raise
                miss = exc
            projects = await backend.query_structure("", "projects")
            current = next((p for p in projects if p.get("name") == project), None)
            if current == meta:
                if miss is not None:
                    raise miss
                return answer
        raise McpToolRefusal(
            "The project index kept changing during this query. Retry after the scan finishes.",
            code="not_indexed",
        )

    async def _project_answer(
        self, query_type: str, project: str, path: str, backend, namespace: str, projects: list, _meta: dict,
        audit_cursor: str = "",
    ) -> str:

        # #679: answer for the stored spelling and say so, rather than letting `src\a.py` or
        # `./src/a.py` miss the index and read as "nothing depends on this".
        root = str(_meta.get("root_path", "") or "")
        raw_path = path
        path, rewrites = _normalize_for_query(query_type, path, root)
        notes = _rewrite_notes(rewrites, root)

        # Use the same coverage for matches and misses.
        coverage = {
            "known": _meta.get("files_indexed") is not None,
            "files_eligible": _meta.get("files_eligible"),
            "files_indexed": _meta.get("files_indexed"),
            "partial_index": bool(_meta.get("partial_index")),
            **{key: _meta.get(key) for key in ("folders_total", "folders_pending", "first_scan")},
        }
        paths = _import_coverage(query_type, raw_path, path, _meta, coverage)
        # Rich answers report their own coverage. Other formats share a single warning,
        # independent of any descriptions or filenames in the returned data.
        warning = _incomplete_warning(coverage)
        neg = "" if warning else _negative_qualifier(coverage)

        stale_banner = _project_banner(_meta, project, projects)

        try:
            text = await self._dispatch(
                query_type, project, path, backend, namespace, neg=neg, incomplete=coverage if warning else None,
            )
        except McpToolRefusal as refusal:
            if refusal.code == "not_indexed":
                if query_type == "affected_tests":
                    # The selector includes coverage in its own refusal.
                    warning = ""
                # The stale banner and path-rewrite notes explain a miss; keep them with it.
                raise McpToolRefusal(
                    stale_banner + notes + str(refusal) + warning,
                    code=refusal.code, hint=refusal.hint,
                ) from refusal
            raise
        except ValueError as e:
            raise McpToolRefusal(str(e), code="invalid_argument") from e
        if query_type in _LISTED_IMPORT_TYPES and (not neg or neg not in text) and (gap := _import_gaps(coverage)):
            text += f"\n\nNOTE: {gap}, so files that import or test this may be missing above."
        if query_type in {"overview", "blast_radius", "affected_tests"}:
            warning = ""
        if query_type == "blast_radius" and ".lean::" not in path:
            text += await optional_impact(project, paths, _meta, answer=text, audit_cursor=audit_cursor)
        return stale_banner + notes + text + warning

    async def _dispatch(
        self,
        query_type: str,
        project: str,
        path: str,
        backend,
        namespace: str = "",
        *,
        neg: str = "",
        incomplete: dict | None = None,
    ) -> str:
            """`neg` is the coverage qualifier appended to every 'nothing found' message.

            It is passed explicitly rather than read from the enclosing scope: `_dispatch` is
            a separate method, and referencing a bare name defined only in `endpoint` raises
            NameError on every call down that branch -- the exact defect that shipped silently
            in the `blast_radius`/`namespace` path (see CHANGELOG 2026-08-07).
            """
            if query_type == "overview":
                result = await backend.query_structure(project, "overview")
                return _format_overview(_with_incomplete_coverage(result, incomplete))

            if query_type == "files":
                kwargs = {"path_filter": path} if path else {}
                files = await backend.query_structure(project, "files", kwargs)
                if not files and path:
                    return _empty_prefix(f"No indexed files in {project} match '{path}'", neg)
                if not files:
                    return (
                        f"No files found in {project}{neg}"
                        + (f" matching '{path}'" if path else "")
                        + "."
                    )
                lines = [
                    f"Files in {project}"
                    + (f" matching '{path}'" if path else "")
                    + f" ({len(files)}):"
                ]
                for f in files:
                    role_tag = f" [{f['role']}]" if f["role"] != "file" else ""
                    desc = f.get("description", "")
                    desc_tag = f"  — {desc}" if desc and desc != f["path"] else ""
                    heat = f.get("hot_count", 0)
                    heat_tag = f" [hot:{heat}]" if heat else ""
                    lines.append(f"  {f['path']}{role_tag}{heat_tag}{desc_tag}")
                return "\n".join(lines)

            if query_type == "imports":
                if not path:
                    raise McpToolRefusal("path is required for imports query (the file to inspect).")
                result = await backend.query_structure(
                    project, "imports", {"file_path": path}
                )
                if not result["imports"] and not result["imported_by"]:
                    indexed = await _path_indexed(backend, project, path)
                    if indexed is False:
                        raise McpToolRefusal(_not_indexed(project, path, "imports"), code="not_indexed")
                    neg = _probed_qualifier(neg, indexed)
                lines = [f"Import graph for {path}:"]
                if result["imports"]:
                    lines.append(f"  Imports ({len(result['imports'])}):")
                    for p in result["imports"]:
                        lines.append(f"    → {p}")
                else:
                    lines.append(f"  Imports: (none found){neg}")
                if result["imported_by"]:
                    lines.append(f"  Imported by ({len(result['imported_by'])}):")
                    for p in result["imported_by"]:
                        lines.append(f"    ← {p}")
                else:
                    lines.append(f"  Imported by: (none found){neg}")
                return "\n".join(lines)

            if query_type == "tests":
                path = "" if path == "." else path  # the root means every mapping
                kwargs = {"file_path": path} if path else {}
                tests = await backend.query_structure(project, "tests", kwargs)
                if not tests and path:
                    indexed = await _path_indexed(backend, project, path)
                    if indexed is False:
                        raise McpToolRefusal(_not_indexed(project, path, "test mappings"), code="not_indexed")
                    return f"No test mappings found{_probed_qualifier(neg, indexed)} for {path}."
                if not tests:
                    qualifier = "" if neg == " (project fully indexed)" else neg
                    return (
                        f"No test mappings found in {project}. Menhir maps tests only for "
                        f"Python, TypeScript and JavaScript files.{qualifier}"
                    )
                lines = [
                    "Test coverage"
                    + (f" for {path}" if path else f" in {project}")
                    + f" ({len(tests)}):"
                ]
                for t in tests:
                    lines.append(f"  {t['test']} → {t['source']}")
                return "\n".join(lines)

            if query_type == "endpoints":
                eps = await backend.query_structure(project, "endpoints")
                if not eps:
                    return f"No endpoints found in {project}.{neg}"
                lines = [f"Endpoints in {project} ({len(eps)}):"]
                for ep in eps:
                    lines.append(f"  {ep['name']} — {ep.get('description', '')}")
                return "\n".join(lines)

            if query_type == "dependencies":
                deps = await backend.query_structure(project, "dependencies")
                if not deps:
                    return f"No dependencies found in {project}.{neg}"
                return f"Dependencies for {project} ({len(deps)}): {', '.join(deps)}"

            if query_type == "cross_refs":
                refs = await backend.query_structure(project, "cross_refs")
                if not refs:
                    return f"No cross-project references found for {project}.{neg}"
                lines = [f"Cross-project references from {project} ({len(refs)}):"]
                for r in refs:
                    lines.append(
                        f"  → {r['target']} via {r.get('mechanism', '?')} ({r.get('evidence', '')})"
                    )
                return "\n".join(lines)

            if query_type == "blast_radius":
                if not path:
                    raise McpToolRefusal("path is required for blast_radius query (comma-separated file paths).")
                file_paths = [p.strip() for p in path.split(",") if p.strip()]
                # namespace scopes only the open-TODO section of the result, which
                # reads :Todo through :TodoLocation. Omitted keeps the historical
                # cross-silo behavior, matching list_todos/get_todo.
                result = await backend.query_structure(
                    project,
                    "blast_radius",
                    {"file_paths": file_paths, "namespace": namespace or None},
                )
                if any(".lean::" in item for item in file_paths):
                    if result.get("kind") != "theorem_impact":
                        return "Theorem impact unavailable on this server. No conclusion about callers."
                    return _format_theorem_impact(result, project)
                result = _with_incomplete_coverage(result, incomplete)
                return _format_blast_radius(_scope_unfollowed(result, file_paths), project)

            if query_type == "affected_tests":
                if not path:
                    raise McpToolRefusal("path is required for affected_tests query (comma-separated file paths).")
                file_paths = [p.strip() for p in path.split(",") if p.strip()]
                result = await backend.query_structure(
                    project, "affected_tests", {"file_paths": file_paths}
                )
                result = _with_incomplete_coverage(result, incomplete)
                return _format_affected_tests(_scope_unfollowed(result, file_paths), neg=neg)

            if query_type == "symbols":
                result = await backend.query_structure(
                    project, "symbols", {"path": path}
                )
                if path and not (result or {}).get("symbols") and not (result or {}).get("truncated"):
                    if path.endswith("/"):
                        return _empty_prefix(f"No indexed symbols in {project} under '{path}'", neg)
                    indexed = await _path_indexed(backend, project, path)
                    if indexed is False:
                        raise McpToolRefusal(
                            _not_indexed(project, path, "symbols") + _name_may_be_left_out(result), code="not_indexed"
                        )
                    neg = _probed_qualifier(neg, indexed)
                return _format_symbols(result, path, project, neg=neg)

            if query_type == "context":
                if not path:
                    raise McpToolRefusal("path is required for context query (exact file path).")
                result = await backend.query_structure(
                    project, "context", {"path": path}
                )
                return _format_context(result)

            if query_type == "documents":
                # path = optional path_filter, doc_type = optional document_type filter
                kwargs = {"path": path} if path else {}
                result = await backend.query_structure(project, "documents", kwargs)
                if not result:
                    if path:
                        return _empty_prefix(f"No documents found for {project} under '{path}'", neg)
                    return f"No documents found for {project}.{neg}"
                lines = [f"Documents for {project} ({len(result)}):"]
                for d in result:
                    tag = (
                        f" [{d.get('doc_type', 'generic')}]"
                        if d.get("doc_type", "generic") != "generic"
                        else ""
                    )
                    lines.append(f"  {d['path']}{tag}")
                return "\n".join(lines)

            raise McpToolRefusal(
                f"Unknown query_type: {query_type}. Use one of: projects, overview, files, imports, "
                f"tests, endpoints, dependencies, cross_refs, blast_radius, affected_tests, "
                f"symbols, context, documents."
            )


_NORMALIZED_QUERY_TYPES = frozenset({"files", "imports", "tests", "symbols", "context"})
_PREFIX_QUERY_TYPES = frozenset({"files", "symbols"})
_MULTI_PATH_QUERY_TYPES = frozenset({"blast_radius", "affected_tests"})
#: Their answers come from import links, so an import that was not followed can leave a gap.
_IMPORT_QUERY_TYPES = frozenset({"imports", "tests", "context", "blast_radius", "affected_tests"})
#: Those that list links as they are; the other two word their own warning.
_LISTED_IMPORT_TYPES = frozenset({"imports", "tests", "context"})
#: Files that no TypeScript, JavaScript or page import can name.
_NOT_FOR_SCRIPTS = (
    ".py", ".pyi", ".go", ".java", ".kt", ".kts", ".rs", ".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx",
)


def _scripts_may_import(paths: list[str]) -> bool:
    return any(not p.strip().lower().endswith(_NOT_FOR_SCRIPTS) for p in paths)


def _link_gap_clause(paths: list[str]) -> str:
    """Distinct import-link gap clauses for *paths*, joined with '; ', or ''."""
    clauses = dict.fromkeys(
        clause for p in paths if (clause := import_link_gap(p.strip()))
    )
    return "; ".join(clauses)


def _scope_unfollowed(data: dict, paths: list[str]) -> dict:
    """*data* without the count of unfollowed imports when none of them can concern *paths*."""
    coverage = data.get("coverage")
    if not coverage:
        return data
    updated = dict(coverage)
    if not _scripts_may_import(paths):
        updated["files_unfollowed_imports"] = 0
    if gap := _link_gap_clause(paths):
        updated["import_link_gap"] = gap
    if updated == coverage:
        return data
    return {**data, "coverage": updated}


def _normalize_for_query(query_type: str, path: str, root: str) -> tuple[str, dict[str, str]]:
    """Return the path argument in stored spelling plus each caller spelling that changed."""
    if not path:
        return path, {}
    if query_type in _MULTI_PATH_QUERY_TYPES:
        paths, rewrites = normalize_query_paths(path.split(","), root)
        # An absolute path that could not be mapped is unchanged, but still worth a note.
        for original in (p.strip() for p in path.split(",")):
            if original and is_absolute_spelling(normalize_query_path(original, root)):
                rewrites.setdefault(original, normalize_query_path(original, root))
        return ",".join(paths), rewrites
    if query_type in _NORMALIZED_QUERY_TYPES:
        original = path.strip()
        new = normalize_query_path(original, root, prefix=query_type in _PREFIX_QUERY_TYPES)
        if query_type == "tests" and new == ".":
            new = ""  # the project root means every test mapping, as an empty path does
        changed = new != original or is_absolute_spelling(new)
        return new, ({original: new} if changed else {})
    return path, {}


def _rewrite_notes(rewrites: dict[str, str], root: str) -> str:
    lines = []
    for original, new in rewrites.items():
        if not original:
            continue
        if not new:
            lines.append(f"Note: read '{original}' as the whole project.")
        elif is_absolute_spelling(new):
            lines.append(
                f"Note: '{original}' is an absolute path outside this project's recorded root "
                f"({root or 'unknown'}); pass a path relative to the project root."
            )
        else:
            lines.append(f"Note: read '{original}' as '{new}' (the stored, repo-relative spelling).")
    return "\n".join(lines) + "\n\n" if lines else ""


async def _path_indexed(backend, project: str, path: str) -> bool | None:
    """True/False when the index says whether *path* is a file in it, None when it cannot tell.

    Reuses the `context` query, which answers "File not found in structure graph" for an
    unknown path, so an older backend needs no new query type.
    """
    try:
        result = await backend.query_structure(project, "context", {"path": path})
    except Exception:  # noqa: BLE001 -- a failed probe must not replace the real answer
        return None
    if isinstance(result, dict) and "error" in result:
        return False
    if isinstance(result, dict) and "path" in result:
        return True
    return None


def _not_indexed(project: str, path: str, what: str) -> str:
    return (
        f"Cannot answer {what} for {project}: not indexed.\n\n  ? {path}\n\n"
        "This path is not an indexed file (absent, or a directory, symbol or other non-file "
        "entry), so no import, test or symbol "
        "conclusion can be drawn about it -- an empty result would be misleading rather than "
        "reassuring. Check the spelling (repo-relative, e.g. src/pkg/mod.py) and pass a file "
        "path, or re-scan with "
        "ingest_project(path=..., force=True), then retry."
    )


def _name_may_be_left_out(data: dict) -> str:
    """For a *path* that is no file: it may be the name of a function, which the index would not know either."""
    left = (data.get("fill") or {}).get("left")
    if not left:
        return ""
    return (
        f" Menhir has not indexed all functions of this project yet: some are missing in {_folder_names(left)}. If "
        "this is the name of a function, search the code for it and ask for its file."
    )


def _probed_qualifier(neg: str, indexed: bool | None) -> str:
    """*neg* with the all-clear replaced when the index probe could not tell."""
    if indexed is None and neg == " (project fully indexed)":
        return (
            " — NOTE: could not check whether this path is indexed, so this is not evidence "
            "of absence."
        )
    return neg


def _empty_prefix(head: str, neg: str) -> str:
    """An empty prefix filter: the prefix is not in the index. Never "(project fully indexed)",
    which would read as proof that the directory does not exist (#683)."""
    qualifier = "" if neg == " (project fully indexed)" else neg
    return (
        f"{head}{qualifier}. The prefix is not in the index: it may not exist, may be excluded "
        "from scanning, or may be spelled differently (paths are repo-relative)."
    )


def _coverage_caveat(data: dict) -> str | None:
    """Incompleteness warning for a project whose index is truncated or unverified.

    Three states, not two. `known=False` means the project was scanned before coverage was
    recorded, so completeness is UNVERIFIED -- it must never be reported as complete. Every
    project scanned under the old rules is in exactly that state and is in fact truncated, so
    treating unknown as complete would turn this tool's output into a false all-clear.
    """
    cov = data.get("coverage") or {}
    if saving := _save_under_way(cov):
        return (
            f"STILL BEING SAVED: {saving}, so results below may be missing entries. A negative "
            "result here is not evidence of absence. If the count stops falling, run "
            "ingest_project(path=...) again: it continues where the save stopped."
        )
    if not cov.get("known"):
        return (
            "COVERAGE UNVERIFIED: this project was indexed before coverage tracking existed, "
            "so completeness is unknown and it is probably truncated. A negative result below "
            "is not evidence of absence. Re-scan with ingest_project(path=..., force=True)."
        )
    if not cov.get("partial_index"):
        return None
    indexed, eligible = cov.get("files_indexed"), cov.get("files_eligible")
    ratio = f" ({indexed}/{eligible} files indexed)" if indexed and eligible else ""
    return (
        f"INCOMPLETE: this project is only partially indexed{ratio}, so results below may be "
        "missing entries. A negative result here is not evidence of absence."
    )


def _negative_qualifier(coverage: dict | None) -> str:
    """Suffix appended to any 'nothing found' message so it never reads as proven absence.

    Completeness-sensitive queries (files, imports, tests, endpoints, symbols, cross-refs,
    dependencies, documents, affected tests) all
    answer from the same index. An empty result means "not in the index", which equals "does
    not exist" only when the index is known complete.
    """
    cov = coverage or {}
    if saving := _save_under_way(cov):
        return f" — NOTE: this project is still being saved ({saving}), so this is not evidence of absence."
    if not cov.get("known"):
        return (
            " — NOTE: index completeness is unverified for this project (scanned before "
            "coverage tracking), so this is not evidence of absence. Re-scan with "
            "ingest_project(force=True)."
        )
    if cov.get("partial_index"):
        return (
            f" — NOTE: this project is only partially indexed "
            f"({cov.get('files_indexed')}/{cov.get('files_eligible')} files), so this is not "
            "evidence of absence."
        )
    if gaps := _import_gaps(cov):
        return (
            " \u2014 NOTE: "
            f"{gaps}, so this is not evidence of absence. Search the code for the file's name."
        )
    return " (project fully indexed)"


def _with_incomplete_coverage(data: dict, incomplete: dict | None) -> dict:
    """Preserve result-specific details when the listing reports a partial save."""
    if not incomplete:
        return data
    return {**data, "coverage": {**(data.get("coverage") or {}), **incomplete}}


def _incomplete_warning(coverage: dict) -> str:
    """A nonempty result can omit matches too."""
    if saving := _save_under_way(coverage):
        return f"\n\nNOTE: {saving}. Results may be out of date. A missing match is not evidence of absence."
    if not coverage.get("partial_index"):
        return ""
    indexed, eligible = coverage.get("files_indexed"), coverage.get("files_eligible")
    ratio = f" ({indexed}/{eligible} files)" if indexed is not None and eligible is not None else ""
    return f"\n\nNOTE: This project is only partially indexed{ratio}. A missing match is not evidence of absence."


def _save_under_way(coverage: dict) -> str | None:
    """How far a folder-by-folder save has come, as a clause, or None when none is under way."""
    pending, total = coverage.get("folders_pending") or 0, coverage.get("folders_total") or 0
    if not pending:
        return None
    if coverage.get("first_scan"):
        return f"the functions and links of {pending} of {total} folders are not stored yet"
    return f"{pending} of {total} folders still show the previous scan"


def _unfollowed_imports(coverage: dict | None) -> str:
    """How many files import project code that no link shows, as a clause, or ""."""
    count = (coverage or {}).get("files_unfollowed_imports") or 0
    if not count:
        return ""
    files = "1 file imports" if count == 1 else f"{count} files import"
    return f"{files} project code in a way Menhir could not follow"


def _import_gaps(coverage: dict | None) -> str:
    """The unfollowed-import and unlinked-language clauses, joined when both apply."""
    cov = coverage or {}
    parts = [_unfollowed_imports(cov), str(cov.get("import_link_gap") or "")]
    return "; ".join(part for part in parts if part)


def _non_file_role_note(path: str, role: str) -> str:
    """What a path that is in the graph but is not a file is, as a clause."""
    if role == "directory":
        return (
            f"is a directory; list its files with query_type=files path={path.rstrip('/')}/ "
            "and pass those"
        )
    if role == "symbol":
        return f"is a symbol; pass its file {path.split('::', 1)[0]}"
    if role == "project":
        return "is the project root; pass changed files"
    article = "an" if role[:1].lower() in "aeiou" else "a"
    return f"is {article} {role}, not a file"


def _unindexed_path_line(path: str, role: str | None) -> str:
    """One `  ? path` line, saying what a non-file path is rather than only naming it."""
    if not role:
        return f"  ? {path}"
    shown = path.rstrip("/") if role == "directory" else path
    return f"  ? {shown} {_non_file_role_note(shown, role)}"


def _unindexed_refusal(data: dict, project: str, what: str) -> str | None:
    """Refusal text when the requested paths are not in the index at all, else None."""
    missing = data.get("unindexed_paths") or []
    if not missing:
        return None
    non_file = data.get("non_file_paths") or {}
    absent = [p for p in missing if p not in non_file]
    cov = data.get("coverage") or {}
    indexed, eligible = cov.get("files_indexed"), cov.get("files_eligible")
    ratio = f" Project index holds {indexed}/{eligible} eligible files." if indexed and eligible else ""
    paths = "\n".join(_unindexed_path_line(p, non_file.get(p)) for p in missing)
    if not non_file:
        return (
            f"Cannot answer {what} for {project}: not indexed.\n\n"
            + "\n".join(f"  ? {p}" for p in missing)
            + f"\n\nThese paths are absent from the structure graph, so no dependency, test, or "
            f"impact conclusion can be drawn about them -- an empty result would be misleading "
            f"rather than reassuring.{ratio}\n"
            "Re-scan with ingest_project(path=..., force=True), then retry."
        )
    if not absent:
        return (
            f"Cannot answer {what} for {project}: not indexed.\n\n"
            + paths
            + f"\n\nNo dependency, test, or impact conclusion can be drawn about the non-file "
            f"paths above -- an empty result would be misleading rather than reassuring.{ratio}"
        )
    return (
        f"Cannot answer {what} for {project}: not indexed.\n\n"
        + paths
        + f"\n\nPaths listed without a reason above are absent from the structure graph, so no "
        f"dependency, test, or impact conclusion can be drawn about them -- an empty result "
        f"would be misleading rather than reassuring.{ratio}\n"
        "Re-scan with ingest_project(path=..., force=True), then retry."
    )


#: Downstream files listed before the rest become a count. Every line costs the caller context,
#: and one file can reach over a thousand others through imports.
_DOWNSTREAM_SHOWN = 20


def _transitive_lines(files: list[str]) -> list[str]:
    if not files:
        return []
    hidden = len(files) - _DOWNSTREAM_SHOWN
    order = ", nearest first" if hidden > 0 else ""
    lines = [f"\nTransitively affected ({len(files)}{order}):"]
    lines.extend(f"  <<- {f}" for f in files[:_DOWNSTREAM_SHOWN])
    if hidden > 0:
        lines.append(f"  ... and {hidden} more. To follow a branch, query imports on a file above.")
    return lines


#: How to get the functions of a folder that has none in the index.
_ADD_FOLDER = "To add a folder, run ingest_project(path=..., function_folders=[...]) with every folder you want."

_FOLDERS_SHOWN = 10


def _chosen_folders(coverage: dict | None) -> str:
    """The folders whose functions are kept, or "" when all of them are or nobody chose."""
    folders = (coverage or {}).get("function_folders") or []
    if not folders or folders == ["."] or (coverage or {}).get("folders_without_functions") == []:
        return ""
    return _folder_names(folders)


def _folder_names(folders: list[str], what: str = "folders") -> str:
    hidden = len(folders) - _FOLDERS_SHOWN
    return ", ".join(folders[:_FOLDERS_SHOWN]) + (f" and {hidden} more {what}" if hidden > 0 else "")


def _still_to_fill(coverage: dict | None, fill: dict | None = None) -> str:
    """Which folders the background fill has left, or "" when it is done or will not run.

    Without *fill*, what the server says of it, only a fill that has begun is known to run.
    """
    coverage = coverage or {}
    left, stopped = coverage.get("folders_without_functions"), coverage.get("fill_stopped")
    if not left or not (fill["happens"] in ("next", "paused") if fill else coverage.get("filled_folders") or stopped):
        return ""
    names = _folder_names(["the top folder" if folder == "." else folder for folder in left])
    return (
        f"Menhir is still filling in functions, and some are missing in {names}. "
        + ("It has paused, because this computer is short of memory. " if stopped else "")
        + "To get a folder first, run ingest_project(path=..., function_folders=[...]) with it."
    )


#: What becomes of the part that a query asked for and that has no functions in the index yet.
_FILL_HAPPENS = {
    "next": "Menhir fills this in next, so ask again in a few minutes.",
    "paused": "Menhir fills this in first once this computer has enough free memory.",
    "later": "They are all listed once Menhir has filled in the whole project.",
    "uploaded": "This project was sent from another computer, with a limited number of functions: search the code.",
    "off": "To index it, run ingest_project(path=..., function_folders=[...]) with its folder, then ask again.",
}


def _fill_lines(fill: dict | None, what: str = "functions") -> list[str]:
    """Which of the files a query asked about have no functions in the index yet, and what happens now.

    *what* the answer would list if they had: without this line its absence reads as "there are none".
    """
    if not fill:
        return []
    lines = []
    if asked := fill["asked"]:
        lines.append(
            f"NOT INDEXED YET: the functions of {_folder_names(asked, 'paths')}. This is not evidence that "
            f"there are no {what}. {_FILL_HAPPENS[fill['happens']]}"
        )
    if users := fill["users"]:
        folders = sorted({path.rpartition("/")[0] or "the top folder" for path in users})
        lines.append(
            f"NOT INDEXED YET: the functions of {len(users)} directly affected {'files' if len(users) > 1 else 'file'} "
            f"in {_folder_names(folders)}, so calls from there are missing above." + (
                f" {_FILL_HAPPENS[fill['users_happens']]}" if not asked or fill["users_happens"] == "later" else ""
            )
        )
    return lines


def _gap_lines(data: dict) -> list[str]:
    """What the index of a fully scanned project still leaves out of a blast radius."""
    lines = []
    left_out = (data.get("coverage") or {}).get("files_symbols_truncated") or 0
    lines.extend(f"\n{line}" for line in _fill_lines(data.get("fill"), "callers"))
    if to_fill := _still_to_fill(data.get("coverage"), data.get("fill")):
        lines.append(f"\n{to_fill} Until then calls from there may not be listed. The file and test lists do include them.")
    elif folders := _chosen_folders(data.get("coverage")):
        lines.append(
            f"\nFunctions are kept only for {folders}, so calls from the other folders are not listed. The "
            f"file and test lists do include them. {_ADD_FOLDER}"
        )
    elif left_out:
        lines.append(
            f"\nFunctions in {left_out} files are missing or cut short (a symbol cap was reached), so "
            "calls from them may not be listed. The file and test lists do include those files."
        )
    gaps = _import_gaps(data.get("coverage"))
    if gaps and data["affected_tests"]:  # with no test found, that line says so
        lines.append(
            f"\n{gaps}, so files that use a changed file may be missing above. "
            "Search the code for its name."
        )
    return lines


#: Functions named in each group of uncertain callers before the rest become a count.
_UNCERTAIN_SHOWN = 10


def _uncertain_caller_lines(data: dict) -> list[str]:
    """Say which changed functions may have callers the index cannot name."""
    rows = data.get("uncertain_callers", [])
    if rows is None:
        return [
            "\nFunctions whose callers are not certain are not listed: this project was indexed before "
            "Menhir counted them. Re-scan with ingest_project(path=..., force=True)."
        ]
    repeated = {name for name, count in Counter(r["function"] for r in rows).items() if count > 1}

    def label(row: dict) -> str:
        name = f"{row['file']}::{row['function']}" if row["function"] in repeated else row["function"]
        return f"{name} ({row['uses']})" if row["uses"] else name

    def named(chosen: list[dict]) -> str:
        # Few uses first: a name used hundreds of times says little about one function.
        chosen = sorted(chosen, key=lambda r: r["uses"])
        names = ", ".join(map(label, chosen[:_UNCERTAIN_SHOWN]))
        hidden = len(chosen) - _UNCERTAIN_SHOWN
        return names + (f" and {hidden} more" if hidden > 0 else "")

    uncalled = [r for r in rows if r["uses"] and not r["has_caller"]]
    more_calls = [r for r in rows if r["uses"] and r["has_caller"]]
    unused = [r for r in rows if not r["uses"]]
    lines = []
    if uncalled or more_calls:
        lines.append("\nCallers not certain. Search for the name before you change or remove one of these:")
    if uncalled:
        lines.append(f"  No caller found (uses of the name): {named(uncalled)}")
    if more_calls:
        lines.append(f"  More callers possible (uses with no known caller): {named(more_calls)}")
    if unused:
        lines.append(
            "\nNo caller and no other use of the name found (unused, or reached by a framework or a name "
            f"built at run time): {named(unused)}"
        )
    return lines


def _format_theorem_impact(data: dict, project: str) -> str:
    subject = f"{project} / {data['target']}"
    gaps = ", ".join(data["gaps"])
    if data["status"] == "unavailable":
        return (
            f"Theorem impact unavailable for {subject} ({gaps}). "
            "Check the selector and published proof evidence before retrying."
        )
    qualifier = f"Partial ({gaps}). " if gaps else ""
    lines = [
        f"{qualifier}{data['count']} mapped dependents observed for {subject}, {data['direct']} direct.",
        f"{data['scope']}, {data['revision']}. References indicate possible impact, not breakage.",
    ]
    if gaps and not data["count"]:
        lines.append("Inconclusive. Missing evidence may hide callers.")
    for witness in data["witnesses"]:
        chain = [hop["key"] + ("" if hop["mapped"] else " [unmapped]") for hop in witness["path"]]
        lines.append(f"{witness['distance']} hop(s) · " + " uses ".join([*chain, data["target"]]))
    if data["omitted"]:
        lines.append(f"{data['omitted']} more dependents omitted from examples.")
    return "\n".join(lines)


def _format_blast_radius(data: dict, project: str) -> str:
    refusal = _unindexed_refusal(data, project, "blast radius")
    if refusal:
        raise McpToolRefusal(refusal, code="not_indexed")

    lines = [f"Blast radius for {project}:"]
    caveat = _coverage_caveat(data)
    if caveat:
        lines.append(f"\n{caveat}")

    _append_blast_impact(data, lines)
    _append_blast_affected_tests(data, lines)
    _append_blast_cross_project_and_callers(data, lines)
    _append_blast_memories_and_todos(data, lines)

    total = (
        len(data["changed"])
        + len(data["directly_affected"])
        + len(data["transitively_affected"])
    )
    lines.append(f"\nTotal impact: {total} files, {len(data['affected_tests'])} tests")
    return "\n".join(lines)


def _append_blast_impact(data: dict, lines: list[str]) -> None:
    lines.append(f"\nChanged files ({len(data['changed'])}):")
    for f in data["changed"]:
        lines.append(f"  * {f}")

    if data["directly_affected"]:
        lines.append(f"\nDirectly affected ({len(data['directly_affected'])}):")
        for f in data["directly_affected"]:
            lines.append(f"  <- {f}")

    lines.extend(_transitive_lines(data["transitively_affected"]))
    if data.get("depth_truncated"):
        lines.append(
            f"  DEPTH LIMIT: the import trace stopped at {data.get('max_depth')} hops and more "
            "importers exist beyond it, so this list (and the tests below) is incomplete."
        )


def _append_blast_affected_tests(data: dict, lines: list[str]) -> None:
    if data["affected_tests"]:
        lines.append(f"\nAffected tests ({len(data['affected_tests'])}):")
        for t in data["affected_tests"]:
            if t.get("via") == "changed":
                lines.append(f"  {t['test']} (changed)")
            else:
                how = "imports" if t.get("via") == "imports" else "covers"
                lines.append(f"  {t['test']} ({how} {t['covers']})")
    elif data.get("depth_truncated"):
        lines.append(
            "\nAffected tests: none found within the depth limit -- not evidence of absence."
        )
    else:
        # The blast-radius header already explains incomplete coverage.
        cov = data.get("coverage") or {}
        qualifier = "" if _incomplete_warning(cov) else _negative_qualifier(cov)
        lines.append("\nAffected tests: none found" + qualifier)


def _append_blast_cross_project_and_callers(data: dict, lines: list[str]) -> None:
    dependents = data.get("cross_project_dependents", [])
    if dependents:
        lines.append("\nCross-project impact (projects that depend on this one):")
        for d in dependents:
            lines.append(f"  <- {d['project']} via {d['mechanism']}")

    if data["cross_project_refs"]:
        lines.append("\nDepends on (not impacted by this change):")
        for r in data["cross_project_refs"]:
            lines.append(f"  -> {r['target']} via {r['mechanism']}")

    fn_callers = data.get("function_callers", [])
    if fn_callers:
        more = (
            " [first results only; more exist]" if data.get("function_callers_truncated") else ""
        )
        lines.append(f"\nFunction-level callers ({len(fn_callers)}){more}:")
        for fc in fn_callers:
            lines.append(
                f"  {fc['caller_file']}::{fc['caller']} → calls {fc['callee']}"
            )

    lines.extend(_uncertain_caller_lines(data))
    lines.extend(_gap_lines(data))


def _append_blast_memories_and_todos(data: dict, lines: list[str]) -> None:
    memories = data.get("related_memories", [])
    if memories:
        more = (
            " [most recent only; more exist -- use recall_memories with file_context]"
            if data.get("related_memories_truncated")
            else ""
        )
        lines.append(f"\nRelated memories ({len(memories)}){more}:")
        for m in memories:
            prov = f" [{m['anchor_source']}]" if m.get("anchor_source") else ""
            lines.append(
                f"  [{m['name']}] {m.get('preview', '')}{prov}  (via {m['linked_file']})"
            )

    todos = data.get("open_todos", [])
    if todos:
        lines.append(f"\nOpen TODOs at impacted files ({len(todos)}):")
        for t in todos:
            lines.append(
                f"  [{t.get('priority', 'normal')}] {t.get('content', '')}  "
                f"({t.get('file_path', '')}; todo {t.get('uuid', '')})"
            )


def _format_affected_tests(data: dict, *, neg: str = "") -> str:
    if not data["test_files"]:
        return _format_affected_tests_no_files(data, neg)
    return _format_affected_tests_selector(data)


def _format_affected_tests_no_files(data: dict, neg: str) -> str:
    lines = []
    cannot_determine = False

    missing = data.get("unindexed_paths") or []
    partial = (data.get("coverage") or {}).get("partial_index")
    if missing:
        cannot_determine = True
        which = (
            "the changed files are"
            if len(missing) >= len(data.get("changed_files") or missing)
            else f"{len(missing)} of the {len(data['changed_files'])} changed files are"
        )
        lines.append(
            f"Cannot determine the affected tests: {which} not in the structure graph."
        )
        non_file = data.get("non_file_paths") or {}
        lines.extend(_unindexed_path_line(p, non_file.get(p)) for p in missing)
        if [p for p in missing if p not in non_file]:
            lines.append(
                "\nAn empty test set here reflects a missing index, not untested code. "
                "Re-scan with ingest_project(path=..., force=True), then retry."
            )
        else:
            lines.append(
                "\nAn empty test set here reflects the non-file paths above, not untested code."
            )
    elif data.get("depth_truncated"):
        lines.append(
            f"No tests found within {data.get('max_depth')} import hops, and more importers "
            "exist beyond that limit -- not evidence that the change is untested."
        )
    elif partial:
        cannot_determine = True
        cov = data.get("coverage") or {}
        saving = _save_under_way(cov)
        state = (
            f"still being saved ({saving})" if saving
            else f"only partially indexed ({cov.get('files_indexed')}/{cov.get('files_eligible')} files)"
        )
        lines.append(
            f"Cannot determine the affected tests: this project is {state}, so test mappings may be missing."
        )
    else:
        lines.append(f"No specific tests found for the changed files.{neg}")
    if missing or data.get("depth_truncated"):
        if warning := _incomplete_warning(data.get("coverage") or {}):
            lines.append(warning)
    no_runner = data.get("no_runner_files") or []
    if data.get("test_commands") or not no_runner:
        lines.append("Recommendation: run full test suite.")
        lines.append("")
        lines.extend(f"  {c}" for c in str(data["test_command"]).splitlines())
    if no_runner:
        lines.append("\nNo test runner known for:")
        lines.extend(f"  {p}" for p in no_runner)
    if cannot_determine:
        raise McpToolRefusal("\n".join(lines), code="not_indexed")
    return "\n".join(lines)


def _format_affected_tests_selector(data: dict) -> str:
    lines = [f"Test selector for {len(data['changed_files'])} changed file(s):"]
    _append_selector_warnings(data, lines)

    lines.append(f"\nTests to run ({len(data['test_files'])}):")
    for t in data["test_files"]:
        lines.append(f"  {t}")

    _append_selector_fallbacks_and_commands(data, lines)
    return "\n".join(lines)


def _append_selector_warnings(data: dict, lines: list[str]) -> None:
    # A selector built from the indexed files only says nothing about the others (#683).
    missing = data.get("unindexed_paths") or []
    if missing:
        lines.append(
            "\nINCOMPLETE: these changed files are not in the structure graph, so the tests "
            "covering them are not in this list:"
        )
        non_file = data.get("non_file_paths") or {}
        lines.extend(_unindexed_path_line(p, non_file.get(p)) for p in missing)
    caveat = _coverage_caveat(data)
    if caveat:
        lines.append(f"\n{caveat} Run the full suite before relying on this list.")
    if gaps := _import_gaps(data.get("coverage")):
        lines.append(f"\n{gaps}, so tests may be missing from this list.")
    if data.get("depth_truncated"):
        lines.append(
            f"\nDEPTH LIMIT: the import trace stopped at {data.get('max_depth')} hops and more "
            "importers exist beyond it; tests for those files are missing from this list."
        )

    if data["affected_source_files"]:
        lines.append(
            f"\nAlso affected ({len(data['affected_source_files'])} downstream files):"
        )
        for f in data["affected_source_files"][:_DOWNSTREAM_SHOWN]:
            lines.append(f"  <- {f}")
        if len(data["affected_source_files"]) > _DOWNSTREAM_SHOWN:
            lines.append(f"  ... and {len(data['affected_source_files']) - _DOWNSTREAM_SHOWN} more")


def _append_selector_fallbacks_and_commands(data: dict, lines: list[str]) -> None:
    # #912: a stack with a changed file but no selected test still needs its full suite.
    fallbacks = data.get("suite_fallbacks") or []
    forced = [fb for fb in fallbacks if fb.get("reason") == "changed_test_not_selected"]
    unselected = [fb for fb in fallbacks if fb not in forced]
    for heading, entries in (
        ("No runnable test was selected in the stack of these changed files; run its full suite:",
         unselected),
        ("The selected tests do not run these changed test files; run the full suite of their "
         "stack:", forced),
    ):
        if entries:
            lines.append(f"\n{heading}")
        for fb in entries:
            root = fb.get("stack_root", ".")
            for path in fb.get("changed_files") or []:
                lines.append(f"  {path} (stack root: {root})")
    no_runner = data.get("no_runner_files") or []
    if no_runner:
        lines.append("\nNo test runner known for:")
        lines.extend(f"  {p}" for p in no_runner)

    commands = data.get("test_commands") or [data["test_command"]]
    lines.append("\nCommand:" if len(commands) == 1 else "\nCommands (one per stack root):")
    printed = str(data["test_command"]).splitlines() if data.get("test_command") else commands
    lines.extend(f"  {c}" for c in printed)


#: An empty symbol list from a capped file must not read as a file that defines nothing.
_SYMBOLS_LEFT_OUT = (
    "not indexed, because a symbol cap was reached, Menhir has not filled in this folder yet, or "
    "functions are kept only for other folders (ingest_project function_folders). Read the code for them."
)


def _format_symbols(data: dict, path: str, project: str, *, neg: str = "") -> str:
    symbols = data.get("symbols", [])
    truncated = data.get("truncated", False)
    scope = path if path else project
    not_yet = _fill_lines(data.get("fill"))
    if not symbols and not_yet:
        return f"Symbols in {scope}: {not_yet[0]}"
    if not symbols and truncated:
        return f"Symbols in {scope}: {_SYMBOLS_LEFT_OUT}"
    if not symbols:
        if path and not path.endswith("/") and (gap := symbol_read_gap(path)):
            return f"No symbols for {scope}: {gap}."
        return f"No symbols found for {scope}.{neg}"
    lines = [
        f"Symbols in {scope} ({len(symbols)})"
        + (" [TRUNCATED: some functions are not indexed]" if truncated else "")
        + ":"
    ]
    for s in symbols:
        parent = s.get("parent", "")
        prefix = f"  {parent}." if parent else "  "
        kind_tag = f" [{s['kind']}]" if s.get("kind") != "function" else ""
        dec = f" @{s['decorator']}" if s.get("decorator") else ""
        doc = f"  # {s['doc']}" if s.get("doc") else ""
        lines.append(
            f"{prefix}{s['sig']}{kind_tag}{dec}{doc}  (line {s.get('line', '?')})"
        )
    lines.extend(f"\n{line}" for line in not_yet)
    return "\n".join(lines)


def _format_context(data: dict) -> str:
    if "error" in data:
        # The one error context returns is "File not found in structure graph": a miss in the
        # index, so it keeps the stale banner and path notes like the other not_indexed answers.
        raise McpToolRefusal(str(data["error"]), code="not_indexed")
    lines = [f"Context for {data.get('path', '')}:"]
    summary = data.get("summary", "")
    if summary:
        lines.append(f"\nSummary: {summary}")
    symbols = data.get("symbols", [])
    truncated = data.get("truncated", False)
    lines.append(
        f"\nSymbols ({len(symbols)})" + (" [TRUNCATED]" if truncated else "") + ":"
    )
    if symbols:
        for s in symbols:
            parent = s.get("parent", "")
            prefix = f"  {parent}." if parent else "  "
            dec = f" @{s['decorator']}" if s.get("decorator") else ""
            doc = f"  # {s['doc']}" if s.get("doc") else ""
            lines.append(f"{prefix}{s['sig']}{dec}{doc}  (line {s.get('line', '?')})")
    else:
        if not_yet := _fill_lines(data.get("fill")):
            lines.append(f"  {not_yet[0]}")
        elif truncated:
            lines.append(f"  {_SYMBOLS_LEFT_OUT}")
        elif gap := symbol_read_gap(str(data.get("path", ""))):
            lines.append(f"  {gap}.")
        else:
            lines.append("  (none)")
    imports = data.get("imports", [])
    if imports:
        lines.append(f"\nImports ({len(imports)}):")
        for p in imports:
            lines.append(f"  → {p}")
    imported_by = data.get("imported_by", [])
    if imported_by:
        lines.append(f"\nImported by ({len(imported_by)}):")
        for p in imported_by:
            lines.append(f"  ← {p}")
    tested_by = data.get("tested_by", [])
    if tested_by:
        lines.append(f"\nTests ({len(tested_by)}):")
        for p in tested_by:
            lines.append(f"  ✓ {p}")
    return "\n".join(lines)


def _format_overview(data: dict) -> str:
    lines = [
        f"Project: {data['project']}",
        f"Stack: {data.get('stack', 'unknown')}",
        f"Description: {data.get('description', '')}",
        "",
        "Entities:",
    ]
    for role, count in sorted(data.get("entities", {}).items()):
        lines.append(f"  {role}: {count}")
    lines.append("")
    lines.append("Edges:")
    for rel, count in sorted(data.get("edges", {}).items()):
        lines.append(f"  {rel}: {count}")

    contained = data.get("contains_repos") or []
    if contained:
        lines.append("")
        lines.append(f"Contains repositories ({len(contained)}):")
        for c in contained:
            loc = f" at {c['rel_path']}" if c.get("rel_path") else ""
            lines.append(f"  {c['name']}{loc}")
        lines.append(
            "  (nested repos are scanned as their own projects; query them by name)"
        )

    _append_overview_coverage(lines, data.get("coverage") or {})
    return "\n".join(lines)


def _append_overview_coverage(lines: list[str], cov: dict) -> None:
    if cov.get("known") or _save_under_way(cov):
        lines.append("")
        lines.append("Coverage:")
        if cov.get("known"):
            lines.append(f"  discovered: {cov.get('files_discovered')}")
            lines.append(f"  eligible:   {cov.get('files_eligible')}")
            lines.append(f"  indexed:    {cov.get('files_indexed')}")
        if saving := _save_under_way(cov):
            lines.append(
                f"  STILL BEING SAVED — {saving}. Negative structural answers for this project "
                "are not evidence of absence."
            )
        elif cov.get("partial_index"):
            lines.append(
                "  PARTIAL — the cap dropped eligible files. Negative structural answers "
                "for this project are not evidence of absence."
            )
        else:
            lines.append("  complete (every eligible file indexed)")
        if to_fill := _still_to_fill(cov):
            lines.append(f"  functions: {to_fill}")
        elif folders := _chosen_folders(cov):
            lines.append(f"  functions: only those in {folders}. {_ADD_FOLDER}")


def _format_unknown_project(project: str, projects: list[dict]) -> str:
    lines = [
        f"Project '{project}' is not ingested in the structural graph.",
        "Run ingest_project with the repo's absolute path before relying on query_structure results.",
    ]
    known = [str(p.get("name", "")) for p in projects if p.get("name")]
    if known:
        sample = ", ".join(sorted(known)[:8])
        more = len(known) - min(len(known), 8)
        suffix = f", ... (+{more} more)" if more > 0 else ""
        lines.append(f"Known projects: {sample}{suffix}")
    lines.append("Example: ingest_project(path=\"/path/to/your-project\", name=\"your-project\")")
    return "\n".join(lines)
