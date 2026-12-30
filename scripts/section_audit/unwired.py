"""Candidate-list leads for possibly unused symbols (read-only, never findings).

This command produces leads for human review only. It counts identifier words
across tracked text files once, leaves out definition lines and the symbol's own body,
and lists symbols with no remaining production or test mention. Decorators,
framework callbacks, dynamic dispatch and same-named definitions can all hide
real use, so the output is never a reachability proof.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from dataclasses import dataclass

from .inventory import REGULAR_MODES, GitEvidenceError, Inventory, read_tracked_text
from .registry import RegistryData

NOTE = (
    "These are leads, not findings. Decorators, framework callbacks and dynamic calls can hide real use, "
    "and same-named functions or re-exports can hide unused code. "
    "Never remove code based on this list alone."
)

WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
DEF_LINE_RE = re.compile(r"^[ \t]*(?:async[ \t]+def|def|class)[ \t]+([A-Za-z_][A-Za-z0-9_]*)\b", re.MULTILINE)
EXCLUDED_PREFIXES = ("docs/", ".agent/", "changelog.d/")


@dataclass(frozen=True)
class _Symbol:
    symbol: str
    name: str
    line: int
    lines: int
    first_line: int
    last_line: int
    decorators: tuple[str, ...]


@dataclass(frozen=True)
class _OwnedFile:
    lines: list[str]
    symbols: list[_Symbol]


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _make_symbol(path: str, symbol: str, name: str, node: ast.AST) -> _Symbol:
    decorators = tuple(ast.unparse(item) for item in node.decorator_list)
    first_line = min([node.lineno, *(item.lineno for item in node.decorator_list)])
    last_line = node.end_lineno if node.end_lineno is not None else node.lineno
    return _Symbol(
        symbol=symbol,
        name=name,
        line=node.lineno,
        lines=last_line - first_line + 1,
        first_line=first_line,
        last_line=last_line,
        decorators=decorators,
    )


def _collect_symbols(path: str, tree: ast.Module) -> list[_Symbol]:
    symbols: list[_Symbol] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not _is_dunder(node.name):
                symbols.append(_make_symbol(path, f"{path}#{node.name}", node.name, node))
        elif isinstance(node, ast.ClassDef):
            if _is_dunder(node.name):
                continue
            symbols.append(_make_symbol(path, f"{path}#{node.name}", node.name, node))
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and not _is_dunder(child.name):
                    symbol = f"{path}#{node.name}.{child.name}"
                    symbols.append(_make_symbol(path, symbol, child.name, child))
    return symbols


def _mentions(path: str, text: str) -> Counter[str]:
    """Words in a file, leaving out the names its own ``def``/``class`` lines define."""
    counts = Counter(WORD_RE.findall(text))
    if path.endswith(".py"):
        counts.subtract(DEF_LINE_RE.findall(text))
    return counts


def _load_owned(inventory: Inventory, path: str) -> _OwnedFile | None:
    try:
        text = read_tracked_text(inventory, path)
    except GitEvidenceError:
        return None
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    # ast counts only newlines as line ends; splitlines() would also split on form feeds.
    return _OwnedFile(lines=text.split("\n"), symbols=_collect_symbols(path, tree))


def _own_mentions(path: str, symbol: _Symbol, owned: _OwnedFile) -> int:
    body = "\n".join(owned.lines[symbol.first_line - 1:symbol.last_line])
    return _mentions(path, body)[symbol.name]


def _scan_counts(inventory: Inventory) -> tuple[Counter[str], Counter[str]]:
    production: Counter[str] = Counter()
    tests: Counter[str] = Counter()
    for path, mode in sorted(inventory.tracked.items()):
        if mode not in REGULAR_MODES:
            continue
        if path.startswith("tests/"):
            target = tests
        elif path.startswith(EXCLUDED_PREFIXES) or path.endswith(".md"):
            continue
        else:
            target = production
        try:
            text = read_tracked_text(inventory, path)
        except GitEvidenceError:
            continue
        target.update(_mentions(path, text))
    return production, tests


def build_unwired(inventory: Inventory, registry: RegistryData, unit_ids: list[str]) -> dict[str, object]:
    """Return candidate unused symbols for the selected units (sorted, deterministic)."""
    production, tests = _scan_counts(inventory)
    cache: dict[str, _OwnedFile | None] = {}
    found: list[tuple[str, str, int, dict[str, object]]] = []
    for unit_id in sorted(set(unit_ids)):
        unit = registry.units_by_id.get(unit_id)
        if not isinstance(unit, dict):
            continue
        owns = unit.get("owns")
        if not isinstance(owns, list):
            continue
        for path in sorted({item for item in owns if isinstance(item, str)}):
            if not (path.startswith("src/") and path.endswith(".py") and path in inventory.tracked):
                continue
            if path not in cache:
                cache[path] = _load_owned(inventory, path)
            owned = cache[path]
            if owned is None:
                continue
            for symbol in owned.symbols:
                remaining = production[symbol.name] - _own_mentions(path, symbol, owned)
                if remaining > 0:
                    continue
                candidate: dict[str, object] = {
                    "unit": unit_id,
                    "symbol": symbol.symbol,
                    "line": symbol.line,
                    "lines": symbol.lines,
                    "decorators": list(symbol.decorators),
                    "mentioned_by": "tests" if tests[symbol.name] > 0 else "nothing",
                }
                found.append((unit_id, path, symbol.line, candidate))
    found.sort(key=lambda item: (item[0], item[1], item[2]))
    return {
        "note": NOTE,
        "ref": inventory.ref,
        "candidates": [item[3] for item in found],
    }


def render_text(payload: dict[str, object]) -> str:
    """Render the lead-not-finding note followed by unit headings and candidate lines."""
    note = payload.get("note")
    lines = [note if isinstance(note, str) else NOTE, ""]
    raw_candidates = payload.get("candidates")
    candidates = (
        [item for item in raw_candidates if isinstance(item, dict)]
        if isinstance(raw_candidates, list)
        else []
    )
    if not candidates:
        lines.append("No candidates.")
        return "\n".join(lines) + "\n"
    current_unit: object = None
    for candidate in candidates:
        unit = candidate.get("unit")
        if unit != current_unit:
            lines.append(str(unit))
            current_unit = unit
        raw_decorators = candidate.get("decorators")
        decorators = (
            [str(item) for item in raw_decorators]
            if isinstance(raw_decorators, list)
            else []
        )
        lines.append(
            f"  {candidate.get('symbol')} line {candidate.get('line')} "
            f"({candidate.get('lines')} lines) [decorators: {', '.join(decorators)}] "
            f"used by: {candidate.get('mentioned_by')}"
        )
    return "\n".join(lines) + "\n"
