"""Read queries behind the query_structure MCP tool.

Part of StructureGraphWriter; composed by menhir.infrastructure.structure_queries.
"""

from __future__ import annotations

from typing import Any

from menhir.domain.structure_paths import (
    INDEXED_FILE_ROLES,
    is_absolute_spelling,
    normalize_query_path,
    path_relative_to_root,
)
from menhir.infrastructure.structure_queries_core import (
    _command_for,
    _join_test_commands,
    _runner_by_extension,
    _set_properties,
    _suite_command,
)


def _absolute_prefix_spellings(raw: str) -> list[str]:
    """The filter as given plus its forward- and backward-slash spellings."""
    variants = [raw, raw.replace("\\", "/")]
    if not raw.startswith("/"):
        variants.append(raw.replace("/", "\\"))
    return list(dict.fromkeys(variants))


def _under_root_spellings(root: str, relative: str) -> list[str]:
    """*relative* joined to the recorded root, as an ingested document's path is stored."""
    joined = root.rstrip("/\\") + "/" + relative
    if root.startswith("/"):
        return [joined]
    forward = joined.replace("\\", "/")
    return [forward.replace("/", "\\"), forward]


class StructureReadMixin:
    """Read queries behind the query_structure MCP tool."""

    # ------------------------------------------------------------------
    # Read queries — used by query_structure MCP tool
    # ------------------------------------------------------------------

    def query_overview(self, project: str) -> dict[str, Any]:
        """Return a project summary with entity/edge counts by type."""
        # CF-73: the three independent reads become one. Each is a separate `CALL { ... }` so
        # the two aggregations cannot multiply each other's rows, and none imports a variable,
        # so there is no anchor whose absence would collapse the result.
        #
        # That last point is the trap worth naming: anchoring this on the project node would
        # turn an unknown project from "empty aggregates" into NO ROWS, and the method would
        # start raising or returning nothing where it used to return zeros. The description
        # branch is therefore OPTIONAL MATCH, and it is the only branch that touches the project
        # node at all. Pinned by `test_overview_of_an_unknown_project_is_empty_rather_than_an_error`.
        #
        # `get_project_coverage` and `query_contained_repos` stay as their own round trips.
        # Inlining their Cypher would take this to one call, but `get_project_coverage` has a
        # second caller (:1096) and both are public methods -- a copy here would be a second
        # definition of the same query, free to diverge silently from the canonical one. Five
        # round trips become three; the last two are a maintainability boundary, not an
        # oversight.
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_overview(project)

    def query_contained_repos(self, project: str) -> list[dict[str, str]]:
        """Nested repositories this project contains, via CONTAINS_REPO."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_contained_repos(project)

    def query_files(self, project: str, path_filter: str = "") -> list[dict[str, str]]:
        """List files in a project, optionally filtered by path prefix."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        if path_filter:
            path_filter = self._query_path(project, path_filter, prefix=True)
        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_files(project, path_filter)

    def query_documents(
        self, project: str, path_filter: str = "", document_type: str | None = None
    ) -> list[dict[str, str]]:
        """List document entities for a project: scanned documents too, not only ingested ones.

        Args:
            project: Project name.
            path_filter: Optional path prefix filter.
            document_type: Optional document_type filter (generic, wiki_article, reference_article).
        """
        params: dict[str, Any] = {"p": project}
        conditions: list[str] = []

        if path_filter:
            prefixes = self._document_prefixes(project, path_filter)
            if prefixes:
                # $prefix is the first spelling; a test on main pins that parameter.
                conditions.append(
                    "(n.structure_path STARTS WITH $prefix"
                    " OR any(p IN $prefixes WHERE n.structure_path STARTS WITH p))"
                )
                params["prefix"], params["prefixes"] = prefixes[0], prefixes

        if document_type:
            conditions.append("n.document_type = $doc_type")
            params["doc_type"] = document_type

        where_clause = " AND ".join(conditions) if conditions else "1=1"

        rows = self.neo4j.execute(
            f"""
            MATCH (n:Entity {{structure_project: $p, structure_role: 'document'}})
            WHERE {where_clause}
            RETURN n.name AS name, n.structure_path AS path,
                   n.content AS description, n.root_path AS root_path,
                   n.document_type AS doc_type, n.source AS source
            ORDER BY n.name
            """,
            params,
        )
        return [
            {
                "name": str(r["name"]),
                "path": str(r["path"]),
                **_set_properties(r, ("description", "root_path", "doc_type", "source")),
            }
            for r in rows
        ]

    def _document_prefixes(self, project: str, path_filter: str) -> list[str]:
        """Prefix spellings a document path filter can be stored under.

        Scanned documents are stored repo-relative, ingested ones under the absolute path
        `write_document` was handed. So a filter under the project root, relative or absolute,
        becomes its repo-relative form plus that form joined to the recorded root. An absolute
        filter also keeps its own spellings, and a `doc:` one is only itself. The root itself
        (any spelling), "." and "./" mean the whole project and add no path condition.
        """
        raw = path_filter.strip()
        if not raw:
            return []
        # One leading backslash is a repo-relative slip (`\.agent`); two name a network share.
        network_share = raw.startswith("\\\\")
        absolute = network_share or (is_absolute_spelling(raw) and not raw.startswith("\\"))
        if not absolute:
            normalized = normalize_query_path(raw, prefix=True)
            if not normalized:
                return []
            if normalized.startswith("doc:"):
                return [normalized]
            root = self.get_project_root_path(project) or ""
            return [normalized, *(_under_root_spellings(root, normalized) if root else [])]
        root = self.get_project_root_path(project) or ""
        if root and normalize_query_path(raw, root, prefix=True) == "":
            return []
        prefixes = _absolute_prefix_spellings(raw)
        if root and path_relative_to_root(raw, root) is not None:
            relative = normalize_query_path(raw, root, prefix=True)
            if relative:
                prefixes.insert(0, relative)
                prefixes.extend(_under_root_spellings(root, relative))
        return list(dict.fromkeys(prefixes))

    def query_imports(self, project: str, file_path: str) -> dict[str, list[str]]:
        """Return what a file imports and what imports it."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        file_path = self._query_path(project, file_path)
        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_imports(project, file_path)

    def query_tests(self, project: str, file_path: str = "") -> list[dict[str, str]]:
        """Return test→source mappings, optionally filtered to a source file."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        if file_path:
            file_path = self._query_path(project, file_path)
            if file_path == ".":
                file_path = ""  # the project root means every mapping
        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_tests(project, file_path)

    def query_endpoints(self, project: str) -> list[dict[str, str]]:
        """Return all endpoints exposed by a project."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_endpoints(project)

    def query_dependencies(self, project: str) -> list[str]:
        """Return external dependency names for a project."""
        rows = self.neo4j.execute(
            """
            MATCH (n:Entity {structure_project: $p, structure_role: 'dependency'})
            RETURN n.name AS name ORDER BY name
            """,
            {"p": project},
        )
        return [str(r["name"]) for r in rows]

    def query_cross_refs(self, project: str) -> list[dict[str, str]]:
        """Return cross-project CALLS edges from a project."""
        rows = self.neo4j.execute(
            """
            MATCH (a:Entity {structure_project: $p, structure_role: 'project'})-[r:CALLS]->(b:Entity)
            RETURN b.name AS target, r.mechanism AS mechanism, r.evidence AS evidence
            ORDER BY b.name
            """,
            {"p": project},
        )
        return [
            {
                "target": str(r["target"]),
                "mechanism": str(r.get("mechanism", "")),
                "evidence": str(r.get("evidence", "")),
            }
            for r in rows
        ]

    def query_blast_radius(
        self,
        project: str,
        file_paths: list[str],
        max_depth: int = 5,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        """Trace transitive reverse-imports from changed files + map to affected tests.

        Returns {
            "changed": [...],
            "directly_affected": [...],
            "transitively_affected": [...],
            "affected_tests": [...],
            "cross_project_refs": [...],
        }
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        # #679: every sub-query below matches the stored spelling. Normalizing here, once,
        # keeps changed_set, all_impacted, the caller query and the coverage check in step.
        file_paths = self._query_paths(project, list(file_paths))
        if any(".lean::" in path for path in file_paths):
            from menhir.infrastructure.lean_impact import lean_impact
            from menhir.infrastructure.neo4j import Neo4jRepository

            store = self.neo4j
            return lean_impact(store if isinstance(store, Neo4jRepository) else None, project, file_paths)
        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_blast_radius(
            project, file_paths, max_depth=max_depth, namespace=namespace
        )

    def query_affected_tests(
        self, project: str, file_paths: list[str] | None = None, max_depth: int = 5
    ) -> dict[str, Any]:
        """Given changed files, return the minimal test set and the commands that run it.

        A stack that has a changed file but no selected test runs its own full suite
        (`suite_fallbacks`), so a second stack never hides behind the first (#912). A changed
        test file no selected test covers runs its stack's suite over that stack's narrower
        command (F10), and a selected test with no known runner is reported (F16). An unindexed
        path adds no stack of its own (F11), and an empty answer falls back to the project's
        suites (F12).

        Returns {
            "changed_files": [...],
            "test_files": [...],
            "test_command": "pytest ...",
            "test_commands": [...],
            "suite_fallbacks": [...],
            "no_runner_files": [...],
        }
        """
        if not file_paths:
            # Nothing named: the whole project's suites, one per stack root the scan found.
            suites = self._suite_commands(self._project_stamps(project))
            return {
                "changed_files": [],
                "test_files": [],
                "test_command": _join_test_commands(suites) if suites else "pytest",
                "test_commands": suites,
                "suite_fallbacks": [],
                "no_runner_files": [],
            }

        # Get the full blast radius first
        if any(".lean::" in path for path in file_paths):
            raise ValueError("Use file paths for affected_tests or blast_radius for a theorem")
        radius = self.query_blast_radius(project, file_paths, max_depth=max_depth)
        file_paths = radius["changed"]  # the stored spellings it actually matched (#679)

        # Collect unique test files
        test_files = sorted({t["test"] for t in radius["affected_tests"]})

        # #681: one command per (stack root, runner), run from that root. F16: a selected test
        # whose stack has no runner cannot be run at all, so it is reported instead of dropped.
        selected, runnerless = self._selected_commands(project, test_files)

        # #912/F11: a stack with a changed file but no emitted command runs its own suite; an
        # unindexed path adds none (F11), and `.` stands for the project's own suites (F12).
        indexed = self._path_stamps(project, file_paths)
        project_stacks = self._project_stamps(project)
        changed_stacks, no_runner_files = self._changed_stacks(
            project,
            file_paths,
            ignore_documents=bool(selected),
            indexed=indexed,
            project_stacks=project_stacks,
        )
        no_runner_files = sorted(set(no_runner_files) | set(runnerless))

        # F10: a changed test file no selected test covers runs its stack's suite instead of
        # being dropped. With no selected command there is no narrower one to replace: every
        # such stack already falls back through `changed_stacks`.
        forced: dict[tuple[str, str], list[str]] = {}
        if selected:
            forced = self._unselected_test_fallbacks(project, indexed, test_files, max_depth)
        commands, fallback_commands, fallbacks = self._suite_fallbacks(
            selected, changed_stacks, forced
        )
        test_commands, test_cmd = self._emitted_commands(
            commands, fallback_commands, fallbacks, project_stacks
        )
        # `.` stands for the project's own suites here, not an unindexed file.
        unindexed_paths = [
            p for p in radius.get("unindexed_paths", []) if p != "."
        ]
        non_file_paths = {
            path: role
            for path, role in (radius.get("non_file_paths") or {}).items()
            if path != "."
        }

        return {
            "changed_files": file_paths,
            # Nearest first, as the traversal returned them: the formatter shows only the start.
            "affected_source_files": list(dict.fromkeys(
                [*sorted(radius["directly_affected"]), *radius["transitively_affected"]]
            )),
            "test_files": test_files,
            "test_command": test_cmd,
            "test_commands": test_commands,
            # Carried through from the blast-radius traversal: an empty test set is only
            # meaningful when the inputs were indexed and the project index is complete.
            "unindexed_paths": unindexed_paths,
            "non_file_paths": non_file_paths,
            "coverage": radius.get("coverage", {}),
            "max_depth": max_depth,
            "depth_truncated": radius.get("depth_truncated", False),
            "suite_fallbacks": fallbacks,
            "no_runner_files": sorted(no_runner_files),
        }

    def _test_groups(self, project: str, test_files: list[str]) -> dict[tuple[str, str], list[str]]:
        """*test_files* grouped by the (stack root, runner) whose command runs them.

        A directory selection (a `conftest.py`) carries no stamp of its own: it takes the
        stamp of the conftest that selected it, so it runs from the same root as its siblings.
        """
        if not test_files:
            return {}
        source = {
            t: (f"{t}conftest.py" if t != "./" else "conftest.py") if t.endswith("/") else t
            for t in test_files
        }
        stamped = self._stamps(project, list(source.values()))
        groups: dict[tuple[str, str], list[str]] = {}
        for test in test_files:
            root, runner = stamped.get(source[test]) or (".", _runner_by_extension(test))
            if runner:
                groups.setdefault((root, runner), []).append(test)
        return groups

    def _path_stamps(self, project: str, paths: list[str]) -> dict[str, tuple[str, str, str]]:
        """(stack root, runner, role) the scan stamped on each indexed file in *paths*."""
        if not paths:
            return {}
        rows = self.neo4j.execute(
            """
            UNWIND $paths AS tp
            MATCH (t:Entity {structure_project: $p, structure_path: tp})
            WHERE t.structure_role IN $roles
            RETURN t.structure_path AS path,
                   t.structure_stack_root AS stack_root,
                   t.structure_test_runner AS runner,
                   t.structure_role AS role
            """,
            {
                "p": project,
                "paths": sorted(set(paths)),
                "roles": sorted(INDEXED_FILE_ROLES),
            },
        )
        return {
            str(r["path"]): (
                str(r.get("stack_root") or "."),
                str(r.get("runner") or ""),
                str(r.get("role") or ""),
            )
            for r in rows
            if r.get("path")
        }

    def _changed_stacks(
        self,
        project: str,
        file_paths: list[str],
        *,
        ignore_documents: bool,
        indexed: dict[str, tuple[str, str, str]] | None = None,
        project_stacks: set[tuple[str, str]] | None = None,
    ) -> tuple[dict[tuple[str, str], list[str]], list[str]]:
        """Changed files per (stack root, runner), plus the changed files with no known runner.

        A stamped file runs under its stamp; an empty runner means nothing can be run for it. A
        document is not evidence that its stack needs a suite when a test was selected: a README
        takes the nearest stamp. *indexed* is the `_path_stamps` answer and *project_stacks* the
        `_project_stamps` answer when the caller already read them.
        """
        if indexed is None:
            indexed = self._path_stamps(project, file_paths)
        if project_stacks is None:
            project_stacks = self._project_stamps(project)
        old_graph = not project_stacks
        stacks: dict[tuple[str, str], list[str]] = {}
        no_runner: list[str] = []
        for path, stamp in StructureReadMixin._changed_entries(
            file_paths, indexed, ignore_documents
        ):
            targets = self._changed_targets(path, stamp, project_stacks, old_graph)
            if targets is None:
                continue
            if not targets:
                no_runner.append(path)
                continue
            for stack in targets:
                stacks.setdefault(stack, []).append(path)
        return stacks, no_runner

    @staticmethod
    def _changed_entries(
        file_paths: list[str],
        indexed: dict[str, tuple[str, str, str]],
        ignore_documents: bool,
    ) -> list[tuple[str, tuple[str, str, str] | None]]:
        """Each changed path with its stamp, minus documents a selected test makes moot."""
        entries: list[tuple[str, tuple[str, str, str] | None]] = []
        for path in sorted(set(file_paths)):
            stamp = indexed.get(path)
            if ignore_documents and stamp and stamp[2] == "document":
                continue
            entries.append((path, stamp))
        return entries

    def _changed_targets(
        self,
        path: str,
        stamp: tuple[str, str, str] | None,
        project_stacks: set[tuple[str, str]],
        old_graph: bool,
    ) -> list[tuple[str, str]] | None:
        """The stacks a changed path runs under, or None when it adds none of its own.

        F12: the project's own node `.` stands for every suite the scan stamped. F11: an
        unindexed path is already reported in `unindexed_paths`, so it gets no stack of its own;
        only an old graph -- no stamps anywhere -- falls back by extension for it (#912), and
        its `.` means `pytest`, as when no path is named.
        """
        if path == ".":
            return sorted(project_stacks) or [(".", "pytest")]
        if stamp is None and not old_graph:
            return None
        stack = StructureReadMixin._changed_stack(path, stamp)
        return [stack] if stack[1] else []

    @staticmethod
    def _changed_stack(path: str, stamp: tuple[str, str, str] | None) -> tuple[str, str]:
        """The (stack root, runner) a changed file runs under; unstamped ones fall back by name."""
        if stamp and stamp[1]:
            return (stamp[0], stamp[1])
        return (".", _runner_by_extension(path))

    def _selected_commands(
        self, project: str, test_files: list[str]
    ) -> tuple[dict[tuple[str, str], str], list[str]]:
        """The command each stack runs for *test_files*, and the tests no runner can execute.

        A selected test whose stack has no runner at all (an unstamped `.ts`, or a stamp with an
        empty runner) would otherwise be listed under `test_files` with nothing running it, so it
        is returned for `no_runner_files` (F16).
        """
        groups = self._test_groups(project, test_files)
        commands: dict[tuple[str, str], str] = {}
        grouped: set[str] = set()
        for (root, runner), tests in sorted(groups.items()):
            grouped.update(tests)
            command = _command_for(root, runner, tests)
            if command:
                commands[(root, runner)] = command
        return commands, [test for test in test_files if test not in grouped]

    def _unselected_test_fallbacks(
        self,
        project: str,
        indexed: dict[str, tuple[str, str, str]],
        test_files: list[str],
        max_depth: int,
    ) -> dict[tuple[str, str], list[str]]:
        """F10: stacks forced to their suite by a changed test file no selected test covers.

        A changed test-role file the selection does not run (`web/__tests__/foo.ts` is no
        test-file selection) is dropped when its stack has another selected test. Its own blast
        radius decides: only when nothing is affected by it does its stack run the whole suite.
        """
        forced: dict[tuple[str, str], list[str]] = {}
        for path, stamp in sorted(indexed.items()):
            if stamp[2] != "test" or self._selection_covers(path, test_files):
                continue
            stack = self._changed_stack(path, stamp)
            if not stack[1]:
                continue
            radius = self.query_blast_radius(project, [path], max_depth=max_depth)
            if radius["affected_tests"]:
                continue
            forced.setdefault(stack, []).append(path)
        return forced

    @staticmethod
    def _selection_covers(path: str, test_files: list[str]) -> bool:
        """Whether a selected entry runs *path*: itself, a directory above it, or the whole repo."""
        for entry in test_files:
            if entry == "./" or entry == path:
                return True
            if entry.endswith("/") and path.startswith(entry):
                return True
        return False

    @staticmethod
    def _suite_fallbacks(
        selected: dict[tuple[str, str], str],
        changed_stacks: dict[tuple[str, str], list[str]],
        forced: dict[tuple[str, str], list[str]],
    ) -> tuple[list[str], list[str], list[dict[str, Any]]]:
        """Selected commands kept, suite commands to add, and their `suite_fallbacks` entries.

        A stack a changed test file forced (F10) loses its narrower selected command: the suite
        it now runs covers that file too, and its entry names only the files that forced it.
        Every other stack keeps the command it selected.
        """
        suites: dict[tuple[str, str], list[str]] = {}
        for stack, paths in changed_stacks.items():
            if stack not in selected:
                suites.setdefault(stack, []).extend(paths)
        for stack, paths in forced.items():
            suites.setdefault(stack, []).extend(paths)
        commands = [
            command for stack, command in sorted(selected.items()) if stack not in forced
        ]
        fallback_commands: list[str] = []
        fallbacks: list[dict[str, Any]] = []
        for (root, runner), paths in sorted(suites.items()):
            command = _suite_command(root, runner)
            fallback_commands.append(command)
            fallbacks.append(
                {
                    "stack_root": root,
                    "runner": runner,
                    "command": command,
                    "changed_files": sorted(set(paths)),
                    "reason": (
                        "changed_test_not_selected"
                        if (root, runner) in selected
                        else "no_test_in_stack"
                    ),
                }
            )
        return commands, fallback_commands, fallbacks

    def _emitted_commands(
        self,
        commands: list[str],
        fallback_commands: list[str],
        fallbacks: list[dict[str, Any]],
        project_stacks: set[tuple[str, str]],
    ) -> tuple[list[str], str]:
        """The commands to return and their joined block.

        F12: nothing emitted at all -- no selected test and no stack fallback -- means the
        project's own suites are the narrowest true answer. An old graph, with no stamps
        anywhere, has no suite to offer and names the files it cannot run instead.
        """
        note = "  # no specific tests found — run full suite"
        emitted = list(commands) + list(fallback_commands)
        notes = [""] * len(commands)
        for entry in fallbacks:
            if entry["reason"] == "changed_test_not_selected":
                notes.append("  # a changed test file was not selected — run full suite")
            elif commands:
                notes.append("  # no tests selected in this stack — run full suite")
            else:
                notes.append(note)
        if not emitted and project_stacks:
            emitted = self._suite_commands(project_stacks)
            notes = [note] * len(emitted)
        if not emitted:
            return [], "# no test runner known for the changed files"
        return emitted, _join_test_commands(emitted, notes)

    def _stamps(self, project: str, paths: list[str]) -> dict[str, tuple[str, str]]:
        """(stack root, runner) the scan stamped on each of *paths*; unstamped paths are absent."""
        return {
            path: (root, runner)
            for path, (root, runner, _role) in self._path_stamps(project, paths).items()
            if runner
        }

    def _project_stamps(self, project: str) -> set[tuple[str, str]]:
        rows = self.neo4j.execute(
            """
            MATCH (t:Entity {structure_project: $p})
            WHERE coalesce(t.structure_test_runner, '') <> ''
            RETURN DISTINCT t.structure_stack_root AS stack_root,
                   t.structure_test_runner AS runner
            """,
            {"p": project},
        )
        return {(str(r.get("stack_root") or "."), str(r["runner"])) for r in rows if r.get("runner")}

    @staticmethod
    def _suite_commands(pairs: set[tuple[str, str]]) -> list[str]:
        return [_suite_command(root, runner) for root, runner in sorted(pairs)]

    def _test_commands(self, project: str, test_files: list[str]) -> list[str]:
        """Commands that run *test_files*, grouped by the stack root and runner the scan stamped.

        A directory selection (from a `conftest.py`) carries no stamp of its own; it takes the
        stamp of the conftest that selected it, so it runs from the same root as its siblings.
        """
        groups = self._test_groups(project, test_files)
        return [
            _command_for(root, runner, tests)
            for (root, runner), tests in sorted(groups.items())
        ]

    def resolve_structural_neighbors(self, project: str, file_path: str) -> list[str]:
        """Return the file's UUID plus UUIDs of its imports, importers, and testers."""
        result = self.resolve_structural_neighbors_bulk([project], file_path)
        return result[1] if result else []

    def resolve_structural_neighbors_bulk(
        self, projects: list[str], file_path: str
    ) -> tuple[str, list[str]] | None:
        """Return neighbors only if the reference identifies one file across the supplied projects."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        matches = (self._backend or build_graph_backend(self.neo4j)).resolve_structural_entities(
            projects, [file_path], limit=None
        )
        if len(matches) != 1:
            return None
        file = matches[0]
        rows = self.neo4j.execute(
            """
            MATCH (f:Entity {uuid: $uuid, structure_project: $project, structure_path: $path})
            // CF-224: neighbors supply recall candidates, so every branch stays in the project.
            OPTIONAL MATCH (f)-[:IMPORTS]->(imp:Entity {structure_project: $project})
            WHERE imp.structure_project_id = f.structure_project_id
               OR (imp.structure_project_id IS NULL AND f.structure_project_id IS NULL)
            OPTIONAL MATCH (importer:Entity {structure_project: $project})-[:IMPORTS]->(f)
            WHERE importer.structure_project_id = f.structure_project_id
               OR (importer.structure_project_id IS NULL AND f.structure_project_id IS NULL)
            OPTIONAL MATCH (tester:Entity {structure_project: $project})-[:TESTS]->(f)
            WHERE tester.structure_project_id = f.structure_project_id
               OR (tester.structure_project_id IS NULL AND f.structure_project_id IS NULL)
            RETURN f.uuid AS file_uuid,
                   collect(DISTINCT imp.uuid) AS import_uuids,
                   collect(DISTINCT importer.uuid) AS importer_uuids,
                   collect(DISTINCT tester.uuid) AS tester_uuids
            """,
            file,
        )
        if not rows:
            return None
        row = rows[0]
        file_uuid = row.get("file_uuid")
        if not file_uuid:
            return None

        uuids: set[str] = {str(file_uuid)}
        for key in ("import_uuids", "importer_uuids", "tester_uuids"):
            for uuid in row.get(key) or []:
                if uuid:
                    uuids.add(str(uuid))
        return file["project"], sorted(uuids)

    def query_linked_memories(
        self,
        project: str,
        file_paths: list[str],
        limit: int = 10,
        *,
        namespace: str | None = None,
    ) -> list[dict[str, str]]:
        """Find semantic memories anchored to the given structural file paths.

        The result is restricted to the given namespace when one is supplied, and
        unfiltered when it is None.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_linked_memories(
            project, file_paths, limit=limit, namespace=namespace
        )

    def list_projects(self) -> list[dict[str, str]]:
        """Return all ingested project entities."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).list_structure_projects()

    def list_orphan_structure_projects(self) -> list[dict[str, Any]]:
        """Return structure_project values that have entities but no project entity."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).list_orphan_structure_projects()

    def query_symbols(self, project: str, path: str = "") -> dict[str, Any]:
        """Return symbols for a file (exact path), directory prefix (trailing /), or whole project."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        if path:
            path = self._query_path(project, path, prefix=True)
        return (self._backend or build_graph_backend(self.neo4j)).query_symbols(project, path)

    def query_context(self, project: str, path: str = "") -> dict[str, Any]:
        """Return full context for a single file: summary, symbols, imports, imported_by, tested_by."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        if not path:
            raise ValueError("path is required for context query")
        path = self._query_path(project, path)
        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_context(project, path)
