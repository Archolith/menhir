"""Static E4 guard: FalkorDB 6 query shapes that lose rows, and their allowed exceptions.

FalkorDB 6 loses rows for two query shapes. This module walks every string constant and f-string in
``src/menhir`` with ``ast`` and checks the rendered Cypher statically, offline:

* SPLIT MATCH: a plain one-node ``MATCH`` followed by a plain ``MATCH`` that travels from that same
  node variable through a relationship to a node variable not yet bound.
* RELATIONSHIP-FILTERED PATTERN LIST: a pattern comprehension whose ``WHERE`` reads its relationship
  variable, followed by another pattern comprehension in the same ``WITH``/``RETURN`` projection.

``find_split_matches`` and ``find_rel_filtered_lists`` are text heuristics over one statement, not
Cypher parsers. ``//`` comments and string literals are stripped first, f-string values become the
word ``placeholder``, and implicit or ``+`` concatenated literals are folded. Self-tests pin every
bad shape and the correct forms; the git tests prove the guard catches the pre-fix text.

An allowed exception is a module-level ``ALLOWED`` entry keyed by
``(relative file path, enclosing function name)`` with a reason. An entry that matches nothing fails
the test as unused.
"""

from __future__ import annotations

import ast
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SRC = _ROOT / "src" / "menhir"

#: (relative path from the repo root, enclosing function name) -> why the shape is allowed.
ALLOWED: dict[tuple[str, str], str] = {
    (
        "src/menhir/infrastructure/neo4j_backend/pending_reads.py",
        "fetch_candidate_provenance",
    ): "Neo4j-only backend module; this statement never runs on FalkorDB (falkor_backend has its own).",
}


def _strip_literals_and_comments(text: str) -> str:
    """Cypher text with ``//`` comments and quoted string literals replaced by spaces."""
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "/" and i + 1 < len(text) and text[i + 1] == "/":
            i += 2
            while i < len(text) and text[i] not in "\r\n":
                i += 1
            out.append(" ")
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            while i < len(text):
                if text[i] == "\\":
                    i += 2
                elif text[i] == quote:
                    i += 1
                    break
                else:
                    i += 1
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _match_close(text: str, start: int) -> int:
    """Index of the bracket closing ``text[start]`` (``len(text)`` when unbalanced)."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = [pairs[text[start]]]
    for i in range(start + 1, len(text)):
        ch = text[i]
        if ch in pairs:
            stack.append(pairs[ch])
        elif stack and ch == stack[-1]:
            stack.pop()
            if not stack:
                return i
    return len(text)


def _top_level_index(text: str, pattern: str) -> int:
    """First index of regex ``pattern`` in ``text`` outside any bracket, or -1."""
    depth = 0
    rx = re.compile(pattern)
    for i, ch in enumerate(text):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth == 0 and rx.match(text, i):
            return i
    return -1


def _split_top_level_commas(text: str) -> list[str]:
    """Comma-separated pieces at bracket depth zero, stripped, empty pieces dropped."""
    parts: list[str] = []
    start = 0
    depth = 0
    for i, ch in enumerate(text):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return [part.strip() for part in parts if part.strip()]


_CLAUSE_RE = re.compile(
    r"(?:OPTIONAL\s+MATCH|DETACH\s+DELETE|ORDER\s+BY|ON\s+MATCH|ON\s+CREATE|"
    r"UNWIND|MATCH|WITH|RETURN|WHERE|CREATE|MERGE|DELETE|SET|REMOVE|LIMIT|SKIP|"
    r"UNION|CALL|YIELD|FOREACH|USING)\b"
)


def _clause_tokens(text: str) -> list[tuple[int, int, str, int]]:
    """``(start, end, uppercase kind, brace depth)`` for each clause keyword."""
    tokens: list[tuple[int, int, str, int]] = []
    paren = bracket = brace = 0
    i = 0
    while i < len(text):
        ch = text[i]
        left_ok = i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")
        if not paren and not bracket and left_ok and ch.isalpha():
            match = _CLAUSE_RE.match(text, i)
            if match:
                kind = " ".join(match.group(0).split())
                if kind not in ("ON MATCH", "ON CREATE"):
                    tokens.append((i, match.end(), kind, brace))
                i = match.end()
                continue
        if ch == "(":
            paren += 1
        elif ch == ")":
            paren = max(0, paren - 1)
        elif ch == "[":
            bracket += 1
        elif ch == "]":
            bracket = max(0, bracket - 1)
        elif ch == "{":
            brace += 1
        elif ch == "}":
            brace = max(0, brace - 1)
        i += 1
    return tokens


def _cut_at_scope_close(text: str, depth: int) -> str:
    """Cut a subquery clause at the ``}`` closing its brace scope."""
    if depth <= 0:
        return text
    paren = bracket = 0
    level = depth
    for i, ch in enumerate(text):
        if ch == "(":
            paren += 1
        elif ch == ")":
            paren = max(0, paren - 1)
        elif ch == "[":
            bracket += 1
        elif ch == "]":
            bracket = max(0, bracket - 1)
        elif not paren and not bracket:
            if ch == "{":
                level += 1
            elif ch == "}":
                level -= 1
                if level < depth:
                    return text[:i]
    return text


@dataclass(frozen=True)
class _Path:
    """One comma-separated path of a MATCH pattern."""

    nodes: tuple[str | None, ...]
    rels: tuple[str, ...]
    connected: tuple[bool, ...]


def _node_var(content: str) -> str | None:
    match = re.match(r"\s*([A-Za-z_]\w*)", content)
    return match.group(1) if match else None


def _rel_var(content: str) -> str | None:
    match = re.match(r"\s*([A-Za-z_]\w*)", content)
    return match.group(1) if match else None


def _parse_pattern(pattern: str) -> list[_Path]:
    """Parse the node and relationship variables of each top-level path in *pattern*."""
    paths: list[_Path] = []
    for path_text in _split_top_level_commas(pattern):
        nodes: list[str | None] = []
        rels: list[str] = []
        spans: list[tuple[int, int]] = []
        i = 0
        while i < len(path_text):
            ch = path_text[i]
            if ch == "(":
                close = _match_close(path_text, i)
                nodes.append(_node_var(path_text[i + 1:close]))
                spans.append((i, close))
                i = close + 1
                continue
            if ch == "[":
                close = _match_close(path_text, i)
                var = _rel_var(path_text[i + 1:close])
                if var:
                    rels.append(var)
                i = close + 1
                continue
            i += 1
        gaps = tuple(
            any(c in "-<>[]" for c in path_text[spans[k][1] + 1:spans[k + 1][0]])
            for k in range(len(spans) - 1)
        )
        if nodes or rels:
            paths.append(_Path(tuple(nodes), tuple(rels), gaps))
    return paths


def _unwind_var(clause_text: str) -> str | None:
    match = re.search(r"\bAS\s+([A-Za-z_]\w*)\s*$", clause_text, re.IGNORECASE)
    return match.group(1) if match else None


def _with_bindings(clause_text: str, previous: set[str]) -> set[str]:
    """Variables a ``WITH`` projection carries into the next clause."""
    text = clause_text.strip()
    if text.upper().startswith("DISTINCT "):
        text = text[len("DISTINCT "):]
    bound: set[str] = set()
    for item in _split_top_level_commas(text):
        if item == "*":
            bound |= previous
            continue
        alias = re.search(r"\bAS\s+([A-Za-z_]\w*)\s*$", item, re.IGNORECASE)
        if alias:
            bound.add(alias.group(1))
            continue
        bare = re.fullmatch(r"([A-Za-z_]\w*)", item)
        if bare:
            bound.add(bare.group(1))
    return bound


def find_split_matches(text: str) -> list[str]:
    """Plain one-node ``MATCH`` then a travelling ``MATCH`` from it to an unbound node."""
    clean = _strip_literals_and_comments(text)
    if "MATCH" not in clean:
        return []
    tokens = _clause_tokens(clean)
    states: dict[int, dict[str, set[str]]] = {}
    hits: list[str] = []
    for index, (start, end, kind, depth) in enumerate(tokens):
        for deeper in [d for d in states if d > depth]:
            del states[deeper]
        state = states.setdefault(depth, {"bound": set(), "pending": set()})
        clause_end = tokens[index + 1][0] if index + 1 < len(tokens) else len(clean)
        clause = _cut_at_scope_close(clean[end:clause_end], depth)
        if kind == "UNION":
            state["bound"].clear()
            state["pending"].clear()
            continue
        if kind == "UNWIND":
            var = _unwind_var(clause)
            if var:
                state["bound"].add(var)
            continue
        if kind == "WITH":
            state["pending"].clear()
            state["bound"] = _with_bindings(clause, state["bound"])
            continue
        if kind == "RETURN":
            state["pending"].clear()
            continue
        if kind in ("MATCH", "OPTIONAL MATCH", "CREATE", "MERGE"):
            using = _top_level_index(clause, r"\bUSING\b")
            pattern = clause if using < 0 else clause[:using]
            paths = _parse_pattern(pattern)
            bound_before = set(state["bound"])
            if kind == "MATCH":
                for path in paths:
                    if len(paths) == 1 and len(path.nodes) == 1 and not path.rels:
                        if path.nodes[0]:
                            state["pending"].add(path.nodes[0])
                        continue
                    _record_travel(path, state, bound_before, start, hits)
            if kind in ("MATCH", "OPTIONAL MATCH", "CREATE", "MERGE"):
                for path in paths:
                    for var in path.nodes:
                        if var:
                            state["bound"].add(var)
                    state["bound"].update(path.rels)
    return hits


def _record_travel(
    path: _Path,
    state: dict[str, set[str]],
    bound_before: set[str],
    position: int,
    hits: list[str],
) -> None:
    """Flag *path* when it leaves a pending node for a not-yet-bound node."""
    first = path.nodes[0]
    if first not in state["pending"] or not path.connected:
        return
    for index in range(1, len(path.nodes)):
        if not path.connected[index - 1]:
            break
        target = path.nodes[index]
        if target is not None and target not in bound_before:
            hits.append(
                f"split MATCH at offset {position}: MATCH binds {first}, "
                f"later MATCH travels to unbound {target}"
            )
            return


@dataclass(frozen=True)
class _Comprehension:
    """One ``[ pattern WHERE predicate | expression ]`` pattern comprehension."""

    start: int
    end: int
    pattern: str
    predicate: str
    rel_vars: tuple[str, ...]


def _pattern_comprehensions(segment: str) -> list[_Comprehension]:
    found: list[_Comprehension] = []
    for i, ch in enumerate(segment):
        if ch != "[":
            continue
        close = _match_close(segment, i)
        content = segment[i + 1:close]
        if not content.lstrip().startswith("("):
            continue
        bar = _top_level_index(content, r"\|")
        if bar < 0:
            continue
        pattern_part = content[:bar]
        where = _top_level_index(pattern_part, r"\bWHERE\b")
        if where < 0:
            pattern, predicate = pattern_part, ""
        else:
            pattern, predicate = pattern_part[:where], pattern_part[where + 6:]
        rel_vars = tuple(
            dict.fromkeys(var for path in _parse_pattern(pattern) for var in path.rels)
        )
        found.append(_Comprehension(i, close, pattern, predicate, rel_vars))
    return found


def _reads_identifier(text: str, name: str) -> bool:
    """Whether *text* mentions variable *name* not as a property, parameter, or suffix."""
    for match in re.finditer(rf"(?<![\w.$]){re.escape(name)}(?!\w)", text):
        if match.start() > 0 and text[match.start() - 1] == ".":
            continue
        return True
    return False


def find_rel_filtered_lists(text: str) -> list[str]:
    """Relationship-filtered pattern comprehensions followed by another in the projection."""
    clean = _strip_literals_and_comments(text)
    if "[(" not in clean.replace(" ", ""):
        return []
    tokens = _clause_tokens(clean)
    hits: list[str] = []
    for index, (_start, end, kind, depth) in enumerate(tokens):
        if kind not in ("WITH", "RETURN"):
            continue
        clause_end = tokens[index + 1][0] if index + 1 < len(tokens) else len(clean)
        segment = _cut_at_scope_close(clean[end:clause_end], depth)
        comps = _pattern_comprehensions(segment)
        for comp in comps:
            filtered = any(_reads_identifier(comp.predicate, var) for var in comp.rel_vars)
            if filtered and any(other.start > comp.start for other in comps):
                hits.append(
                    f"relationship-filtered list [{comp.pattern.strip()} ...] "
                    "is followed by another pattern comprehension in the same projection"
                )
    return hits


@dataclass(frozen=True)
class _Occurrence:
    """A MATCH-bearing literal and the function that encloses it."""

    path: str
    function: str
    line: int
    text: str


def _string_value(node: ast.AST) -> str | None:
    """Literal text of a string constant, f-string, or ``+`` concatenation of them."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                parts.append("placeholder")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _string_value(node.left)
        right = _string_value(node.right)
        if left is not None and right is not None:
            return left + right
        # ``helper(...) + "..."``: the computed part is a neutral word, the literal stays.
        if left is not None or right is not None:
            return (left if left is not None else " placeholder ") + (
                right if right is not None else " placeholder "
            )
    return None


def _is_cypher(text: str) -> bool:
    """A literal with MATCH, or the tail of a statement built from a helper (lists + projection)."""
    if "MATCH" in text:
        return True
    return bool(re.search(r"\[\s*\(", text) and re.search(r"\b(?:WITH|RETURN)\b", text))


def _source_occurrences(source: str, path: str = "<string>") -> list[_Occurrence]:
    """Every MATCH-bearing literal in *source*, with its nearest enclosing function name."""
    tree = ast.parse(source)
    found: list[_Occurrence] = []

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.BinOp):
            text = _string_value(node)
            if text is not None:
                if _is_cypher(text):
                    found.append(_Occurrence(path, function, node.lineno, text))
                return
        if isinstance(node, (ast.Constant, ast.JoinedStr)):
            text = _string_value(node)
            if text is not None and _is_cypher(text):
                found.append(_Occurrence(path, function, node.lineno, text))
            return
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, "<module>")
    return found


def _first_lines(text: str, count: int = 6) -> str:
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines[:count])


def _scan_src() -> tuple[list[tuple[_Occurrence, str, list[str]]], set[tuple[str, str]]]:
    findings: list[tuple[_Occurrence, str, list[str]]] = []
    used: set[tuple[str, str]] = set()
    for file_path in sorted(_SRC.rglob("*.py")):
        relative = file_path.relative_to(_ROOT).as_posix()
        try:
            source = file_path.read_text(encoding="utf-8")
        except OSError:
            continue
        for occurrence in _source_occurrences(source, relative):
            for label, checker in (
                ("split MATCH", find_split_matches),
                ("relationship-filtered pattern list", find_rel_filtered_lists),
            ):
                hits = checker(occurrence.text)
                if not hits:
                    continue
                key = (occurrence.path, occurrence.function)
                if key in ALLOWED:
                    used.add(key)
                    continue
                findings.append((occurrence, label, hits))
    return findings, used


def _format_finding(occurrence: _Occurrence, label: str, hits: list[str]) -> str:
    return (
        f"{occurrence.path}:{occurrence.line} in {occurrence.function} [{label}]\n"
        f"  " + "\n  ".join(hits) + "\n"
        f"  statement:\n    " + _first_lines(occurrence.text).replace("\n", "\n    ")
    )


def _git_show(commit: str, path: str) -> str:
    try:
        result = subprocess.run(
            ["git", "show", f"{commit}:{path}"],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:  # git is not installed
        pytest.skip(f"git unavailable: {exc}")
    if result.returncode != 0:
        pytest.skip(f"{commit}:{path} unavailable: {result.stderr.strip()}")
    return result.stdout


# -- self-tests for the split-MATCH checker ----------------------------------------------------


def test_split_match_checker_flags_after_unwind() -> None:
    bad = """
        UNWIND $paths AS path
        MATCH (f:Entity {structure_path: path})
        WHERE f.structure_role = 'file'
        MATCH (f)-[:DEFINES]->(sym:Entity {structure_role: 'symbol'})
        RETURN sym
    """
    assert find_split_matches(bad)


def test_split_match_checker_flags_standalone_single_node_start() -> None:
    bad = "MATCH (f:Entity {id: $id}) MATCH (f)-[:DEFINES]->(s:Entity) RETURN s"
    assert find_split_matches(bad)


def test_split_match_checker_flags_after_with_row_source() -> None:
    bad = (
        "WITH $names AS names UNWIND names AS name "
        "MATCH (f:Entity {name: name}) "
        "MATCH (f)<-[:IMPORTS]-(i:Entity) RETURN i"
    )
    assert find_split_matches(bad)


def test_split_match_checker_accepts_one_match_path() -> None:
    good = """
        UNWIND $paths AS path
        MATCH (f:Entity {structure_path: path})-[:DEFINES]->(sym:Entity {structure_role: 'symbol'})
        WHERE sym.symbol_kind <> 'class'
        RETURN sym
    """
    assert find_split_matches(good) == []


def test_split_match_checker_accepts_with_between() -> None:
    good = """
        UNWIND $paths AS path
        MATCH (f:Entity {structure_path: path})
        WITH f
        MATCH (f)-[:DEFINES]->(sym:Entity {structure_role: 'symbol'})
        RETURN sym
    """
    assert find_split_matches(good) == []


def test_split_match_checker_accepts_optional_match_second() -> None:
    good = """
        UNWIND $paths AS path
        MATCH (f:Entity {structure_path: path})
        OPTIONAL MATCH (f)-[:DEFINES]->(sym:Entity)
        RETURN sym
    """
    assert find_split_matches(good) == []


def test_split_match_checker_accepts_optional_match_first() -> None:
    good = """
        UNWIND $paths AS path
        OPTIONAL MATCH (f:Entity {structure_path: path})
        MATCH (f)-[:DEFINES]->(sym:Entity)
        RETURN sym
    """
    assert find_split_matches(good) == []


def test_split_match_checker_accepts_both_ends_already_bound() -> None:
    good = """
        MATCH (a:Entity {id: $a})
        MATCH (b:Entity {id: $b})
        MATCH (a)-[:REL]->(b)
        RETURN a, b
    """
    assert find_split_matches(good) == []


# -- self-tests for the relationship-filtered pattern-list checker -----------------------------


def test_rel_filtered_checker_flags_followed_pattern_list_in_return() -> None:
    bad = """
        MATCH (n:Entity {uuid: $uuid})
        RETURN [(n)-[r:SUPPORTED_BY]->(e:Evidence) WHERE type(r) = $type | e.kind] AS kinds,
               [(n)-[:ANCHORED_TO]->(st:Entity) | st.structure_path] AS paths
    """
    assert find_rel_filtered_lists(bad)


def test_rel_filtered_checker_flags_property_filter_in_with() -> None:
    bad = """
        MATCH (n:Entity {uuid: $uuid})
        WITH n,
             [(n)-[r:ABOUT]->(wa:WorkArtifact) WHERE r.active = true | wa] AS artifacts,
             [(n)-[:ANCHORED_TO]->(st:Entity) | st.structure_path] AS paths
        RETURN n, artifacts, paths
    """
    assert find_rel_filtered_lists(bad)


def test_rel_filtered_checker_accepts_node_filtered_lists() -> None:
    good = """
        MATCH (n:Entity {uuid: $uuid})
        RETURN [(n)-[:ANCHORED_TO]->(st:Entity) WHERE st.structure_role IS NOT NULL
                | st.structure_path] AS paths,
               [(n)-[:ANCHORED_TO]->(st:Entity) WHERE st.structure_role IS NOT NULL
                | st.structure_project] AS projects
    """
    assert find_rel_filtered_lists(good) == []


def test_rel_filtered_checker_accepts_unfiltered_lists() -> None:
    good = """
        MATCH (n:Entity {uuid: $uuid})
        RETURN [(n)-[:ANCHORED_TO]->(st:Entity) | st.structure_path] AS paths,
               [(n)-[:MENTIONS]-(e:Episodic) | e.uuid] AS episodes
    """
    assert find_rel_filtered_lists(good) == []


def test_rel_filtered_checker_accepts_filtered_list_followed_by_nothing() -> None:
    good = """
        MATCH (n:Entity {uuid: $uuid})
        RETURN [(n)-[r:SUPPORTED_BY]->(e:Evidence) WHERE type(r) = $type | e.kind] AS kinds
    """
    assert find_rel_filtered_lists(good) == []


def test_rel_filtered_checker_accepts_filtered_list_with_own_with() -> None:
    good = """
        MATCH (n:Entity {uuid: $uuid})
        WITH n, [(n)-[r:SUPPORTED_BY]->(e:Evidence) WHERE type(r) = $type | e.kind] AS kinds
        RETURN kinds, [(n)-[:ANCHORED_TO]->(st:Entity) | st.structure_path] AS paths
    """
    assert find_rel_filtered_lists(good) == []


def test_rel_filtered_checker_accepts_followed_by_plain_list_comprehension() -> None:
    good = """
        MATCH (n:Entity {uuid: $uuid})
        RETURN [(n)-[r:SUPPORTED_BY]->(e:Evidence) WHERE type(r) = $type | e.kind] AS kinds,
               [x IN $other WHERE x IS NOT NULL | x] AS other
    """
    assert find_rel_filtered_lists(good) == []


# -- the source guard and the pre-fix proof ----------------------------------------------------


def test_src_menhir_has_no_split_match_or_rel_filtered_lists() -> None:
    findings, used = _scan_src()
    unused = sorted(set(ALLOWED) - used)
    assert not unused, f"unused ALLOWED exceptions: {unused}"
    assert not findings, "FalkorDB 6 forbidden query shapes in src/menhir:\n\n" + "\n\n".join(
        _format_finding(occurrence, label, hits) for occurrence, label, hits in findings
    )


@pytest.mark.parametrize(
    "path",
    [
        "src/menhir/infrastructure/structure_queries_folders.py",
        "src/menhir/infrastructure/graph_structure_reads.py",
    ],
)
def test_guard_flags_pre_fix_text(path: str) -> None:
    source = _git_show("e9a19aa75", path)
    statements = _source_occurrences(source, path)
    flagged = [
        occurrence for occurrence in statements if find_split_matches(occurrence.text)
    ]
    assert flagged, f"expected at least one split match in {path} at e9a19aa75"
