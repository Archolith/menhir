"""Source guard: bare range-indexed comparisons break on FalkorDB; wrap the property in toString()."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import NamedTuple

import pytest
from graphiti_core.driver.driver import GraphProvider
from graphiti_core.graph_queries import get_range_indices

from menhir.infrastructure import falkor_schema
from menhir.infrastructure.falkor_backend.projection_lifecycle_core import _FALKOR_INDEX_DDL
from menhir.infrastructure.falkor_backend.publication_and_counting import (
    FalkorEvidencePublicationIntentRepository,
)
from menhir.infrastructure.falkor_backend.turn_evidence import (
    FalkorTurnEvidenceRepository,
)

pytestmark = pytest.mark.unit

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "menhir"

# Keys are module paths relative to src/menhir; the reason says what FalkorDB runs instead.
EXEMPT_MODULES: dict[str, str] = {
    # Neo4j-only query builders: FalkorDB runs the twin queries under infrastructure/falkor_backend/.
    "infrastructure/consolidation_queries_core.py": (
        "Neo4j bridge-pair query compares a.uuid < b.uuid; FalkorDB enumerates the pairs in "
        "Python (_consolidation_cypher_gates.py _collect_bridge_pairs)."
    ),
    "infrastructure/consolidation_queries_session.py": (
        "Neo4j TTL sweep compares n.ttl_expires < datetime(); FalkorDB runs "
        "fetch_ttl_expired_session_uuids_falkor with toString(n.ttl_expires) < $now."
    ),
    "infrastructure/count_decision_repository.py": (
        "Neo4j count-decision read compares a.count_decided_at < datetime(); FalkorDB runs "
        "publication_and_counting.py with toString(a.count_decided_at) < $cutoff."
    ),
    "infrastructure/episode_maintenance.py": (
        "Neo4j orphan-episode sweep compares n.created_at < datetime() - duration(); FalkorDB "
        "runs lifecycle_and_repairs.py on a $cutoff string from falkor_cutoff()."
    ),
    "infrastructure/evidence_lifecycle_schema.py": (
        "Neo4j-only schema bring-up (elementId fence merge, SHOW CONSTRAINTS); a FalkorLite "
        "store is handed to falkor_schema.ensure_evidence_lifecycle_schema, which installs "
        "GRAPH.CONSTRAINT UNIQUE and range indexes."
    ),
    "infrastructure/graph_operations_reads.py": (
        "SQLite cursor scan over the local graph_operations journal: s.created_at is a SQLite "
        "column, not a graph property, and neither backend runs this as Cypher."
    ),
    "infrastructure/memory_queries_episode_search.py": (
        "Neo4j CALL-subquery neighbour window compares n.uuid with anchor.uuid; FalkorDB runs "
        "queries.py get_session_episode_neighbors_falkor with toString(n.uuid)."
    ),
    "infrastructure/memory_queries_timeline.py": (
        "Neo4j timeline keyset cursor compares n.valid_at / n.uuid raw; FalkorDB runs "
        "queries.py timeline_page_falkor, which wraps them in toString()."
    ),
    "infrastructure/neo4j_backend/backend_reads.py": (
        "Neo4j backend reader; FalkorDB runs falkor_backend/backend_reads.py and "
        "_correlation_and_episodes_cypher.py, which toString() the uuid, failure stamp and "
        "created_at keys."
    ),
    "infrastructure/neo4j_backend/timeline_replay.py": (
        "Neo4j backend replay reader (n.uuid > $cursor); FalkorDB runs the parallel "
        "falkor_backend/timeline_replay.py mixin instead."
    ),
    "infrastructure/projection_lifecycle_repository_reads.py": (
        "Neo4j work paging compares w.work_key > $after_work_key; FalkorDB runs "
        "projection_lifecycle_retained.py with toString(w.work_key)."
    ),
    "infrastructure/projection_lifecycle_repository_writes.py": (
        "Neo4j repair-lease scan compares old.updated_at < datetime(); FalkorDB runs "
        "projection_lifecycle_retained.py with toString(old.updated_at) < $cutoff."
    ),
    "infrastructure/tool_event_repository.py": (
        "Only the Neo4j constant _STALE_ANCHORS_MATCH (f.dirty_at > a.created_at) is flagged; "
        "FalkorDB runs _STALE_ANCHORS_MATCH_NATIVE, proven scanner-clean by "
        "test_native_stale_anchors_match_passes_the_scanner."
    ),
    "infrastructure/turn_evidence_repository_claims.py": (
        "Neo4j lease claim compares w.lease_expires_at < datetime($now); FalkorDB runs "
        "_turn_evidence_cypher_counting.py with toString(w.lease_expires_at) < $now."
    ),
    "infrastructure/turn_evidence_repository_core.py": (
        "Neo4j turn-evidence cursor compares t.recorded_at / t.turn_id raw; FalkorDB runs "
        "turn_evidence.py, which compares both sides as toString() strings."
    ),
    "infrastructure/view_projection_repair.py": (
        "Neo4j repair-lease scans compare r.lease_expires_at with datetime(); FalkorDB runs "
        "repairs_and_bindings.py with toString(r.lease_expires_at) <=/> $now."
    ),
}

# Modules that compare a run-time name directly with a parameter, how often, and why each is safe.
SAFE_SPLICED_COMPARISONS: dict[str, tuple[int, str]] = {
    "infrastructure/falkor_backend/_consolidation_cypher_decay.py": (
        2, "memory_recency_cypher() is a coalesce(), which never uses an index."
    ),
    "infrastructure/falkor_backend/_consolidation_cypher_gates.py": (
        2, "memory_recency_cypher() is a coalesce(), which never uses an index."
    ),
    "infrastructure/falkor_backend/publication_and_counting.py": (
        1, "memory_recency_cypher() is a coalesce(), which never uses an index."
    ),
    "infrastructure/todo_repository_search.py": (
        1, "TODO_AGE_DAYS_CYPHER is a number of days, not a stored property."
    ),
}

DATE_NAMES = frozenset(
    {
        "created_at",
        "valid_at",
        "recorded_at",
        "expired_at",
        "invalid_at",
        "started_at",
        "ttl_expires",
        "lease_expires_at",
        "count_decided_at",
        "updated_at",
        "source_embedding_last_failed_at",
        "target_date",
    }
)

_IDENT = r"[A-Za-z_]\w*"
# An f-string hole renders as "{}", so a property hung off a hole reads "{}.valid_at".
_VAR = rf"(?:\{{\}}|{_IDENT})"
_PROP_ACCESS = rf"(?:\.({_IDENT})|\[\s*['\"]({_IDENT})['\"]\s*\])"
# A property, or a whole operand, whose name is only known at run time: "n.{}" or "{}".
_LEFT_HOLE_RE = re.compile(rf"(?<![\w.}}])(?:{_VAR}\.)?\{{\}}$")
_RIGHT_HOLE_RE = re.compile(rf"^(?:{_VAR}\.)?\{{\}}(?![\w.{{(])")
_LEFT_PARAM_RE = re.compile(r"\$\w+$")
_RIGHT_PARAM_RE = re.compile(r"^\$\w+")
_OP_RE = re.compile(r"(?<![<>=!-])(<=|>=|<(?![=>-])|>(?![=>]))")
_LEFT_PROP_RE = re.compile(rf"(?<![\w.]){_VAR}{_PROP_ACCESS}$")
_RIGHT_PROP_RE = re.compile(rf"^{_VAR}{_PROP_ACCESS}(?![\w.])")
_ON_CLAUSE_RE = re.compile(r"ON\s*\(([^)]*)\)")
_CYPHER_KEYWORD_RE = re.compile(
    r"\b(?:MATCH|WHERE|RETURN|MERGE|CREATE|UNWIND|OPTIONAL|CALL|SET|DELETE|DETACH)\b"
)
_LEFT_TOKEN_RE = re.compile(
    r"(?:\{\}|\$\w+|\w+(?:\.\w+)*(?:\([^()]*\))?|\)|\]|'[^']*'|\"[^\"]*\"|\d+(?:\.\d+)?)$"
)
_RIGHT_TOKEN_RE = re.compile(
    r"^(?:\{\}|\$\w+|\w+(?:\.\w+)*(?:\([^()]*\))?|\(|'[^']*'|\"[^\"]*\"|\d+(?:\.\d+)?)"
)


class Finding(NamedTuple):
    line: int
    text: str


def _falkor_range_properties() -> frozenset[str]:
    """Every property a running install indexes; a unique constraint needs a range index too."""
    props = {
        prop
        for _label, names, kind in (
            *falkor_schema.INDEXES.values(),
            *falkor_schema.SCALAR_RULES.values(),
        )
        if kind in {"RANGE", "UNIQUE"}
        for prop in names
    }
    for _label, names in (
        *falkor_schema.UNIQUE_NODES,
        *falkor_schema.EVIDENCE_LIFECYCLE_UNIQUE_NODES,
        *falkor_schema.EVIDENCE_LIFECYCLE_RANGE_INDEXES,
    ):
        props.update(names)
    for statement in (*get_range_indices(GraphProvider.FALKORDB), *_FALKOR_INDEX_DDL):
        match = _ON_CLAUSE_RE.search(statement)
        if match is None:
            continue
        for entry in match.group(1).split(","):
            name = entry.strip().rsplit(".", 1)[-1]
            if name.isidentifier():
                props.add(name)
    return frozenset(props)


WATCHED = _falkor_range_properties() | DATE_NAMES


def _render(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                parts.append("{}")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _render(node.left)
        right = _render(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _string_literals(tree: ast.Module) -> list[tuple[str, int]]:
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstrings.add(id(first.value))
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.Constant):
            if isinstance(node.value, str) and id(node) not in docstrings:
                found.append((node.value, node.lineno))
            return
        if isinstance(node, (ast.JoinedStr, ast.BinOp)):
            rendered = _render(node)
            if rendered is not None:
                found.append((rendered, node.lineno))
                return
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return found


def _strip_comment_in_line(line: str) -> str:
    ending = line[len(line.rstrip("\r\n")) :]
    quote = ""
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
            if i > 0 and line[i - 1] == ":":
                i += 2
                continue
            return line[:i].rstrip() + ending
        i += 1
    return line


def _strip_cypher_comments(text: str) -> str:
    if not _CYPHER_KEYWORD_RE.search(text):
        return text
    lines = [_strip_comment_in_line(line) for line in text.splitlines(keepends=True)]
    return "".join(lines)


def _prop_name(match: re.Match[str]) -> str:
    return match.group(1) or match.group(2)


def _bare_prop_left(left: str) -> tuple[str, int] | None:
    match = _LEFT_PROP_RE.search(left)
    if match is None:
        return None
    j = match.start() - 1
    while j >= 0 and left[j].isspace():
        j -= 1
    if j > 0 and left[j] == "(" and (left[j - 1].isalnum() or left[j - 1] in "_)]>"):
        return None
    return _prop_name(match), match.start()


def _bare_prop_right(right: str) -> tuple[str, int] | None:
    match = _RIGHT_PROP_RE.match(right)
    if match is None:
        return None
    return _prop_name(match), match.end()


def _left_token(left: str, prop_start: int | None) -> str:
    if prop_start is not None:
        return left[prop_start:]
    match = _LEFT_TOKEN_RE.search(left)
    if match is not None:
        return match.group(0)
    return left[-20:].strip()


def _right_token(right: str, prop_end: int | None) -> str:
    if prop_end is not None:
        return right[:prop_end]
    match = _RIGHT_TOKEN_RE.match(right)
    if match is not None:
        return match.group(0)
    return right[:20].strip()


def _scan_text(text: str, lineno: int, watched: frozenset[str]) -> list[Finding]:
    findings: list[Finding] = []
    for match in _OP_RE.finditer(text):
        op = match.group(1)
        left = text[: match.start()].rstrip()
        right = text[match.end() :].lstrip()
        left_hit = _bare_prop_left(left)
        right_hit = _bare_prop_right(right)
        flagged_left = left_hit is not None and left_hit[0] in watched
        flagged_right = right_hit is not None and right_hit[0] in watched
        if not flagged_left and not flagged_right:
            continue
        left_prop_start = left_hit[1] if flagged_left and left_hit is not None else None
        right_prop_end = right_hit[1] if flagged_right and right_hit is not None else None
        snippet = " ".join(
            f"{_left_token(left, left_prop_start)} {op} {_right_token(right, right_prop_end)}".split()
        )
        line = lineno + text.count("\n", 0, match.start())
        findings.append(Finding(line, snippet))
    return findings


def scan_source(source: str, watched: frozenset[str] = WATCHED) -> list[Finding]:
    tree = ast.parse(source)
    findings: list[Finding] = []
    for text, lineno in _string_literals(tree):
        findings.extend(_scan_text(_strip_cypher_comments(text), lineno, watched))
    return findings


def scan_spliced_operands(source: str) -> list[Finding]:
    """Comparisons of a run-time name with a parameter; the property cannot be read here."""
    findings: list[Finding] = []
    for text, lineno in _string_literals(ast.parse(source)):
        text = _strip_cypher_comments(text)
        for match in _OP_RE.finditer(text):
            left = text[: match.start()].rstrip()
            right = text[match.end() :].lstrip()
            left_hole, right_hole = _LEFT_HOLE_RE.search(left), _RIGHT_HOLE_RE.match(right)
            if left_hole and _RIGHT_PARAM_RE.match(right):
                snippet = f"{left_hole.group(0)} {match.group(1)} {_right_token(right, None)}"
            elif right_hole and _LEFT_PARAM_RE.search(left):
                snippet = f"{_left_token(left, None)} {match.group(1)} {right_hole.group(0)}"
            else:
                continue
            findings.append(Finding(lineno + text.count("\n", 0, match.start()), snippet))
    return findings


def _module_paths() -> list[Path]:
    return sorted(SRC_ROOT.rglob("*.py"))


def _scan_file(path: Path) -> list[Finding]:
    return scan_source(path.read_text(encoding="utf-8"))


def test_no_bare_range_comparison_outside_exempt_modules() -> None:
    offenders = [
        f"src/menhir/{path.relative_to(SRC_ROOT).as_posix()}:{finding.line}: {finding.text}"
        for path in _module_paths()
        if path.relative_to(SRC_ROOT).as_posix() not in EXEMPT_MODULES
        for finding in _scan_file(path)
    ]

    assert offenders == [], "\n".join(offenders)


def test_spliced_operands_are_wrapped_or_listed_as_safe() -> None:
    found = {}
    for path in _module_paths():
        rel = path.relative_to(SRC_ROOT).as_posix()
        findings = scan_spliced_operands(path.read_text(encoding="utf-8"))
        if findings and rel not in EXEMPT_MODULES:
            found[rel] = findings

    assert {rel: len(findings) for rel, findings in found.items()} == {
        rel: count for rel, (count, _reason) in SAFE_SPLICED_COMPARISONS.items()
    }, found


@pytest.mark.parametrize(
    "source",
    [
        'QUERY = f"MATCH (n) WHERE n.{prop} > $after"\n',
        "QUERY = f\"($after = '' OR {spec['id']} > $after)\"\n",
        'QUERY = f"MATCH (n) WHERE $after < {expr}"\n',
    ],
)
def test_a_bare_spliced_operand_is_flagged(source: str) -> None:
    assert len(scan_spliced_operands(source)) == 1


def test_a_wrapped_spliced_operand_is_not_flagged() -> None:
    assert scan_spliced_operands('Q = f"MATCH (n) WHERE toString(n.{prop}) > $after"\n') == []


@pytest.mark.parametrize(
    "prop", ["ingest_key", "turn_key", "work_key", "repair_key", "assertion_id", "subject_uuid"]
)
def test_every_index_source_is_watched(prop: str) -> None:
    assert prop in WATCHED


def test_every_exempt_module_still_has_a_bare_range_comparison() -> None:
    for rel, reason in EXEMPT_MODULES.items():
        path = SRC_ROOT / rel
        assert path.exists(), f"exempt module missing: {rel} ({reason})"
        assert _scan_file(path), f"exemption no longer needed: {rel} ({reason})"


@pytest.mark.parametrize(
    "source",
    [
        'QUERY = "MATCH (n) WHERE toString(n.created_at) < $b"\n',
        'QUERY = "MATCH (n) WHERE date(n.target_date) <= date()"\n',
        'QUERY = "MATCH (n) WHERE n.created_at <> $b"\n',
        'QUERY = "MATCH (n) WHERE n.created_at -> $b"\n',
        'QUERY = "MATCH (n) WHERE $b <- n.created_at"\n',
        'def _f():\n    """MATCH (n) WHERE n.created_at < $b"""\n',
        # A toString() call wraps the hole's property, so nothing is compared bare.
        'QUERY = f"MATCH (n) WHERE toString({v}.valid_at) < $b"\n',
        # A toString() call wraps the bracketed property too.
        "QUERY = \"MATCH (n) WHERE toString(n['created_at']) < $b\"\n",
    ],
)
def test_safe_comparisons_are_not_flagged(source: str) -> None:
    assert scan_source(source) == []


def _constant_assignments(tree: ast.Module, name: str) -> list[ast.Assign]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
    ]


def test_native_stale_anchors_match_passes_the_scanner() -> None:
    """The module is exempt for its Neo4j constant; the FalkorDB one must stay clean."""
    path = SRC_ROOT / "infrastructure" / "tool_event_repository.py"
    assignments = _constant_assignments(
        ast.parse(path.read_text(encoding="utf-8")), "_STALE_ANCHORS_MATCH_NATIVE"
    )

    assert assignments, "_STALE_ANCHORS_MATCH_NATIVE not found"
    findings = [
        finding
        for assignment in assignments
        for text, lineno in _string_literals(ast.Module(body=[assignment], type_ignores=[]))
        for finding in _scan_text(_strip_cypher_comments(text), lineno, WATCHED)
    ]
    assert findings == [], findings


class _RecordingRepository:
    """Stub FalkorDBLite store: keeps every statement and returns no rows."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def execute(self, cypher: str, *, params: dict[str, object]) -> list[dict[str, object]]:
        self.calls.append((cypher, dict(params)))
        return []


def test_claim_pending_compares_lease_expiry_as_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lapsed lease is matched through toString(), never on the indexed property."""
    store = _RecordingRepository()
    repository = FalkorEvidencePublicationIntentRepository(repo=store)
    monkeypatch.setattr(
        FalkorEvidencePublicationIntentRepository, "require_activation", lambda self: None
    )

    assert repository.claim_pending(owner_id="worker-1", limit=5, lease_seconds=30) == []

    assert len(store.calls) == 1
    query, params = store.calls[0]
    assert "toString(i.lease_expires_at) <= $now" in query
    assert "lease_expires_at" in params
    assert "now" in params


def test_load_preceding_context_compares_recorded_at_as_text_and_clamps_limit() -> None:
    """Prior turns are ordered by a text comparison and the limit is capped at four."""
    store = _RecordingRepository()
    repository = FalkorTurnEvidenceRepository(store)

    assert repository.load_preceding_context("turn-2", namespace="ns", limit=99) == []

    assert len(store.calls) == 1
    query, params = store.calls[0]
    assert "toString(prior.recorded_at) < toString(current.recorded_at)" in query
    assert params["limit"] == 4
