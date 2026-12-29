"""Offline tests for adopting stray structure rows under a project name."""

from __future__ import annotations

import re
from typing import Any

import pytest

from menhir.infrastructure.falkor_structure_publication import project_publication_statement
from menhir.infrastructure.project_identity_binding import root_key_for
from menhir.infrastructure.project_scanner import (
    DirEntry,
    FileEntry,
    ProjectScanResult,
    SCANNER_SCHEMA_VERSION,
    SymbolEntry,
)
from menhir.infrastructure.structure_queries import StructureGraphWriter
from menhir.infrastructure.structure_queries_adopt import AdoptMixin
from menhir.infrastructure.structure_write_fence import IdentityClaim
from tests.test_structure_queries import (
    MarkedFalkorStore,
    RecordingNeo4j,
    _make_scan,
)


class _StoredMtimeNeo4j(RecordingNeo4j):
    """RecordingNeo4j that answers the stored-mtime read, so write_project plans a diff."""

    def __init__(self, mtimes: dict[str, float]) -> None:
        super().__init__()
        self._mtimes = mtimes

    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        rows = super().execute(query, params)
        if "n.file_mtime IS NOT NULL" in query:
            return [
                {"path": path, "mtime": mtime}
                for path, mtime in self._mtimes.items()
            ]
        return rows


# How a file prune takes a row out of the index (#910).
RETIRE = "SET n.structure_role = 'removed_file', n.file_mtime = null"


def _compact(query: str) -> str:
    return " ".join(query.split())


def _adopt_indices(neo4j: RecordingNeo4j) -> list[int]:
    adopt = set(AdoptMixin._adopt_statements())
    return [i for i, (query, _) in enumerate(neo4j.calls) if query in adopt]


def _first_project_merge(calls: list[tuple[str, dict[str, Any]]]) -> int:
    return next(
        i
        for i, (query, params) in enumerate(calls)
        if "MERGE" in query and params.get("spath") == "."
    )


def test_adopt_runs_after_stored_reads_and_before_file_prune_and_merge() -> None:
    """The incremental path reads mtimes, adopts, then prunes and merges."""
    neo4j = _StoredMtimeNeo4j({"src/gone.py": 1.0})
    scan = _make_scan(project_id="project-id-1")

    StructureGraphWriter(neo4j).write_project(scan, session_id="s1", user_id="u1")

    queries = [query for query, _ in neo4j.calls]
    mtime_indices = [
        i for i, q in enumerate(queries) if "n.file_mtime IS NOT NULL" in q
    ]
    schema_indices = [
        i
        for i, q in enumerate(queries)
        if "symbols_truncated: true" in q or "p.scanner_schema AS schema" in q
    ]
    adopt = _adopt_indices(neo4j)
    prunes = [i for i, q in enumerate(queries) if RETIRE in q]
    merge = _first_project_merge(neo4j.calls)

    assert mtime_indices and schema_indices
    assert max(mtime_indices) < min(schema_indices)
    assert [queries[i] for i in adopt] == AdoptMixin._adopt_statements()
    assert max(schema_indices) < min(adopt)
    assert all(
        "n.file_mtime IS NOT NULL" in queries[i]
        or "symbols_truncated: true" in queries[i]
        or "p.scanner_schema AS schema" in queries[i]
        for i in range(min(adopt))
    )
    assert prunes, "the stored path missing from the scan must retire a file"
    assert max(adopt) < min(prunes)
    assert max(adopt) < merge
    assert min(prunes) < merge


def test_adopt_runs_without_stored_mtimes_before_first_merge() -> None:
    """A first publish has no stored rows to diff, but must still adopt before MERGE."""
    neo4j = RecordingNeo4j()
    scan = _make_scan(project_id="project-id-1")

    StructureGraphWriter(neo4j).write_project(scan, session_id="s1", user_id="u1")

    queries = [query for query, _ in neo4j.calls]
    adopt = _adopt_indices(neo4j)
    assert not any(
        "symbols_truncated: true" in q or "p.scanner_schema AS schema" in q
        for q in queries
    ), "no stored mtimes means the truncated/schema reads are skipped"
    assert [queries[i] for i in adopt] == AdoptMixin._adopt_statements()
    assert max(adopt) < _first_project_merge(neo4j.calls)


@pytest.mark.parametrize("project_id", [None, ""])
def test_adopt_is_skipped_without_project_id(project_id: str | None) -> None:
    adopt = set(AdoptMixin._adopt_statements())

    direct = RecordingNeo4j()
    StructureGraphWriter(direct)._adopt_rows_under_name("test-project", project_id)
    assert direct.calls == []

    published = RecordingNeo4j()
    scan = _make_scan(project_id=project_id)
    StructureGraphWriter(published).write_project(
        scan, session_id="s1", user_id="u1"
    )
    assert not [q for q, _ in published.calls if q in adopt]


def test_every_adopt_statement_receives_project_params() -> None:
    store = MarkedFalkorStore()
    StructureGraphWriter(store)._adopt_rows_under_name(
        "test-project", "project-id-1"
    )

    statements = AdoptMixin._adopt_statements()
    calls = store.execute.call_args_list
    assert [call.args[0] for call in calls] == statements
    assert [call.args[1] for call in calls] == [
        {"project": "test-project", "project_id": "project-id-1"}
    ] * len(statements)


def test_write_project_passes_project_params_to_adopt_statements() -> None:
    neo4j = RecordingNeo4j()
    scan = _make_scan(project_id="project-id-1")

    StructureGraphWriter(neo4j).write_project(scan, session_id="s1", user_id="u1")

    adopt = set(AdoptMixin._adopt_statements())
    adopt_calls = [(query, params) for query, params in neo4j.calls if query in adopt]
    assert len(adopt_calls) == len(adopt)
    assert all(
        params == {"project": scan.name, "project_id": "project-id-1"}
        for _, params in adopt_calls
    )


def test_adopt_statements_exclude_bound_identities() -> None:
    # The first statement matches only the publisher's own rows.
    for query in AdoptMixin._adopt_statements()[1:]:
        compact = _compact(query)
        assert "OPTIONAL MATCH (i:ProjectIdentity)" in compact
        assert (
            "WHERE i.project_id <> $project_id "
            "AND coalesce(i.state, 'bound') = 'bound'" in compact
        )
        assert "WITH collect(i.project_id) AS bound_ids" in compact
        assert "MATCH (o:Entity {structure_project: $project})" in compact
        assert "NOT coalesce(o.structure_project_id, '') IN bound_ids" in compact
        assert compact.index("OPTIONAL MATCH (i:ProjectIdentity)") < compact.index(
            "NOT coalesce(o.structure_project_id, '') IN bound_ids"
        )


def test_adoption_deletes_only_symbols_owned_by_the_losing_row() -> None:
    (delete,) = [
        _compact(query) for query in AdoptMixin._adopt_statements() if "DETACH DELETE s" in query
    ]
    assert delete.endswith(
        "WHERE s.structure_project = old.structure_project "
        "AND (s.structure_project_id = old.structure_project_id "
        "OR (s.structure_project_id IS NULL AND old.structure_project_id IS NULL)) "
        "AND NOT (kept)-[:DEFINES]->(s) DETACH DELETE s"
    )


def test_adopt_statement_order_merges_duplicates_before_stamping() -> None:
    statements = AdoptMixin._adopt_statements()
    compacted = [_compact(query) for query in statements]

    markers = {
        "delete symbols": "DETACH DELETE s",
        "dirty mark": "SET kept.dirty_at",
        "move ANCHORED_TO": "MATCH (source)-[r:ANCHORED_TO]->(old)",
        "move REFERENCES_FILE": "MATCH (source)-[r:REFERENCES_FILE]->(old)",
        "move CALLS": "MATCH (source)-[r:CALLS]->(old)",
        "move CONTAINS_REPO": "MATCH (source)-[r:CONTAINS_REPO]->(old)",
        "delete losing row": "DETACH DELETE old",
    }
    indices: dict[str, int] = {}
    for label, marker in markers.items():
        hits = [i for i, query in enumerate(statements) if marker in query]
        assert len(hits) == 1, (label, hits)
        indices[label] = hits[0]
        assert "UNWIND losing AS old" in compacted[hits[0]], label

    assert (
        "{mechanism: coalesce(r.mechanism, '')}"
        in statements[indices["move CALLS"]]
    )
    assert (
        "{rel_path: coalesce(r.rel_path, '')}"
        in statements[indices["move CONTAINS_REPO"]]
    )

    stamp = [
        i
        for i, query in enumerate(statements)
        if "SET o.structure_project_id = $project_id, o.file_mtime = null" in query
    ]
    assert len(stamp) == 1
    assert stamp[0] == len(statements) - 1
    for label, index in indices.items():
        assert index < stamp[0], label
    for label in (
        "delete symbols",
        "move ANCHORED_TO",
        "move REFERENCES_FILE",
        "move CALLS",
        "move CONTAINS_REPO",
    ):
        assert indices[label] < indices["delete losing row"], label


def test_the_losing_rows_are_locked_after_the_move_before_any_link_read() -> None:
    """The lock runs once, after the publisher's rows move and before any statement reads old's links."""
    statements = AdoptMixin._adopt_statements()
    compacted = [_compact(query) for query in statements]
    assert "SET own.structure_project = $project" in compacted[0]
    locks = [
        i
        for i, query in enumerate(compacted)
        if "SET old:Entity, old.structure_role = old.structure_role" in query
    ]
    assert len(locks) == 1
    markers = (
        "DETACH DELETE s",
        "SET kept.dirty_at",
        "MATCH (source)-[r:ANCHORED_TO]->(old)",
        "MATCH (source)-[r:REFERENCES_FILE]->(old)",
        "MATCH (source)-[r:CALLS]->(old)",
        "MATCH (source)-[r:CONTAINS_REPO]->(old)",
        "DETACH DELETE old",
    )
    for marker in markers:
        hits = [i for i, query in enumerate(compacted) if marker in query]
        assert len(hits) == 1, marker
        assert 0 < locks[0] < hits[0], marker


def test_duplicate_statements_match_the_publishers_rows_under_other_names() -> None:
    """The publisher's scanned rows move to the name first; ingested documents stay under other names."""
    statements = AdoptMixin._adopt_statements()
    own = (
        "MATCH (own:Entity {structure_project_id: $project_id}) "
        "WHERE own.structure_path IS NOT NULL AND own.structure_project <> $project"
    )
    assert len(statements) > 2
    move, *merges, stamp = map(_compact, statements)
    assert move.endswith(
        "AND (own.structure_role <> 'document' OR own.source = 'project-scan') "
        "SET own.structure_project = $project"
    )
    for query in (move, *merges):
        assert own in query
    assert "own:Entity" not in stamp


class _PlanningRepository:
    """Answers the planner's reads and records every statement it is asked to run."""

    def __init__(self, stored: list[dict[str, Any]]) -> None:
        self._stored = stored
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((query, params))
        if "AS fraction" in query and "IS NULL" not in query:
            return [dict(row) for row in self._stored]
        return []


def _publication_claim(project_id: str) -> IdentityClaim:
    return IdentityClaim(
        project_id=project_id,
        root_key=root_key_for(f"/srv/adopt/{project_id}"),
        generation=1,
        host="host-a",
    )


def _publication_scan(name: str, claim: IdentityClaim) -> ProjectScanResult:
    return ProjectScanResult(
        name=name,
        root_path=f"/srv/adopt/{claim.project_id}",
        stack="python",
        description="adopt fixture",
        directories=[DirEntry(rel_path="src", purpose="source")],
        files=[FileEntry(rel_path="src/main.py", file_mtime=1.0)],
        files_discovered=1,
        files_eligible=1,
        files_indexed=1,
        scan_fingerprint="adopt-fp",
        project_id=claim.project_id,
        identity_generation=claim.generation,
        scan_generation=1,
    )


def _bind_adopt(query: str, step: str) -> str:
    return re.sub(
        r"\$(project_id|project)(?![A-Za-z0-9_])",
        lambda match: f"${step}.{match.group(1)}",
        query,
    )


def test_publication_command_plans_adopt_before_prune_and_merge() -> None:
    """Adopt statements are captured as bound write steps, not run against the repo."""
    claim = _publication_claim("adopt-project-id")
    scan = _publication_scan("adopt-project", claim)
    repository = _PlanningRepository(
        [{"path": "src/gone.py", "whole": 1, "fraction": 0, "mtime": 1.0}]
    )

    statement, parameters = project_publication_statement(
        repository, claim, scan, "session", "user"
    )

    statements = AdoptMixin._adopt_statements()
    adopt_params = {"project": scan.name, "project_id": claim.project_id}
    # Each write step of the command plan binds its parameters under mx_p<index> (#1175).
    step_keys = sorted(
        (key for key in parameters if key.startswith("mx_p")),
        key=lambda key: int(key[4:]),
    )
    # The closing collect takes the same parameters; the loop below ties each step to its statement.
    same_params = [key for key in step_keys if parameters[key] == adopt_params]
    adopt_steps = same_params[: len(statements)]
    assert len(adopt_steps) == len(statements)

    positions: list[int] = []
    for step, query in zip(adopt_steps, statements, strict=True):
        assert parameters[step]["project"] == scan.name
        assert parameters[step]["project_id"] == claim.project_id
        assert re.search(rf"\${step}\.project(?![A-Za-z0-9_])", statement)
        assert re.search(rf"\${step}\.project_id(?![A-Za-z0-9_])", statement)
        assert f"${step}._id" not in statement
        bound = _bind_adopt(query, step)
        assert bound in statement
        positions.append(statement.index(bound))

    guard_at = statement.index("SET p.last_publication_probe = timestamp()")
    ownership_at = statement.index("WHERE rival_owners = 0")
    rename_at = statement.index("WHERE renamed_owners = 0")
    prune_at = statement.index(RETIRE)
    merge_at = statement.index("MERGE (n:Entity {structure_project: $mx_p")
    assert guard_at < min(positions)
    assert ownership_at < min(positions)
    assert rename_at < min(positions)
    assert prune_at > max(positions)
    assert merge_at > max(positions)
    assert prune_at < merge_at

    executed = [query for query, _ in repository.calls]
    assert executed
    for query in executed:
        assert not any(adopt in query for adopt in statements)
    assert not any("UNWIND losing AS old" in query for query in executed)
    assert not any(
        "SET o.structure_project_id = $project_id, o.file_mtime = null" in query
        for query in executed
    )


def test_publication_planning_rewrites_symbols_of_a_path_stored_on_both_owner_arms() -> None:
    """A path returned by both owner arms is changed, so its symbols are written although one time matches."""
    claim = _publication_claim("adopt-project-id")
    scan = _publication_scan("adopt-project", claim)
    scan.symbols = [
        SymbolEntry("src/main.py", "main", "function", 1, "def main():", "", "")
    ]

    class _BothArms(_PlanningRepository):
        def execute(self, query, params=None):
            whole = 1 if "IS NULL" in query else 2  # the unstamped arm holds the scanned time
            row = {"path": "src/main.py", "whole": whole, "fraction": 0}
            if "AS schema" in query:  # a current schema, so only the file times decide
                return [{"schema": SCANNER_SCHEMA_VERSION}]
            return [row] if "AS fraction" in query else []

    repository = _BothArms([])

    _statement, parameters = project_publication_statement(
        repository, claim, scan, "session", "user"
    )

    written = [
        row
        for value in parameters.values()
        if isinstance(value, dict)
        for row in value.get("rows", [])
        if row.get("structure_role") == "symbol"
    ]
    assert [row["structure_path"] for row in written] == ["src/main.py::main"]
