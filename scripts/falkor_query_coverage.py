#!/usr/bin/env python3
"""CI check: every Cypher ``CALL { ... }`` subquery in src/menhir has run on FalkorDB.

FalkorDB rejects some subqueries only when they run, and the finished query text exists only at
runtime, so the check compares two things:

- the subqueries written in src/menhir (found with ``ast``; f-string holes become gaps), and
- the statements the online tests sent to FalkorDB (tests/_falkor_query_log.py writes
  ``queries-<pid>.json`` per process).

    python scripts/falkor_query_coverage.py DIR

A subquery has run when a recorded statement holds its literal pieces in order, from a ``CALL`` to the
matching ``}``. A subquery with too little literal text to tell it from others cannot be identified.
tests/falkor_query_exceptions.json lists the ones that cannot run on FalkorDB, each with a reason.
Exit 0 when clean, 1 on any problem.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIR = ROOT / "src" / "menhir"
EXCEPTIONS_FILE = ROOT / "tests" / "falkor_query_exceptions.json"

#: Fewer literal characters than this (the CALL head and closing brace excluded) cannot tell one
#: subquery from another.
MIN_LITERAL_CHARS = 30

_HOLE = "\x00"
_CALL = re.compile(r"\bCALL\s*(\([^)]*\))?\s*\{", re.IGNORECASE)
_SPACE = re.compile(r"\s+")
#: ``__NAME__`` tokens that the query builders fill in with str.replace before sending.
_PLACEHOLDER = re.compile(r"__[A-Z][A-Z0-9_]*__|@[A-Z][A-Z0-9_]*@")
#: Rewrites made on the way to FalkorDB. falkor_backend/publication_and_counting.py turns
#: ``datetime($x)`` into ``$x`` and ``datetime()`` into ``$now``; falkor_atomic.py binds a step's
#: parameters as ``$step.name``.
_REWRITES = (
    (re.compile(r"\bdatetime\(\s*(\$[A-Za-z_]\w*)\s*\)"), r"\1"),
    (re.compile(r"\bdatetime\(\s*\)"), "$now"),
    (re.compile(r"\$[A-Za-z_]\w*\.([A-Za-z_]\w*)"), r"$\1"),
)


@dataclass(frozen=True)
class Subquery:
    file: str
    line: int
    pieces: tuple[str, ...]  # literal text between gaps, the first starting at CALL
    closed: bool  # the matching "}" is in the source text
    text: str  # collapsed text with "<...>" for gaps
    own: str  # the same without nested subqueries (shown as "<nested>"); exceptions match this

    @property
    def literal_chars(self) -> int:
        return sum(len(piece) for piece in self.pieces) - len("CALL {") - (1 if self.closed else 0)

    @property
    def identifiable(self) -> bool:
        return self.literal_chars >= MIN_LITERAL_CHARS


def _collapse(text: str) -> str:
    return _SPACE.sub(" ", text)


def _rewritten(text: str) -> str:
    """The text as the repository layer leaves it: applied to source and statements alike."""
    for pattern, replacement in _REWRITES:
        text = pattern.sub(replacement, text)
    return text


def _matching_brace(text: str, open_at: int) -> int:
    """Index of the ``}`` closing the ``{`` at open_at, or -1."""
    depth = 0
    for index in range(open_at, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return index
    return -1


def _windows(text: str) -> list[tuple[int, int, bool]]:
    """(start, end, closed) of every CALL subquery in text, nested ones included."""
    found = []
    for match in _CALL.finditer(text):
        close = _matching_brace(text, match.end() - 1)
        found.append((match.start(), close + 1 if close >= 0 else len(text), close >= 0))
    return found


def _string_text(node: ast.expr) -> str | None:
    """The literal text of a string expression, each f-string hole as a gap."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value if isinstance(part, ast.Constant) else _HOLE for part in node.values
        )
    return None


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """ids of string expressions that stand alone as a statement (docstrings)."""
    return {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}


def subqueries_in(source: str, file: str) -> list[Subquery]:
    tree = ast.parse(source)
    skip = _docstring_nodes(tree)
    inner: set[int] = set()  # constants inside an f-string are part of it
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            inner.update(id(part) for part in ast.walk(node) if part is not node)
    found: list[Subquery] = []
    for node in ast.walk(tree):
        if id(node) in skip or id(node) in inner:
            continue
        raw = _string_text(node)
        if raw is None or "CALL" not in raw.upper():
            continue
        text, line_of = _collapse_with_lines(_rewritten(_PLACEHOLDER.sub(_HOLE, raw)))
        windows = _windows(text)
        for start, end, closed in windows:
            shown = text[start:end]
            own = _without_nested(text, start, end, windows)
            pieces = tuple(p.strip() for p in shown.split(_HOLE) if p.strip())
            if not pieces or not pieces[0].upper().startswith("CALL"):
                continue
            line = node.lineno + line_of[start]  # exact for triple-quoted strings
            found.append(
                Subquery(
                    file, line, pieces, closed,
                    shown.replace(_HOLE, "<...>").strip(), own.replace(_HOLE, "<...>").strip(),
                )
            )
    return found


def _without_nested(text: str, start: int, end: int, windows: list[tuple[int, int, bool]]) -> str:
    """text[start:end] with each subquery nested in it replaced by ``<nested>``."""
    out = []
    position = start
    for inner_start, inner_end, _ in sorted(windows):
        if inner_start > start and inner_end <= end and inner_start >= position:
            out.append(text[position:inner_start] + "<nested>")
            position = inner_end
    out.append(text[position:end])
    return "".join(out)


def _collapse_with_lines(raw: str) -> tuple[str, list[int]]:
    """The collapsed text, and for each character the newlines in raw before it."""
    chars: list[str] = []
    lines: list[int] = []
    newlines = 0
    previous_space = False
    for char in raw:
        if char.isspace():
            if not previous_space:
                chars.append(" ")
                lines.append(newlines)
            previous_space = True
            newlines += char == "\n"
        else:
            chars.append(char)
            lines.append(newlines)
            previous_space = False
    return "".join(chars), lines


def source_subqueries(source_dir: Path, root: Path) -> list[Subquery]:
    found: list[Subquery] = []
    for path in sorted(source_dir.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        found.extend(subqueries_in(path.read_text(encoding="utf-8"), relative))
    return found


def statement_windows(statements: set[str]) -> list[tuple[str, bool]]:
    """Every subquery text sent to the database: (text from CALL to its brace, closed)."""
    found = []
    for statement in statements:
        text = _collapse(_rewritten(statement))
        found.extend((text[start:end], closed) for start, end, closed in _windows(text))
    return found


def _tiles(pieces: tuple[str, ...], closed: bool, window: str, window_closed: bool) -> bool:
    if not window.startswith(pieces[0]):
        return False
    position = len(pieces[0])
    if len(pieces) == 1:
        return window == pieces[0] if closed else True
    for piece in pieces[1:-1]:
        index = window.find(piece, position)
        if index < 0:
            return False
        position = index + len(piece)
    last = pieces[-1]
    if closed:
        return window_closed and window.endswith(last) and len(window) - len(last) >= position
    return window.find(last, position) >= 0


def has_run(sub: Subquery, windows: list[tuple[str, bool]]) -> bool:
    return any(_tiles(sub.pieces, sub.closed, text, closed) for text, closed in windows)


def load_statements(directory: Path) -> tuple[set[str], int]:
    """(distinct statements, number of files) from the queries-*.json files in directory."""
    statements: set[str] = set()
    files = sorted(directory.rglob("*.json")) if directory.is_dir() else []  # one folder per shard
    for path in files:
        statements.update(json.loads(path.read_text(encoding="utf-8")))
    return statements, len(files)


def _load_exceptions(path: Path) -> list[dict[str, str]]:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []


def _shown(sub: Subquery) -> str:
    return f"{sub.file}:{sub.line}  {sub.text[:80]}"


def _ran_as_problem(ran_as: str, sub: Subquery, windows: list[tuple[str, bool]]) -> str | None:
    """Why ran_as does not vouch for this subquery, or None when it does."""
    if sub.identifiable:
        return "ran_as on an identifiable subquery"
    wanted = _collapse(_rewritten(ran_as))
    if len(wanted) < MIN_LITERAL_CHARS:
        return f"ran_as shorter than {MIN_LITERAL_CHARS} characters"
    if not any(wanted in text for text, _ in windows):
        return "ran_as never seen in a recorded subquery"
    return None


def check(
    directory: Path,
    source_dir: Path = SOURCE_DIR,
    exceptions_file: Path = EXCEPTIONS_FILE,
    root: Path = ROOT,
) -> tuple[list[str], str]:
    """(problem lines, summary line)."""
    statements, file_count = load_statements(directory)
    if file_count == 0:
        return [f"no recorded query files in {directory}"], "falkor query coverage: nothing to check"
    if not statements:
        return [f"{file_count} file(s) in {directory} hold no statements"], "falkor query coverage: nothing to check"

    subs = source_subqueries(source_dir, root)
    windows = statement_windows(statements)
    ran = {id(sub) for sub in subs if sub.identifiable and has_run(sub, windows)}
    problems: list[str] = []

    exceptions = _load_exceptions(exceptions_file)
    excepted: set[int] = set()
    for entry in exceptions:
        file, snippet, reason = entry.get("file", ""), _collapse(entry.get("text", "")), entry.get("reason", "")
        label = f"{exceptions_file.name}  exception {file}: {snippet[:80]}"
        if not str(reason).strip() or not snippet.strip() or not file:
            problems.append(f"{label}  needs file, text and a non-empty reason")
            continue
        ran_as = entry.get("ran_as")
        hits = [sub for sub in subs if sub.file == file and snippet in sub.own]
        # Sites with identical bare text (`CALL {`) cannot be told apart by text; the recorded
        # ran_as is what vouches, so a ran_as entry may match several unidentifiable sites.
        if ran_as is not None and len(hits) > 1 and not any(sub.identifiable for sub in hits):
            problem = _ran_as_problem(ran_as, hits[0], windows)
            if problem:
                problems.append(f"{label}  {problem}")
            else:
                excepted.update(id(sub) for sub in hits)
        elif not hits:
            problems.append(f"{label}  matches no subquery")
        elif len(hits) > 1:
            problems.append(f"{label}  matches {len(hits)} subqueries")
        elif id(hits[0]) in ran:
            problems.append(f"{label}  the subquery ran, so the exception is not needed")
        else:
            # ran_as vouches for the subquery only when it names what the recorded window sent.
            problem = None if ran_as is None else _ran_as_problem(ran_as, hits[0], windows)
            if problem:
                problems.append(f"{label}  {problem}")
            else:
                excepted.add(id(hits[0]))

    unidentifiable = uncovered = 0
    for sub in subs:
        if id(sub) in ran or id(sub) in excepted:
            continue
        if sub.identifiable:
            uncovered += 1
            problems.append(_shown(sub))
        else:
            unidentifiable += 1
            problems.append(f"{_shown(sub)}  [cannot be identified: too little literal text]")
    summary = (
        f"falkor query coverage: {len(subs)} subqueries, {len(ran)} ran, {len(excepted)} excepted, "
        f"{unidentifiable} cannot be identified, {uncovered} not run, "
        f"{len(problems) - unidentifiable - uncovered} exception problems "
        f"({len(statements)} statements from {file_count} files)"
    )
    return problems, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("directory", type=Path, help="directory with the queries-<pid>.json files")
    args = parser.parse_args(argv)
    problems, summary = check(args.directory)
    for line in problems:
        print(line)
    print(summary)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
