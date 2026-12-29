"""Source guard: FalkorDB 4.22 truncates '+' text at 512 bytes; use CypherDialect.join_text."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import NamedTuple

import pytest

from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J

pytestmark = pytest.mark.unit

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "menhir"

# (relative module path, whitespace-normalised snippet around the '+', expected count) -> reason.
# Every entry must name one of the three kinds: BOUNDED, NEO4J-ONLY or NOT-TEXT.
ALLOWED: dict[tuple[str, str, int], str] = {
    (
        "infrastructure/correlation_queries_snapshots.py",
        "counts[2] + counts[4]",
        1,
    ): "NOT-TEXT: adds two edge counts.",
    (
        "infrastructure/correlation_queries_snapshots.py",
        "counts[3] + counts[5]",
        1,
    ): "NOT-TEXT: adds two edge counts.",
    (
        "infrastructure/memory_queries_erasure.py",
        r"$operation_id + '\u001f'",
        1,
    ): "BOUNDED: repair keys join a generated operation id with a unit separator.",
    (
        "infrastructure/memory_queries_erasure.py",
        r"'\u001f' + repair.view.uuid",
        1,
    ): "BOUNDED: repair keys join a generated operation id with a view uuid.",
    (
        "infrastructure/memory_queries_namespace_erase.py",
        r"$operation_id + '\u001f'",
        1,
    ): "BOUNDED: repair keys join a generated operation id with a unit separator.",
    (
        "infrastructure/memory_queries_namespace_erase.py",
        r"'\u001f' + repair.view.uuid",
        1,
    ): "BOUNDED: repair keys join a generated operation id with a view uuid.",
    (
        "infrastructure/namespace_rebuild_erase.py",
        "t.uuid + ':'",
        1,
    ): "BOUNDED: lineage entry joins a twin uuid with its publish sequence.",
    (
        "infrastructure/namespace_rebuild_erase.py",
        "':' + coalesce(toString(t.ingest_graphiti_publish_seq), '')",
        1,
    ): "BOUNDED: lineage entry joins a twin uuid with its publish sequence.",
    (
        "infrastructure/memory_queries_core.py",
        r"$operation_id + '\u001f{}\u001f'",
        1,
    ): "NEO4J-ONLY: the non-native repair-key branch; FalkorDB uses repair_key_expression.",
    (
        "infrastructure/memory_queries_core.py",
        r"'\u001f{}\u001f' + coalesce(repair.namespace, '\u0000null')",
        1,
    ): "NEO4J-ONLY: the non-native repair-key branch; FalkorDB uses repair_key_expression.",
    (
        "infrastructure/memory_queries_core.py",
        r"coalesce(repair.namespace, '\u0000null') + '\u001f'",
        1,
    ): "NEO4J-ONLY: the non-native repair-key branch; FalkorDB uses repair_key_expression.",
    (
        "infrastructure/memory_queries_core.py",
        r"'\u001f' + repair.subject_uuid",
        1,
    ): "NEO4J-ONLY: the non-native repair-key branch; FalkorDB uses repair_key_expression.",
    (
        "infrastructure/typed_assertion_write_repository.py",
        r"'TIME_ACTIVATION\u001f' + a.assertion_id",
        1,
    ): "NEO4J-ONLY: the non-native activation-key branch; FalkorDB uses repair_key_expression.",
    (
        "infrastructure/turn_evidence_repository_purge.py",
        "'scalar:' + i",
        1,
    ): "NEO4J-ONLY: the turn purge selection is Neo4j-only; FalkorDB has its own purge Cypher.",
    (
        "infrastructure/turn_evidence_repository_purge.py",
        "'event:' + i",
        1,
    ): "NEO4J-ONLY: the turn purge selection is Neo4j-only; FalkorDB has its own purge Cypher.",
    (
        "infrastructure/turn_evidence_repository_purge.py",
        r"$operation_id + '\u001f'",
        1,
    ): "NEO4J-ONLY: the turn purge statement never runs on FalkorDB.",
    (
        "infrastructure/turn_evidence_repository_purge.py",
        r"'\u001f' + repair.view.uuid",
        1,
    ): "NEO4J-ONLY: the turn purge statement never runs on FalkorDB.",
    (
        "infrastructure/cypher.py",
        "{} + 'T00:00:00Z'",
        1,
    ): "NEO4J-ONLY: memory_timestamp_cypher normalizes native datetime properties on Neo4j only.",
    (
        "infrastructure/cypher.py",
        "replace({}, ' ', 'T') + 'Z'",
        1,
    ): "NEO4J-ONLY: memory_timestamp_cypher normalizes native datetime properties on Neo4j only.",
    (
        "infrastructure/structural_anchoring.py",
        "'/' + candidate",
        1,
    ): "NEO4J-ONLY: structural anchoring runs on the Neo4j repository only.",
    (
        "infrastructure/structural_anchoring.py",
        "'Memory linked to code file: ' + struct.structure_path",
        1,
    ): "NEO4J-ONLY: structural anchoring runs on the Neo4j repository only.",
    (
        "infrastructure/verifier_repository.py",
        "'verifier value changed to ' + $display",
        1,
    ): "NEO4J-ONLY: the verifier repository is the Neo4j implementation; FalkorDB has its own.",
    (
        "infrastructure/work_artifact_repository.py",
        "trim(coalesce(s.locator_repository, '')) + '|'",
        1,
    ): "NEO4J-ONLY: WorkArtifactRepository is the Neo4j implementation.",
    (
        "infrastructure/work_artifact_repository.py",
        "'|' + coalesce(s.medium, 'markdown')",
        1,
    ): "NEO4J-ONLY: WorkArtifactRepository is the Neo4j implementation.",
    (
        "infrastructure/work_artifact_repository.py",
        "coalesce(s.medium, 'markdown') + '|'",
        1,
    ): "NEO4J-ONLY: WorkArtifactRepository is the Neo4j implementation.",
    (
        "infrastructure/work_artifact_repository.py",
        "'|' + trim(coalesce(s.locator_path, ''))",
        1,
    ): "NEO4J-ONLY: WorkArtifactRepository is the Neo4j implementation.",
    (
        "domain/todo_location.py",
        "'/' + {}",
        1,
    ): "NEO4J-ONLY: the default suffix is only for Neo4j; FalkorDB passes join_text.",
    (
        "infrastructure/memory_queries_flagged.py",
        "coalesce(n.subject_display, '') + ' '",
        1,
    ): "NEO4J-ONLY: the typed_assertion preview spec is replaced by dialect.join_text before use.",
    (
        "infrastructure/memory_queries_flagged.py",
        "' ' + coalesce(n.attribute, '')",
        1,
    ): "NEO4J-ONLY: the typed_assertion preview spec is replaced by dialect.join_text before use.",
    (
        "infrastructure/memory_queries_flagged.py",
        "coalesce(n.attribute, '') + ' = '",
        1,
    ): "NEO4J-ONLY: the typed_assertion preview spec is replaced by dialect.join_text before use.",
    (
        "infrastructure/memory_queries_flagged.py",
        "' = ' + coalesce(toString(n.value), '')",
        1,
    ): "NEO4J-ONLY: the typed_assertion preview spec is replaced by dialect.join_text before use.",
    (
        "infrastructure/correlation_queries_merge.py",
        "'a' + $mention_sep",
        1,
    ): "NEO4J-ONLY: the reduce token builder is the non-native branch; FalkorDB uses string.join.",
    (
        "infrastructure/correlation_queries_merge.py",
        "'s' + $mention_sep",
        1,
    ): "NEO4J-ONLY: the reduce token builder is the non-native branch; FalkorDB uses string.join.",
    (
        "infrastructure/correlation_queries_merge.py",
        "$mention_sep + ep.uuid",
        1,
    ): "NEO4J-ONLY: the reduce token builder is the non-native branch; FalkorDB uses string.join.",
    (
        "infrastructure/correlation_queries_merge.py",
        "$mention_sep + sp.uuid",
        1,
    ): "NEO4J-ONLY: the reduce token builder is the non-native branch; FalkorDB uses string.join.",
    (
        "infrastructure/correlation_queries_merge.py",
        "$mention_sep + sf",
        2,
    ): "NEO4J-ONLY: the reduce token builder is the non-native branch; FalkorDB uses string.join.",
    (
        "infrastructure/correlation_queries_merge.py",
        "tok + $mention_sep",
        2,
    ): "NEO4J-ONLY: the reduce token builder is the non-native branch; FalkorDB uses string.join.",
    (
        "infrastructure/consolidation_queries_decay.py",
        "type(incident) + '|'",
        1,
    ): "NEO4J-ONLY: the Neo4j decay query; FalkorDB runs _consolidation_cypher_decay.",
    (
        "infrastructure/consolidation_queries_decay.py",
        "'|' + CASE",
        1,
    ): "NEO4J-ONLY: the Neo4j decay query; FalkorDB runs _consolidation_cypher_decay.",
    (
        "infrastructure/consolidation_queries_decay.py",
        "END + '|'",
        1,
    ): "NEO4J-ONLY: the Neo4j decay query; FalkorDB runs _consolidation_cypher_decay.",
    (
        "infrastructure/consolidation_queries_decay.py",
        "'|' + coalesce(peer.uuid, peer.name, elementId(peer))",
        1,
    ): "NEO4J-ONLY: the Neo4j decay query; FalkorDB runs _consolidation_cypher_decay.",
    (
        "infrastructure/memory_queries_derived.py",
        "acc + {}",
        1,
    ): "NEO4J-ONLY: the reduce text join is the non-native branch; FalkorDB uses string.join.",
    (
        "infrastructure/memory_queries_derived.py",
        "{} + p",
        1,
    ): "NEO4J-ONLY: the reduce text join is the non-native branch; FalkorDB uses string.join.",
    (
        "infrastructure/memory_queries_erasure.py",
        "$erased_uuids + rc_uuids",
        1,
    ): "NOT-TEXT: list concatenation of the erased and raw-capture uuid lists.",
    (
        "infrastructure/memory_queries_derived.py",
        "$erased_uuids + entities_deleted_uuids",
        1,
    ): "NOT-TEXT: list concatenation of the erased and deleted uuid lists.",
}

_IDENT = r"[A-Za-z_]\w*"
_LEFT_IDENT_RE = re.compile(rf"{_IDENT}(?:\.{_IDENT})*$")
_RIGHT_IDENT_RE = re.compile(rf"{_IDENT}(?:\.{_IDENT})*")
_PARAM_RE = re.compile(rf"\${_IDENT}")
_LEFT_PARAM_RE = re.compile(rf"\${_IDENT}$")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_LEFT_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?$")
_CYPHER_KEYWORD_RE = re.compile(
    r"\b(?:MATCH|WHERE|RETURN|MERGE|CREATE|UNWIND|OPTIONAL|CALL|SET|DELETE|DETACH|"
    r"FOREACH|WITH|CASE|WHEN|THEN|ELSE|END|AS|ORDER|LIMIT|DISTINCT|STARTS|ENDS|CONTAINS)\b"
)
_REGEX_HINT_RE = re.compile(r"(?:\\[dwsbDWS]|\(\?:|\(\?P<|\[\^|\\\\)")
_STRUCTURAL_KINDS = frozenset({"prop", "param", "call", "hole"})
_NON_TEXT_CALLS = frozenset(
    {
        "count",
        "size",
        "sum",
        "avg",
        "min",
        "max",
        "collect",
        "datetime",
        "date",
        "timestamp",
        "duration",
        "toInteger",
        "toFloat",
        "abs",
        "round",
        "floor",
        "ceil",
    }
)


class Finding(NamedTuple):
    line: int
    snippet: str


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
        if isinstance(node, ast.JoinedStr):
            rendered = _render(node)
            if rendered is not None:
                found.append((rendered, node.lineno))
            for value in node.values:
                if isinstance(value, ast.FormattedValue):
                    visit(value.value)
                    if value.format_spec is not None:
                        visit(value.format_spec)
            return
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            rendered = _render(node)
            if rendered is not None:
                found.append((rendered, node.lineno))
                return
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return found


def _strip_cypher_comments(text: str) -> str:
    """Drop // comments (outside quotes) only in Cypher-looking text, keeping line numbers."""
    if not _CYPHER_KEYWORD_RE.search(text):
        return text
    stripped_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        quote = ""
        cut: int | None = None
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
                cut = i
                break
            i += 1
        if cut is not None:
            ending = line[len(line.rstrip("\r\n")) :]
            line = line[:cut].rstrip() + ending
        stripped_lines.append(line)
    return "".join(stripped_lines)


def _is_escaped(text: str, index: int) -> bool:
    count = 0
    i = index - 1
    while i >= 0 and text[i] == "\\":
        count += 1
        i -= 1
    return count % 2 == 1


def _quoted_literal_end(text: str) -> str | None:
    quote = text[-1]
    for i in range(len(text) - 2, -1, -1):
        if text[i] == quote and not _is_escaped(text, i):
            return text[i:]
    return None


def _quoted_literal_start(text: str) -> str | None:
    quote = text[0]
    for i in range(1, len(text)):
        if text[i] == quote and not _is_escaped(text, i):
            return text[: i + 1]
    return None


def _matching_open(text: str, close_idx: int, open_ch: str, close_ch: str) -> int | None:
    stack: list[int] = []
    quote = ""
    i = 0
    while i <= close_idx:
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
        elif ch == open_ch:
            stack.append(i)
        elif ch == close_ch:
            if not stack:
                return None
            opened = stack.pop()
            if i == close_idx:
                return opened
        i += 1
    return None


def _matching_close(text: str, open_idx: int, open_ch: str, close_ch: str) -> int | None:
    depth = 0
    quote = ""
    i = open_idx
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _left_operand(text: str) -> tuple[str, str] | None:
    s = text.rstrip()
    if not s:
        return None
    if s.endswith("{}"):
        return ("hole", "{}")
    if s[-1] in ("'", '"'):
        literal = _quoted_literal_end(s)
        return ("literal", literal) if literal is not None else None
    if s[-1] == ")":
        open_idx = _matching_open(s, len(s) - 1, "(", ")")
        if open_idx is None:
            return ("paren_close", ")")
        match = _LEFT_IDENT_RE.search(s[:open_idx])
        if match is None:
            return ("paren_close", ")")
        full = s[match.start() :]
        if len(full) > 60:
            return ("call", f"{match.group(0)}(...)")
        return ("call", full)
    if s[-1] == "]":
        open_idx = _matching_open(s, len(s) - 1, "[", "]")
        if open_idx is not None:
            match = _LEFT_IDENT_RE.search(s[:open_idx])
            if match is not None:
                full = s[match.start() :]
                if len(full) > 60:
                    return ("prop", f"{match.group(0)}[...]")
                return ("prop", full)
        return ("bracket_close", "]")
    if s[-1] == "(":
        return ("paren_open", "(")
    match = _LEFT_PARAM_RE.search(s)
    if match is not None:
        return ("param", match.group(0))
    match = _LEFT_IDENT_RE.search(s)
    if match is not None:
        chain = match.group(0)
        return ("prop" if "." in chain else "ident", chain)
    match = _LEFT_NUMBER_RE.search(s)
    if match is not None:
        return ("number", match.group(0))
    return None


def _right_operand(text: str) -> tuple[str, str] | None:
    s = text.lstrip()
    if not s:
        return None
    if s.startswith("{}"):
        return ("hole", "{}")
    if s[0] in ("'", '"'):
        literal = _quoted_literal_start(s)
        return ("literal", literal) if literal is not None else None
    if s[0] == "$":
        match = _PARAM_RE.match(s)
        return ("param", match.group(0)) if match is not None else None
    if s[0] == "[":
        return ("bracket_open", "[")
    if s[0] == "(":
        return ("paren_open", "(")
    match = _RIGHT_IDENT_RE.match(s)
    if match is not None:
        chain = match.group(0)
        end = match.end()
        if end < len(s) and s[end] == "(":
            close = _matching_close(s, end, "(", ")")
            if close is not None:
                full = s[: close + 1]
                if len(full) > 60:
                    return ("call", f"{chain}(...)")
                return ("call", full)
        if end < len(s) and s[end] == "[":
            close = _matching_close(s, end, "[", "]")
            if close is not None:
                full = s[: close + 1]
                if len(full) > 60:
                    return ("prop", f"{chain}[...]")
                return ("prop", full)
        return ("prop" if "." in chain else "ident", chain)
    match = _NUMBER_RE.match(s)
    if match is not None:
        return ("number", match.group(0))
    return None


def _plus_positions(text: str) -> list[int]:
    """Positions of '+' outside Cypher string literals, ignoring escapes and '++'."""
    positions: list[int] = []
    quote = ""
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "+":
            previous = text[i - 1] if i > 0 else ""
            following = text[i + 1] if i + 1 < len(text) else ""
            if previous not in ("+", "\\") and following != "+":
                positions.append(i)
        i += 1
    return positions


def _outside_quotes(text: str) -> str:
    """Text with Cypher quoted literals blanked out, preserving newlines."""
    out: list[str] = []
    quote = ""
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                out.append("  ")
                i += 2
                continue
            if ch == quote:
                quote = ""
            out.append("\n" if ch == "\n" else " ")
        elif ch in ("'", '"'):
            quote = ch
            out.append(" ")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _looks_like_regex(text: str) -> bool:
    outside = _outside_quotes(text)
    if _REGEX_HINT_RE.search(outside):
        return True
    return not _CYPHER_KEYWORD_RE.search(text) and bool(_REGEX_HINT_RE.search(text))


def _is_non_text_call(kind: str, token: str) -> bool:
    if kind != "call":
        return False
    name = token.split("(", 1)[0]
    if name in _NON_TEXT_CALLS:
        return True
    if name == "coalesce" and "[]" in token:
        return True
    return any(marker in token for marker in ("duration(", "toInteger(", "toFloat("))


def _is_candidate(
    left: tuple[str, str] | None, right: tuple[str, str] | None, text: str
) -> bool:
    if left is None or right is None:
        return False
    left_kind, left_token = left
    right_kind, right_token = right
    if left_kind == "paren_open":
        return False
    if left_kind == "bracket_close" or right_kind == "bracket_open":
        return False
    if left_kind == "ident" and right_kind == "ident":
        return False
    if _is_non_text_call(left_kind, left_token) or _is_non_text_call(right_kind, right_token):
        return False
    if left_kind == "number" or right_kind == "number":
        other = right_kind if left_kind == "number" else left_kind
        if other != "literal":
            return False
    cypher_looking = bool(_CYPHER_KEYWORD_RE.search(text))
    if not cypher_looking:
        strong = {"literal", "param", "prop", "call", "hole"}
        if left_kind == "hole" and right_kind not in strong - {"hole"}:
            return False
        if right_kind == "hole" and left_kind not in strong - {"hole"}:
            return False
        if left_kind not in _STRUCTURAL_KINDS and right_kind not in _STRUCTURAL_KINDS:
            return False
    return True


def _visible(text: str) -> str:
    return "".join(
        f"\\u{ord(ch):04x}" if (ord(ch) < 0x20 and ch not in "\n\r\t") or ord(ch) == 0x7F else ch
        for ch in text
    )


def _snippet(left: str, right: str) -> str:
    return " ".join(_visible(f"{left} + {right}").split())


def scan_source(source: str) -> list[Finding]:
    """Find Cypher-looking '+' joins in string literals and f-string literal pieces."""
    findings: list[Finding] = []
    for text, lineno in _string_literals(ast.parse(source)):
        clean = _strip_cypher_comments(text)
        if _looks_like_regex(clean):
            continue
        for pos in _plus_positions(clean):
            left = _left_operand(clean[:pos])
            right = _right_operand(clean[pos + 1 :])
            if not _is_candidate(left, right, clean):
                continue
            assert left is not None and right is not None
            findings.append(
                Finding(
                    lineno + clean.count("\n", 0, pos),
                    _snippet(left[1], right[1]),
                )
            )
    return findings


def _problem(rel: str, finding: Finding) -> str:
    return (
        f"src/menhir/{rel}:{finding.line}: Cypher text join `{finding.snippet}` "
        "is not allowlisted; use CypherDialect.join_text(parts) instead of '+'."
    )


def _module_paths() -> list[Path]:
    return sorted(SRC_ROOT.rglob("*.py"))


def _scan_module(rel: str) -> list[Finding]:
    return scan_source((SRC_ROOT / rel).read_text(encoding="utf-8"))


def test_neo4j_join_text_keeps_a_plain_plus_chain() -> None:
    assert NEO4J.join_text(["n.name", "'|'", "n.summary"]) == "n.name + '|' + n.summary"
    assert (
        NEO4J.join_text(["'scalar:'", "coalesce(n.id, '')", "n.updated_at"])
        == "'scalar:' + coalesce(n.id, '') + n.updated_at"
    )


def test_falkor_join_text_guards_a_nullable_part() -> None:
    assert FALKOR.join_text(["n.name", "'|'", "n.summary"]) == (
        "string.join(CASE WHEN n.name IS NULL OR n.summary IS NULL THEN null "
        "ELSE [n.name, '|', n.summary] END, '')"
    )


def test_falkor_join_text_does_not_guard_literals_or_coalesce() -> None:
    assert FALKOR.join_text(["'a'", "coalesce(x, 'fallback')"]) == (
        "string.join(['a', coalesce(x, 'fallback')], '')"
    )
    assert FALKOR.join_text(["'a'", "coalesce(x, '')", "y"]) == (
        "string.join(CASE WHEN y IS NULL THEN null ELSE ['a', coalesce(x, ''), y] END, '')"
    )


@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
def test_stale_project_references_compare_the_whole_joined_key(engine: str) -> None:
    """FalkorDB binds ``IN`` tighter than ``+``, so the joined key is bracketed before it."""
    from menhir.infrastructure.structure_queries import StructureGraphWriter

    statements: list[str] = []

    class Store:
        cypher_engine = engine

        def execute(self, query: str, params: dict[str, object]) -> list[dict[str, int]]:
            statements.append(query)
            return [{"deleted": 0}]

    StructureGraphWriter(Store())._delete_stale_project_call_edges("p", [], "pid")
    key = (FALKOR if engine == "falkor" else NEO4J).join_text(
        ["coalesce(toString(r.mechanism), '')", "':'", "coalesce(toString(target.structure_project), '')"]
    )
    assert statements
    assert all(f"NOT (({key}) IN $keep)" in statement for statement in statements)


def test_no_unlisted_unbounded_text_joins() -> None:
    allowed = {
        (rel, snippet): (count, reason)
        for (rel, snippet, count), reason in ALLOWED.items()
    }
    found: dict[tuple[str, str], list[Finding]] = {}
    for path in _module_paths():
        rel = path.relative_to(SRC_ROOT).as_posix()
        for finding in scan_source(path.read_text(encoding="utf-8")):
            found.setdefault((rel, finding.snippet), []).append(finding)

    problems: list[str] = []
    for (rel, snippet), findings in sorted(found.items()):
        allowance = allowed.get((rel, snippet))
        if allowance is None:
            problems.extend(_problem(rel, finding) for finding in findings)
            continue
        count, _reason = allowance
        if len(findings) > count:
            problems.extend(_problem(rel, finding) for finding in findings[count:])
    assert problems == [], "\n".join(problems)


def test_allowlist_entries_match_the_scanned_hits_exactly() -> None:
    counts: dict[tuple[str, str], int] = {}
    for path in _module_paths():
        rel = path.relative_to(SRC_ROOT).as_posix()
        for finding in scan_source(path.read_text(encoding="utf-8")):
            key = (rel, finding.snippet)
            counts[key] = counts.get(key, 0) + 1
    problems = [
        f"src/menhir/{rel}: `{snippet}` expected {expected} hit(s), found "
        f"{counts.get((rel, snippet), 0)} ({reason})"
        for (rel, snippet, expected), reason in sorted(ALLOWED.items())
        if counts.get((rel, snippet), 0) != expected
    ]
    assert problems == [], "\n".join(problems)


def test_every_allowlist_entry_states_a_reason_kind() -> None:
    kinds = ("BOUNDED:", "NEO4J-ONLY:", "NOT-TEXT:")
    for key, reason in ALLOWED.items():
        assert reason.startswith(kinds), (key, reason)


def test_detector_reports_an_open_bare_fragment_join() -> None:
    findings = scan_source("QUERY = \"n.name + '|' + n.summary\"\n")
    assert [finding.snippet for finding in findings] == ["n.name + '|'", "'|' + n.summary"]
    messages = [_problem("<bare-fragment>", finding) for finding in findings]
    assert all("join_text" in message for message in messages)
    assert all(":1:" in message for message in messages)


def test_detector_reports_an_open_join_in_a_multiline_query() -> None:
    source = (
        'QUERY = f"""\n'
        "MATCH (n:Entity)\n"
        "WHERE n.uuid = $id\n"
        "RETURN n.name\n"
        "       + '|'\n"
        "       + n.summary AS label\n"
        '"""\n'
    )
    findings = scan_source(source)
    assert [finding.snippet for finding in findings] == ["n.name + '|'", "'|' + n.summary"]
    assert [finding.line for finding in findings] == [5, 6]
    messages = [_problem("<multiline-query>", finding) for finding in findings]
    assert all("join_text" in message for message in messages)
    assert {finding.line for finding in findings} == {5, 6}


def test_detector_reports_nothing_for_falkor_join_text_output() -> None:
    expression = FALKOR.join_text(["n.name", "'|'", "n.summary"])
    assert "+" not in expression
    assert scan_source(f"QUERY = {expression!r}\n") == []
