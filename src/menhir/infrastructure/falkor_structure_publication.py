"""Plans one project structure publication as a single guarded FalkorDB command."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from menhir.infrastructure.cypher_dialect import FALKOR, CypherDialect
from menhir.infrastructure.falkor_instant import encode_instant

if TYPE_CHECKING:
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.falkor_atomic import CommandOutcome, FalkorCommandPlan
    from menhir.infrastructure.project_identity_binding import NestedTarget
    from menhir.infrastructure.project_scanner_core import ProjectScanResult
    from menhir.infrastructure.structure_publication import SaveStep
    from menhir.infrastructure.structure_write_fence import (
        IdentityClaim,
        WriteAttribution,
    )

_PROJECT_PARAMETER_TOKENS = re.compile(
    r"'(?:''|\\.|[^'\\])*'|\"(?:\"\"|\\.|[^\"\\])*\"|`(?:``|[^`])*`|//[^\n]*|/\*.*?\*/"
    r"|\$(?P<parameter>[A-Za-z_][A-Za-z0-9_]*)",
    re.DOTALL,
)
#: A step's own terminal count, dropped for the plan's count of the step's rows. Only edge
#: batches report a count (``edges``), and theirs is ``count(r)`` right after the MERGE, which
#: equals the row count; other steps' counts are not read.
_PROJECT_TERMINAL_COUNT = re.compile(r"\bRETURN\s+count\([^)]*\)\s+AS\s+(cnt|deleted|updated)\s*$", re.IGNORECASE)
#: Nested-repo statements hold a CALL { ... UNION ... }; only those opt in to subqueries.
_PROJECT_SUBQUERY = re.compile(r"\bCALL\s*\{", re.IGNORECASE)
_PROJECT_READ_RETURN = re.compile(r"\bRETURN\b(?P<columns>[^;]*)$", re.IGNORECASE)

#: Bounds for one project publication command (#1175). The publication had none before it
#: moved onto the typed command plan. A small project already composes 40 to 53 write steps,
#: and the folder planner does not count the one statement each nested repo and each
#: cross-project reference adds, so an umbrella with hundreds of nested repos publishes as one
#: command. The step limit is set well above that; the byte limit is the bound that matters,
#: since FalkorDB#1482: CALL {} buffers pending writes without a quota.
PROJECT_PUBLICATION_MAX_STEPS = 8192
PROJECT_PUBLICATION_MAX_BYTES = 256 * 1024 * 1024


#: FalkorDB replies with floats cut to 15 significant digits, which is too few for a file time
#: with microseconds. Whole numbers come back intact, so a file time is read as whole seconds
#: plus its fraction in 1/2**62 seconds. Both steps scale by a power of two, so neither rounds.
_MTIME_FRACTION_SCALE = 2**62


def _exact_mtime_query(query: str) -> str:
    """Wrap a ``path, mtime`` read so its reply also carries each file time as whole numbers."""
    return (
        f"CALL {{ {query} }} RETURN path, mtime, toInteger(floor(mtime)) AS whole, "
        f"toInteger((mtime - floor(mtime)) * {_MTIME_FRACTION_SCALE}) AS fraction"
    )


@dataclass
class _ProjectPublication:
    """One planned project publication: its typed command and what it reports back."""

    plan: FalkorCommandPlan
    entities: int
    fixed_edges: int
    edge_steps: tuple[str, ...]

    def edges(self, outcome: CommandOutcome) -> int:
        """Edges written: the fixed edges plus each edge batch's MERGEd rows."""
        return self.fixed_edges + sum(outcome.counts[label] for label in self.edge_steps)


def project_publication_plan(
    repository: FalkorLiteRepository,
    claim: IdentityClaim,
    scan: ProjectScanResult,
    session_id: str,
    user_id: str,
    observation_at: int | None = None,
    attribution: WriteAttribution | None = None,
    step: SaveStep | None = None,
    nested_targets: dict[str, NestedTarget] | None = None,
) -> _ProjectPublication:
    """Plan StructureGraphWriter's project operation, or one planned step of it, as one command.

    Mtime reads determine the shared Python incremental/partial policy. The command re-checks
    the identity, the observation order, the name ownership and those exact reads as guards;
    any of them failing vetoes the command, which then writes nothing. The writes follow: the
    identity probe, the observation record (on a whole publish or a final step), then the
    captured project statements, the last of which must update exactly one project. A step
    reads nothing: it was planned under this scan generation, which the guard checks.
    """
    from menhir.infrastructure.falkor_atomic import CommandLimits, FalkorCommandPlan
    from menhir.infrastructure.project_identity_binding import root_key_for
    from menhir.infrastructure.structure_queries import StructureGraphWriter
    from menhir.infrastructure.structure_write_fence import (
        _STRUCTURE_NAME_OWNERSHIP_CYPHER,
        _STRUCTURE_OBSERVATION_ORDER_CYPHER,
        _STRUCTURE_PUBLICATION_IDENTITY_CHECK_CYPHER,
        _STRUCTURE_PUBLICATION_IDENTITY_MATCH_CYPHER,
        _STRUCTURE_PUBLICATION_PROBE_CYPHER,
        record_cypher_for,
    )

    if (
        scan.project_id != claim.project_id
        or scan.identity_generation != claim.generation
        or root_key_for(scan.root_path) != claim.root_key
    ):
        raise ValueError("scan identity disagrees with publication claim")
    if type(scan.scan_generation) is not int or scan.scan_generation < 1:
        raise ValueError("project publication requires a positive scan generation")
    reads: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []

    class ReadCapture:
        def execute(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            rows = []
            for row in repository.execute(_exact_mtime_query(query), params):
                if not row.get("path"):
                    raise ValueError("structural mtime row has no path")
                mtime = row["whole"] + row["fraction"] / _MTIME_FRACTION_SCALE
                rows.append({"path": row["path"], "mtime": mtime})
            reads.append((query, dict(params), sorted(rows, key=lambda row: (row["path"], row["mtime"]))))
            return rows

    mtimes: dict[str, float] = {}
    if step is None:
        mtimes = StructureGraphWriter(ReadCapture()).get_file_mtimes(scan.name, scan.project_id)
    steps: list[tuple[str, dict[str, Any], str, bool]] = []

    class WriteCapture:
        edge_batch = False

        def execute(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            # Unexpected reads must not be answered with fabricated application state.
            plain = _PROJECT_PARAMETER_TOKENS.sub("", query)
            if not re.search(r"\b(MERGE|CREATE|SET|DELETE|REMOVE)\b", plain):
                raise ValueError("unrecognized project read during write planning")
            match = _PROJECT_TERMINAL_COUNT.search(query.strip())
            alias = match.group(1).lower() if match else "project_rows"
            steps.append((query, dict(params), alias, self.edge_batch))
            return [{"cnt": 0, "deleted": 0, "updated": 1}]

    capture = WriteCapture()

    class Planner(StructureGraphWriter):
        _rows_per_statement = None  # every step is one more subquery in the single command

        @property
        def _dialect(self) -> CypherDialect:
            return FALKOR  # the capture carries no engine marker; its statements run on FalkorDB

        @property
        def _edge_clock_expression(self) -> str:
            return "$project_now"

        def get_file_mtimes(self, project_name: str, project_id: str | None = None) -> dict[str, float]:
            if project_name != scan.name or project_id != scan.project_id:
                raise ValueError("unrecognized project mtime read")
            return dict(mtimes)

        def _stored_scanner_schema(self, project_name: str, project_id: str | None) -> int | None:
            if project_name != scan.name or project_id != scan.project_id:
                raise ValueError("unrecognized project scanner schema read")
            return StructureGraphWriter(repository)._stored_scanner_schema(project_name, project_id)

        def stored_truncated_paths(self, project_name: str, project_id: str | None) -> set[str]:
            if project_name != scan.name or project_id != scan.project_id:
                raise ValueError("unrecognized project truncation read")
            return StructureGraphWriter(repository).stored_truncated_paths(project_name, project_id)

        def _write_edges_batch(
            self, rel_type: str, edges: list[dict[str, str]], project_name: str
        ) -> int:
            capture.edge_batch = True
            try:
                return super()._write_edges_batch(rel_type, edges, project_name)
            finally:
                capture.edge_batch = False

    planner = Planner(capture)
    counts = (
        planner.write_project(scan, session_id, user_id, nested_targets=nested_targets)
        if step is None
        else step.apply(planner)
    )
    if not steps or steps[-1][2] != "updated" or any(step[2] == "updated" for step in steps[:-1]):
        raise ValueError("unrecognized project completion contract")

    plan = FalkorCommandPlan(
        CommandLimits(
            max_steps=PROJECT_PUBLICATION_MAX_STEPS, max_bytes=PROJECT_PUBLICATION_MAX_BYTES
        )
    )
    identity_params: dict[str, Any] = {
        "project_id": claim.project_id, "host": claim.host, "root_key": claim.root_key,
        "identity_generation": claim.generation, "scan_generation": scan.scan_generation,
        "observation_at": observation_at, "structure_name": str(scan.name),
    }
    # No name lock is taken here: the guards read name ownership and the writes follow in ONE
    # command, and the store runs write commands one at a time, so a rival identity cannot read
    # "no owner" and commit in between.
    plan.guard(
        _STRUCTURE_PUBLICATION_IDENTITY_MATCH_CYPHER
        + _STRUCTURE_PUBLICATION_IDENTITY_CHECK_CYPHER
        + _STRUCTURE_OBSERVATION_ORDER_CYPHER
        + _STRUCTURE_NAME_OWNERSHIP_CYPHER
        + "        RETURN CASE WHEN count(p) = 1 THEN null ELSE 'stale_publication' END AS veto",
        identity_params,
    )
    for query, params, rows in reads:
        match = _PROJECT_READ_RETURN.search(query)
        if match is None:
            raise ValueError("unrecognized project mtime read")
        plan.guard(
            f"{query[:match.start()]}WITH {match.group('columns').strip()}\n"
            "        WITH path, mtime ORDER BY path, mtime\n"
            "        WITH collect({path: path, mtime: mtime}) AS actual\n"
            "        RETURN CASE WHEN coalesce(actual = $snapshot, false) THEN null"
            " ELSE 'stale_mtimes' END AS veto",
            {**params, "snapshot": rows},
        )
    plan.write(
        _STRUCTURE_PUBLICATION_IDENTITY_MATCH_CYPHER + _STRUCTURE_PUBLICATION_PROBE_CYPHER,
        {"project_id": claim.project_id},
        label="probe",
    )
    if step is None or step.final:
        plan.write(
            _STRUCTURE_PUBLICATION_IDENTITY_MATCH_CYPHER + record_cypher_for(attribution),
            {
                "project_id": claim.project_id, "observation_at": observation_at,
                **(attribution.params() if attribution is not None else {}),
            },
            label="record",
        )
    now = encode_instant(datetime.now(UTC))
    edge_steps: list[str] = []
    last = len(steps) - 1
    for index, (query, params, alias, edge_batch) in enumerate(steps):
        body = query
        match = _PROJECT_TERMINAL_COUNT.search(query.rstrip())
        if match is not None:
            # Each terminal count is a count of the body's own rows, which the plan counts.
            body = query[:match.start()]
        if "$project_now" in body:
            params = {**params, "project_now": now}
        label = f"step{index}"
        subqueries = bool(_PROJECT_SUBQUERY.search(body))
        if index == last:
            plan.write(
                body, params, label=label, exactly=1, failure="project_completion",
                subqueries=subqueries,
            )
        else:
            plan.write(body, params, label=label, subqueries=subqueries)
        if edge_batch:
            edge_steps.append(label)
    return _ProjectPublication(
        plan=plan,
        entities=int(counts["entities"]),
        fixed_edges=int(counts["edges"]),
        edge_steps=tuple(edge_steps),
    )


def project_publication_statement(
    repository: FalkorLiteRepository,
    claim: IdentityClaim,
    scan: ProjectScanResult,
    session_id: str,
    user_id: str,
    observation_at: int | None = None,
    attribution: WriteAttribution | None = None,
    step: SaveStep | None = None,
    nested_targets: dict[str, NestedTarget] | None = None,
) -> tuple[str, dict[str, Any]]:
    """The composed command of ``project_publication_plan``, for inspecting its shape."""
    return project_publication_plan(
        repository, claim, scan, session_id, user_id, observation_at=observation_at,
        attribution=attribution, step=step, nested_targets=nested_targets,
    ).plan.compose()
