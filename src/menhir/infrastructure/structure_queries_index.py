"""Document writes, coverage/path queries, beacon guards, indexed-binding refresh, and file mtimes.

Part of StructureGraphWriter; composed by menhir.infrastructure.structure_queries.
"""

from __future__ import annotations

from datetime import (
    datetime,
    timezone,
)
from pathlib import Path
from typing import Any

from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.domain.structure_paths import (
    is_absolute_spelling,
    normalize_query_path,
    normalize_query_paths,
)
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.project_identity_binding import (
    REMOTE_HOST_PREFIX,
    nested_links_wrong,
    resolve_nested_repos,
)
from menhir.infrastructure.structure_write_fence import (
    IdentityClaim,
    StaleStructureScan,
    StructureNameOwned,
    _name_owner_message,
    _STRUCTURE_NAME_OWNERSHIP_CYPHER,
    _STRUCTURE_OBSERVATION_ORDER_CYPHER,
    _STRUCTURE_PUBLICATION_GUARD_CYPHER,
    raise_if_stale_observation,
    raise_if_structure_renamed,
    WriteAttribution,
    record_cypher_for,
    structure_name_owners,
    writers_holding_identities,
)


def _resolved(path: str) -> str:
    """A recorded root spelled comparably; an unresolvable spelling compares as itself."""
    if not path:
        return ""
    try:
        return str(Path(path).resolve())
    except (OSError, RuntimeError, ValueError):
        return path


class IndexMixin:
    """Document writes, coverage/path queries, beacon guards, indexed-binding refresh, and file mtimes."""

    def write_document(
        self,
        file_path: str,
        content: str,
        *,
        project: str,
        structure_path: str,
        structure_project_id: str,
        session_id: str,
        user_id: str,
        document_type: str = "generic",
        claim: IdentityClaim | None = None,
    ) -> None:
        """MERGE a single document Entity node (structure_role='document').

        Args:
            file_path: Absolute path to the file (stored as root_path).
            content: File content excerpt (truncated to 2000 chars by caller).
            project: structure_project label (project name or parent dir).
            structure_path: Logical path for MERGE key (e.g. relative path or 'doc:<name>').
            structure_project_id: Settled durable identity stamped on the document.
            session_id: Session context.
            user_id: User context.
            document_type: Type of document (generic, wiki_article, reference_article).
                Used for filtering documents in recall/queries.
        """
        if not structure_project_id:
            raise ValueError(
                f"Refusing to write document structure for {project!r} with no "
                "structure_project_id."
            )
        content = ensure_scrubbed(content)
        now = datetime.now(timezone.utc).isoformat()
        name = Path(file_path).name
        self._merge_entity(
            structure_project=project,
            structure_project_id=structure_project_id,
            structure_path=structure_path,
            structure_role="document",
            name=name,
            content=content,
            session_id=session_id,
            user_id=user_id,
            now=now,
            extra={
                "root_path": file_path,
                "source": "document-ingest",
                "document_type": document_type,
            },
            **({"claim": claim} if dialect_for(self.neo4j).native else {}),
        )

    def get_project_coverage(self, project_name: str) -> dict[str, Any]:
        """Index-coverage state for a project, used to qualify negative answers.

        A structural query that finds nothing has two very different meanings: the thing
        genuinely has no dependents, or it was never indexed. Callers need this to tell them
        apart -- reporting absence as fact is how a truncated index produces a false all-clear.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().get_project_coverage(project_name)

    def which_paths_indexed(self, project: str, file_paths: list[str]) -> set[str]:
        """Subset of *file_paths* that exist as indexed entities for *project*, matched EXACTLY.

        Callers pass the spellings their traversal used (normalized by
        `domain.structure_paths`). Normalizing again here, differently, is what let
        `/src/a.py` count as indexed while the traversal matched nothing (#679).
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().which_paths_indexed(project, file_paths)

    def get_scan_fingerprint(
        self, project_name: str, *, project_id: str | None = None
    ) -> str | None:
        """Read stored fingerprint for a project entity."""
        rows = self.neo4j.execute(
            """
            MATCH (n:Entity {structure_project: $name, structure_role: 'project'})
            WHERE $project_id IS NULL OR n.structure_project_id = $project_id
            RETURN n.scan_fingerprint AS fp
            """,
            {"name": project_name, "project_id": project_id},
        )
        if rows and rows[0].get("fp"):
            return str(rows[0]["fp"])
        return None

    def get_scan_narrative_marker(self, project_name: str, *, project_id: str) -> str | None:
        """Which summary the last scan with a caller was to save, see `narrative_marker`."""
        rows = self.neo4j.execute(
            """
            MATCH (n:Entity {structure_project: $name, structure_role: 'project'})
            WHERE n.structure_project_id = $project_id
            RETURN n.scan_narrative_marker AS marker
            """,
            {"name": project_name, "project_id": project_id},
        )
        return rows[0].get("marker") if rows else None

    def nested_links_wrong(
        self, project_name: str, root_path: str, rel_paths: list[str], host: str
    ) -> bool:
        """True when this umbrella's stored CONTAINS_REPO links disagree with current bindings."""
        store = self.neo4j
        targets = resolve_nested_repos(store, root_path, rel_paths, host=host)
        return nested_links_wrong(store, project_name, targets)

    def _query_path(self, project: str, path: str, *, prefix: bool = False) -> str:
        """Caller spelling -> stored `structure_path` spelling (#679). Reads root_path only
        for an absolute spelling, so relative queries cost no extra round trip."""
        root = self.get_project_root_path(project) if is_absolute_spelling(path) else None
        return normalize_query_path(path, root or "", prefix=prefix)

    def _query_paths(self, project: str, paths: list[str]) -> list[str]:
        root = (
            self.get_project_root_path(project)
            if any(is_absolute_spelling(p) for p in paths)
            else None
        )
        return normalize_query_paths(list(paths), root or "")[0]

    def get_project_root_path(self, project_name: str) -> str | None:
        """Read the directory a project was last scanned from, or None if unknown.

        CF-257 phase 0. This is the only witness that a project has already been claimed by a
        directory, and it is what catches a FORK -- an independent clone passes every git check,
        so filesystem shape alone cannot refuse it.

        Returns None both for "no such project" and for a project entity that exists only as the
        MERGE target of a cross-project reference (measured: 2 of 63 carry no root_path). Neither
        is a claim, so neither should refuse a scan.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).get_project_root_path(project_name)

    def get_beacon_evidence_guard(
        self, project_name: str, root_path: str | None = None
    ) -> dict[str, Any]:
        """Return the project facts and writer revision that fence one evidence read.

        Every production structure writer registers on ``ProjectIdentity.active_writers`` and
        stamps ``last_structure_writer_id`` when it releases. Reading this row before and after
        Beacon's independent graph queries therefore detects a writer active at either boundary
        or one that completed entirely between them.

        Two checkouts or forks can share one display name, so the name alone never picks a row:
        with *root_path* the identity whose recorded root is that directory is matched exactly;
        several matches (or several rows and no *root_path*) are reported as ``ambiguous``. When
        no row matches the root, the first row is returned so the caller's root check refuses
        with the indexed root named.
        """
        rows = self.neo4j.execute(
            """
            MATCH (n:Entity {structure_project: $name, structure_role: 'project'})
            OPTIONAL MATCH (p:ProjectIdentity {project_id: n.structure_project_id})
            RETURN n.root_path AS root_path,
                   n.scan_fingerprint AS scan_fingerprint,
                   n.files_discovered AS files_discovered,
                   n.files_eligible AS files_eligible,
                   n.files_indexed AS files_indexed,
                   n.partial_index AS partial_index,
                   n.function_folders AS function_folders,
                   n.filled_folders AS filled_folders,
                   n.structure_project_id AS project_id,
                   p IS NOT NULL AS identity_known,
                   coalesce(p.active_writers, []) AS active_writers,
                   coalesce(p.last_structure_writer_id, '') AS writer_revision,
                   coalesce(p.bound_host, '') AS bound_host,
                   coalesce(p.state, 'bound') AS identity_state
            """,
            {"name": project_name},
        )
        if not rows:
            return {"project_known": False}
        if root_path is not None:
            wanted = _resolved(root_path)
            matching = [row for row in rows if _resolved(str(row.get("root_path") or "")) == wanted]
            if matching:
                rows = matching
        if len(rows) > 1:
            return {"project_known": True, "ambiguous": True}
        row = rows[0]
        return {
            "project_known": True,
            "ambiguous": False,
            "identity_state": str(row.get("identity_state") or "bound"),
            "remote": str(row.get("bound_host") or "").startswith(REMOTE_HOST_PREFIX),
            "root_path": str(row.get("root_path") or ""),
            "scan_fingerprint": str(row.get("scan_fingerprint") or ""),
            "files_discovered": row.get("files_discovered"),
            "files_eligible": row.get("files_eligible"),
            "files_indexed": row.get("files_indexed"),
            "partial_index": bool(row.get("partial_index")),
            "function_folders": tuple(row.get("function_folders") or ()),
            "filled_folders": tuple(row.get("filled_folders") or ()),
            "project_id": str(row.get("project_id") or ""),
            "identity_known": bool(row.get("identity_known")),
            "active_writers": tuple(str(item) for item in row.get("active_writers") or []),
            "writer_revision": str(row.get("writer_revision") or ""),
        }

    def get_scan_folders(self, project_id: str) -> dict[str, list[str]]:
        """Which folders keep all their functions, as arguments of a scan: chosen by someone, and filled in."""
        rows = self.neo4j.execute(
            """
            MATCH (n:Entity {structure_project_id: $project_id, structure_role: 'project'})
            RETURN n.function_folders AS function_folders, n.filled_folders AS filled_folders
            """,
            {"project_id": project_id},
        )
        return {
            name: [str(folder) for row in rows for folder in row.get(name) or []]
            for name in ("function_folders", "filled_folders")
        }

    def list_projects_to_fill(self) -> list[dict[str, Any]]:
        """Projects with files whose functions were left out for their number, or that may have such files.

        A project that was last saved before Menhir counted them only shows how many files miss some.
        """
        return self.neo4j.execute(
            """
            MATCH (n:Entity {structure_role: 'project'})
            WHERE n.structure_project_id IS NOT NULL
              AND (size(n.folders_without_functions) > 0
                   OR (n.folders_without_functions IS NULL AND n.files_symbols_truncated > 0
                       AND n.scan_fingerprint IS NOT NULL))
            OPTIONAL MATCH (p:ProjectIdentity {project_id: n.structure_project_id})
            RETURN n.structure_project AS name, n.root_path AS root_path, n.structure_project_id AS project_id,
                   n.folders_without_functions IS NOT NULL AS counted, n.scan_fingerprint AS scan_fingerprint,
                   coalesce(p.bound_host, '') AS bound_host, n.fill_stopped_at AS stopped_at,
                   n.fill_first AS fill_first,
                   p.structure_scan_generation AS scan_generation
            ORDER BY name
            """,
        )

    def get_fill_state(self, project: str) -> dict[str, Any]:
        """How far the background fill of *project* is. Empty when no such project has functions left out."""
        rows = self.neo4j.execute(
            """
            MATCH (n:Entity {structure_project: $project, structure_role: 'project'})
            WHERE size(n.folders_without_functions) > 0
               OR (n.folders_without_functions IS NULL AND n.files_symbols_truncated > 0)
            OPTIONAL MATCH (p:ProjectIdentity {project_id: n.structure_project_id})
            RETURN n.structure_project_id AS project_id, coalesce(p.bound_host, '') AS bound_host,
                   coalesce(n.folders_without_functions, []) AS left, n.fill_stopped AS stopped,
                   coalesce(n.function_folders, []) + coalesce(n.filled_folders, []) AS done,
                   coalesce(n.fill_first, []) AS fill_first,
                   coalesce(n.folders_pending, 0) AS folders_pending
            """,
            {"project": project},
        )
        return rows[0] if len(rows) == 1 else {}

    def files_with_functions_left_out(self, project: str, paths: list[str]) -> list[str]:
        """Those of *paths* that hold no function in the index, although some were left out."""
        rows = self.neo4j.execute(
            """
            UNWIND $paths AS path
            MATCH (f:Entity {structure_project: $project, structure_path: path})
            WHERE f.symbols_truncated = true
            OPTIONAL MATCH (f)-[:DEFINES]->(s:Entity {structure_role: 'symbol'})
            WHERE s.structure_project_id = f.structure_project_id
               OR ((s.structure_project_id IS NULL OR f.structure_project_id IS NULL)
                   AND s.structure_project = $project)
            WITH path, count(s) AS functions
            WHERE functions = 0
            RETURN path
            """,
            {"project": project, "paths": paths},
        )
        return [str(row["path"]) for row in rows]

    def get_scan_generation(self, project_id: str) -> int:
        """The number of the newest scan of the project."""
        rows = self.neo4j.execute(
            "MATCH (p:ProjectIdentity {project_id: $project_id}) RETURN p.structure_scan_generation AS generation",
            {"project_id": project_id},
        )
        return int((rows[0].get("generation") if rows else 0) or 0)

    def note_fill(self, project_id: str, values: dict[str, Any]) -> None:
        """Store what the background fill found out: `fill_stopped`, `fill_stopped_at` or the folders left."""
        self.neo4j.execute(
            """
            MATCH (n:Entity {structure_project_id: $project_id, structure_role: 'project'})
            SET n += $values
            """,
            {"project_id": project_id, "values": values},
        )

    def describe_active_writers(self, project_id: str) -> list[dict[str, Any]]:
        """Writers registered on one identity, with their age (diagnostics for a refusal)."""
        return writers_holding_identities(self.neo4j, [project_id])

    def query_evidence_overview(self, project_id: str) -> dict[str, Any]:
        """Overview keyed by ``structure_project_id`` (display names can collide)."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        backend = self._backend or build_graph_backend(self.neo4j)
        return backend.structure_reads().query_evidence_overview(project_id)

    def query_evidence_files(self, project_id: str) -> list[dict[str, str]]:
        """File entities keyed by ``structure_project_id``."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        backend = self._backend or build_graph_backend(self.neo4j)
        return backend.structure_reads().query_evidence_files(project_id)

    def query_evidence_documents(self, project_id: str) -> list[dict[str, str]]:
        """Document entities keyed by ``structure_project_id``."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        backend = self._backend or build_graph_backend(self.neo4j)
        return backend.structure_reads().query_evidence_documents(project_id)

    def list_indexed_repositories(self) -> list[dict[str, str]]:
        """Every indexed project with the repository origin its last scan recorded."""
        rows = self.neo4j.execute(
            """
            MATCH (n:Entity {structure_role: 'project'})
            WHERE n.structure_project_id IS NOT NULL AND n.indexed_repository IS NOT NULL
            MATCH (p:ProjectIdentity {project_id: n.structure_project_id})
            WHERE coalesce(p.state, 'bound') = 'bound'
            RETURN n.structure_project_id AS project_id, n.structure_project AS name,
                   n.root_path AS root_path, n.indexed_repository AS repository
            """,
            {},
        )
        return [
            {
                "project_id": str(row.get("project_id") or ""),
                "name": str(row.get("name") or ""),
                "root_path": str(row.get("root_path") or ""),
                "repository": str(row.get("repository") or ""),
            }
            for row in rows
        ]

    def get_beacon_evidence_guard_by_id(self, project_id: str) -> dict[str, Any]:
        """The evidence fence for one project, looked up by its stable identity.

        Same fields as :meth:`get_beacon_evidence_guard` plus the project name and the stored
        evidence binding. Refuses to guess when the id matches more than one project node.
        """
        rows = self.neo4j.execute(
            """
            MATCH (n:Entity {structure_project_id: $project_id, structure_role: 'project'})
            OPTIONAL MATCH (p:ProjectIdentity {project_id: n.structure_project_id})
            RETURN n.structure_project AS name,
                   n.root_path AS root_path,
                   n.scan_fingerprint AS scan_fingerprint,
                   n.files_discovered AS files_discovered,
                   n.files_eligible AS files_eligible,
                   n.files_indexed AS files_indexed,
                   n.partial_index AS partial_index,
                   n.function_folders AS function_folders,
                   n.filled_folders AS filled_folders,
                   n.indexed_commit AS indexed_commit,
                   n.indexed_repository AS indexed_repository,
                   n.indexed_dirty AS indexed_dirty,
                   p IS NOT NULL AS identity_known,
                   coalesce(p.active_writers, []) AS active_writers,
                   coalesce(p.last_structure_writer_id, '') AS writer_revision,
                   coalesce(p.state, 'bound') AS identity_state
            LIMIT 2
            """,
            {"project_id": project_id},
        )
        if not rows:
            return {"project_known": False}
        if len(rows) > 1:
            return {"project_known": True, "ambiguous": True}
        row = rows[0]
        return {
            "project_known": True,
            "ambiguous": False,
            "identity_state": str(row.get("identity_state") or "bound"),
            "name": str(row.get("name") or ""),
            "root_path": str(row.get("root_path") or ""),
            "scan_fingerprint": str(row.get("scan_fingerprint") or ""),
            "files_discovered": row.get("files_discovered"),
            "files_eligible": row.get("files_eligible"),
            "files_indexed": row.get("files_indexed"),
            "partial_index": bool(row.get("partial_index")),
            "function_folders": tuple(row.get("function_folders") or ()),
            "filled_folders": tuple(row.get("filled_folders") or ()),
            "indexed_commit": str(row.get("indexed_commit") or ""),
            "indexed_repository": str(row.get("indexed_repository") or ""),
            # None = indexed before the binding was recorded; treated as unknown, not clean.
            "indexed_dirty": row.get("indexed_dirty"),
            "identity_known": bool(row.get("identity_known")),
            "active_writers": tuple(str(item) for item in row.get("active_writers") or []),
            "writer_revision": str(row.get("writer_revision") or ""),
        }

    def refresh_indexed_binding(
        self, project_name: str, fingerprint: str, commit: str, repository: str, dirty: bool,
        *, project_id: str, claim: IdentityClaim | None = None, scan_generation: int | None = None,
        observation_at: int | None = None, attribution: WriteAttribution | None = None,
    ) -> bool:
        """Update only the evidence binding when an unchanged scan was skipped.

        The fingerprint excludes ``.git``, so a new commit with identical files skips the full
        write; the indexed content is then valid for the new commit and only the binding moves.
        Writes nothing when the stored binding already matches, or when a full re-scan replaced
        the fingerprint since the skip decision read it (compare-and-set on the fingerprint, so
        a stale skip can never pair its binding with another scan's content). Returns True when
        it wrote. Native refresh requires the claim and scan token here, so its guard and
        compare-and-set run as one atomic command instead of an autocommit callback.
        """
        query = """
            MATCH (n:Entity {structure_project: $name, structure_role: 'project'})
            WHERE n.structure_project_id = $project_id
              AND n.scan_fingerprint = $fingerprint
              AND (coalesce(n.indexed_commit, '') <> $commit
               OR coalesce(n.indexed_repository, '') <> $repository
               OR n.indexed_dirty IS NULL OR n.indexed_dirty <> $dirty)
            SET n.indexed_commit = $commit,
                n.indexed_repository = $repository,
                n.indexed_dirty = $dirty
            RETURN count(n) AS updated
            """
        params: dict[str, Any] = {
            "name": project_name,
            "project_id": project_id,
            "fingerprint": fingerprint,
            "commit": commit,
            "repository": repository,
            "dirty": dirty,
        }
        native = dialect_for(self.neo4j).native
        if native:
            if claim is None or claim.project_id != project_id:
                raise StaleStructureScan("Native binding refresh requires the target project's identity claim")
            if scan_generation is None or scan_generation < 1:
                raise StaleStructureScan("Structure scan generation must be positive")
            params.update({
                "host": claim.host, "root_key": claim.root_key,
                "identity_generation": claim.generation, "scan_generation": scan_generation,
                "structure_name": project_name, "observation_at": observation_at,
            })
            if attribution is not None:
                params.update(attribution.params())
            query = (
                _STRUCTURE_PUBLICATION_GUARD_CYPHER
                + _STRUCTURE_OBSERVATION_ORDER_CYPHER
                + _STRUCTURE_NAME_OWNERSHIP_CYPHER
                + record_cypher_for(attribution)
                + " CALL { WITH p " + query + " } RETURN updated"
            )
        rows = self.neo4j.execute(query, params)
        if native and not rows:
            owners = structure_name_owners(self.neo4j, project_name, project_id)
            if owners:
                raise StructureNameOwned(_name_owner_message(project_name, project_id, owners))
            raise_if_structure_renamed(self.neo4j, project_name, project_id)
            if observation_at is not None:
                raise_if_stale_observation(self.neo4j, project_id, observation_at)
            raise StaleStructureScan(
                f"Refusing stale structure publication for {project_id}: identity or scan "
                "generation changed. Re-scan before writing."
            )
        return bool(rows and rows[0].get("updated"))

    def _owner_arms(
        self, alias: str, project_id: str | None
    ) -> tuple[str, ...]:
        """WHERE fragments that together address exactly the rows this scan owns (#99).

        Every prune below used to match `{structure_project: $project}` -- the caller-supplied
        DISPLAY NAME -- while the identity gate validated `project_id`, `root_key`, generation and
        host. The gate guarded the front door and the deletes used a different address, so nothing
        proved that the rows about to be DETACH DELETEd were the rows the gate authorised. Renaming
        a project made the same gap visible from the other side: `get_file_mtimes(new_name)`
        returned nothing, the writer took the first-scan branch, and every entity under the old
        name was orphaned while the name-keyed prunes matched nothing at all.

        Two arms rather than one `OR`, because each is a separate indexed lookup -- the composite
        constraint `(structure_project_id, structure_path)` backs the first and
        `entity_structure_project_path_idx` the second. An `OR` across both would plan as a label
        scan over every :Entity in the graph, six times per scan.

        The arms are disjoint by construction, so a row is never deleted twice:

        1. rows stamped with THIS identity, whatever they are currently called;
        2. rows with NO identity stamp that carry this display name -- written before CF-257
           existed. They are matched only while unstamped: a row bearing ANOTHER project's id can
           never be reached by either arm, which is the property the old predicate lacked.

        **When `project_id` is absent this degrades to the old name-only behaviour** rather than
        refusing. An id-less scan never passed an identity gate, so there is no validated identity
        to diverge from and nothing here can invent one; making it refuse would change behaviour
        on a path CF-257 is separately closing. That remains the residual hole in #99 and it shuts
        when `project_id` becomes mandatory on the write path.

        **`identity_action="new"` no longer prunes the old silo.** A superseded id's rows match
        neither arm, so a `new` leaves them; a publish under the same name adopts them instead --
        `structure_queries_adopt.py` drops duplicates and stamps the rest with the publisher's id.
        """
        if not project_id:
            return (f"{alias}.structure_project = $project",)
        return (
            f"{alias}.structure_project_id = $project_id",
            f"{alias}.structure_project_id IS NULL AND {alias}.structure_project = $project",
        )

    def _joined_symbol_owner(self, project_id: str | None) -> str:
        """A DEFINES edge does not establish ownership of its target.

        Keep separate indexed lookups for the file. For a symbol reached by traversal,
        either arm may match regardless of whether the file itself is legacy.
        """
        return "(" + " OR ".join(self._owner_arms("sym", project_id)) + ")"

    def _owner_params(self, project_name: str, project_id: str | None) -> dict[str, Any]:
        """The parameters both arms read. Values stay parameterised; only the predicate is spliced."""
        return {"project": project_name, "project_id": project_id}

    def _stored_scanner_schema(self, project_name: str, project_id: str | None) -> int | None:
        """The scanner schema the project's stored symbols were written with (None: unknown)."""
        rows = self.neo4j.execute(
            """
            MATCH (p:Entity {structure_project: $name, structure_role: 'project'})
            WHERE p.structure_project_id = $project_id
            RETURN p.scanner_schema AS schema
            """,
            {"name": project_name, "project_id": project_id},
        )
        value = rows[0].get("schema") if rows else None
        return int(value) if value is not None else None

    def stored_truncated_paths(self, project_name: str, project_id: str | None) -> set[str]:
        """Files stored with symbols cut short or left out by a cap."""
        rows = self.neo4j.execute(
            """
            MATCH (f:Entity {structure_project: $name, symbols_truncated: true})
            WHERE f.structure_project_id = $project_id AND f.structure_path IS NOT NULL
            RETURN f.structure_path AS truncated_path
            """,
            {"name": project_name, "project_id": project_id},
        )
        return {str(row["truncated_path"]) for row in rows if row.get("truncated_path")}

    def get_file_mtimes(
        self, project_name: str, project_id: str | None = None
    ) -> dict[str, float]:
        """Return stored file mtimes keyed by rel_path for a project.

        Only returns rows where ``file_mtime`` is set and non-zero — i.e.
        file/entrypoint/config/test entities written with scanner v2+.
        Returns empty dict for first-ever scan.

        Keyed on identity (see `_owner_arms`): addressing this by name meant a renamed project
        read back zero mtimes and was treated as a first-ever scan, which is how the rename
        orphaned its own file entities (#99).

        A path stored on more than one row gets 0.0, so it counts as changed: the rows are merged
        later in the publish, and neither time says whether the kept row's symbols are current.
        """
        mtimes: dict[str, float] = {}
        for owner in self._owner_arms("n", project_id):
            rows = self.neo4j.execute(
                f"""
                MATCH (n:Entity)
                WHERE {owner}
                  AND n.structure_role IN ['file', 'entrypoint', 'config', 'test']
                  AND n.file_mtime IS NOT NULL AND n.file_mtime > 0
                RETURN n.structure_path AS path, n.file_mtime AS mtime
                """,
                self._owner_params(project_name, project_id),
            )
            for r in rows:
                if r.get("path"):
                    path = str(r["path"])
                    mtimes[path] = 0.0 if path in mtimes else float(r["mtime"])
        return mtimes
